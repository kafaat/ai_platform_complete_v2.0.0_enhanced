"""Tenant-scoped selection and source pixel statistics for /all_fields."""

from __future__ import annotations

import asyncio
import logging
import os
from collections import OrderedDict
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Annotated

import db_persist
import drone_quality
import field_series
import ndvi_revision
import object_store
import raster_read_pool
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

logger = logging.getLogger("raster-service")
FieldKey = Annotated[str, StringConstraints(strict=True, pattern=r"^[a-zA-Z0-9_-]{1,50}$")]


class CurrentFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field_ids: list[FieldKey] = Field(min_length=1, max_length=100)

    @field_validator("field_ids")
    @classmethod
    def unique(cls, ids: list[str]) -> list[str]:
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate field")
        return ids


# Same supersession and ranking as fetch_latest_asset, one winner per day.
# At most 100 x 46 small rows. Release the read lease before starting GDAL.
_QUERY = """
WITH owners AS MATERIALIZED (
    SELECT fid, sahool_field_owner_tenant(fid) = ($2::uuid)::text AS owned
    FROM unnest($1::text[]) AS request(fid)
)
SELECT DISTINCT ON (o.fid, a.acquisition_date)
    o.fid, o.owned, a.acquisition_date, a.scene_id, a.cog_uri,
    a.valid_pixel_ratio, a.coverage_ratio, a.cloud_pct,
    a.geometry_revision, a.field_geometry_hash, a.algorithm_version,
    a.satellite = 'drone_orthomosaic' AS drone_image,
    CASE WHEN jsonb_typeof(a.provenance -> 'field_coverage') = 'object'
         THEN a.provenance ->> 'field_coverage' END AS field_coverage,
    CASE WHEN a.provenance #> '{stats,cloud_mask_applied}' = 'true'::jsonb
         THEN a.qa_mask_version END AS qa_mask_version
FROM owners o
LEFT JOIN raster_assets a
    ON o.owned AND a.field_id = o.fid AND a.tenant_id = $2::uuid
   AND a.index_name = 'ndvi' AND a.asset_status = 'ready'
   AND a.acquisition_date BETWEEN $3::date AND $4::date
   AND NULLIF(a.cog_uri, '') IS NOT NULL
   AND (a.valid_pixel_ratio IS NULL OR a.valid_pixel_ratio > 0)
   AND /* applicable_ndvi_revision */
ORDER BY o.fid, a.acquisition_date DESC NULLS LAST, a.quality_score DESC NULLS LAST,
         CASE WHEN a.cloud_pct BETWEEN 0 AND 100 THEN a.cloud_pct END ASC NULLS LAST, a.created_at DESC, a.id DESC
""".replace("/* applicable_ndvi_revision */", ndvi_revision.serveable_sql())


async def select_candidates(ids, tenant):
    if not db_persist.DATABASE_URL:
        raise HTTPException(503, "raster_store_unavailable")
    conn = await raster_read_pool.connect(db_persist.DATABASE_URL, db_persist._connect)
    if conn is None:
        raise HTTPException(503, "raster_store_unavailable")
    try:
        return await candidates(conn, ids, tenant)
    finally:
        await conn.close()


async def candidates(conn, ids, tenant):
    try:
        now = datetime.now(UTC).date()
        await conn.execute("SELECT set_config('app.current_tenant', $1, false)", tenant)
        rows = await conn.fetch(_QUERY, ids, tenant, now - timedelta(days=45), now)
        grouped = _layers_of(ids, tenant, rows)
        images = [layer for layers in grouped.values() for layer in layers]
        try:
            records = await drone_quality.fetch(conn, tenant, images)
        except Exception as exc:  # noqa: BLE001 - the satellite fields beside it have their answer
            logger.warning("drone quality lookup failed: %s", type(exc).__name__)
            records = None
            for layer in filter(drone_quality.is_drone, images):
                layer["_inspection_unasked"] = True
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, "raster_lookup_failed") from exc
    return {
        fid: [await drone_quality.judged(records, layer) for layer in layers]
        for fid, layers in grouped.items()
    }


def _layers_of(ids, tenant, rows):
    if {r["fid"] for r in rows} != set(ids) or any(r["owned"] is not True for r in rows):
        raise HTTPException(403, "field_ownership_required")
    grouped = {fid: [] for fid in ids}
    for r in rows:
        if r["acquisition_date"] is None:
            continue
        layer = dict(r)
        layer.update(
            tenant_id=tenant,
            field_id=r["fid"],
            index="ndvi",
            asset_status="ready",
            acquisition_date=r["acquisition_date"].isoformat(),
            cog_url=r["cog_uri"],
            signed_ndvi_verified=r["algorithm_version"] == ndvi_revision.SIGNED_NATIVE,
            field_coverage=db_persist._jsonish_text(r["field_coverage"]),
        )
        for name in ("valid_pixel_ratio", "cloud_pct", "coverage_ratio"):
            if layer[name] is not None:
                layer[name] = float(layer[name])
        grouped[r["fid"]].append(layer)
    return grouped


_summaries: OrderedDict[bytes, tuple] = OrderedDict()
_summary_lock = Lock()
# Prepared figures lie apart from the ones requests read: neither pushes the other out.
_prepared: OrderedDict[str, tuple[bytes, dict[bytes, dict]]] = OrderedDict()
_PREPARED_TENANTS = 16
_reading: dict[bytes, tuple[Lock, int]] = {}  # images being read now, and how many need each
_WAIT_SECONDS = 1.0


@contextmanager
def _one_reader(key):
    """Requests that need the same unread image take turns, so that one opens it.

    Nobody waits longer than ``_WAIT_SECONDS``: a reader that hangs on its disk must not hold the
    few image threads with it. Whoever waited so long reads the image too.
    """
    if key is None:
        yield
        return
    with _summary_lock:
        turn, users = _reading.get(key) or (Lock(), 0)
        _reading[key] = turn, users + 1
    held = turn.acquire(timeout=_WAIT_SECONDS)
    try:
        yield
    finally:
        if held:
            turn.release()
        with _summary_lock:
            turn, users = _reading.pop(key)
            if users > 1:
                _reading[key] = turn, users - 1


def _live(key):
    with _summary_lock:
        if key in _summaries:
            _summaries.move_to_end(key)
            return dict(_summaries[key])
    return None


def _file_state(uri):
    """What tells one version of a local file from the next; None for a remote one."""
    if not uri.startswith("file:///"):
        return None
    try:
        seen = os.stat(uri[7:])
    except OSError:
        return None
    return seen.st_ino, seen.st_size, seen.st_mtime_ns, seen.st_ctime_ns


def _source_summary(layer, index, day, grid):
    """One file's figures. Read again if that file, and not a neighbour, was replaced meanwhile."""
    for _ in range(2):
        before = _file_state(layer["cog_url"])
        stats = _read_summary(layer, index, day, grid)
        if before == _file_state(layer["cog_url"]):
            return stats
    raise OSError("asset replaced while it was read")


def _measure(uri):
    """The figures of the image's own pixels, and whether that one file is all they come from."""
    import indicator_grid
    import rasterio
    from rasterio.enums import ColorInterp

    with rasterio.open(object_store.to_gdal_path(uri)) as src:
        if src.crs is None:
            raise OSError("asset without georeferencing")
        if any(b != ColorInterp.alpha for b in src.colorinterp[1:]):
            # "No measurement" would let an older day answer for this one.
            raise OSError("asset with an unexpected band")
        stats = indicator_grid.source_pixel_stats(src, coalesce_small=True)
        return stats, src.driver == "GTiff" and len(src.files) == 1


def _read_summary(layer, index, day, grid):
    """Cache only local, self-contained products after ownership and row selection."""
    import layer_lookup
    from raster_security_context import REQ_TENANT

    uri = layer["cog_url"]
    if not object_store.exists_locally(uri):
        raise OSError("asset unavailable")
    tenant = REQ_TENANT.get()
    key = layer_lookup._local_cache_key(layer, index, day, grid, tenant)
    if key is not None and (found := _live(key)):
        return found
    ready = _prepared.get(tenant)
    if ready:
        found = ready[1].get(key or layer_lookup.stored_object_key(layer, index, day, grid, tenant))
        if found:
            return dict(found)
    with _one_reader(key):
        if key is not None and (found := _live(key)):
            return found
        stats, alone = _measure(uri)
        if stats["mean"] is None:
            return None
        if (
            key is not None
            and alone
            and key == layer_lookup._local_cache_key(layer, index, day, grid, tenant)
        ):
            with _summary_lock:
                _summaries[key] = tuple(stats.items())
                _summaries.move_to_end(key)
                if len(_summaries) > 256:
                    _summaries.popitem(last=False)
        return stats


def read_stats(layer, index, day, grid):
    """No map, downsampling or transformation. Keep the source pixel definition."""
    import layer_lookup
    import rasterio

    try:
        stats = _source_summary(layer, index, day, grid)
    except (OSError, rasterio.errors.RasterioError, ValueError, IndexError, OverflowError) as exc:
        if layer.get("_report_cog_io_failure"):
            raise layer_lookup.CogReadFailure(type(exc).__name__) from exc
        return None
    if stats is None:
        return None
    layer = drone_quality.after_read(layer)
    return measured(layer, index, day, stats)


def measured(layer, index, day, stats):
    """One image's figures with where they come from, as the checks of an observation need them."""
    import raster_indicator_product
    from raster_validated_product import ProvenanceRecord

    result = {
        "field_id": layer["field_id"],
        "date": layer["acquisition_date"],
        "index": index,
        "real_data": True,
        "stats": stats,
        "valid_pixel_ratio": layer.get("valid_pixel_ratio"),
        "coverage_ratio": layer.get("coverage_ratio"),
        "field_coverage": layer.get("field_coverage"),
        "cloud_pct": layer.get("cloud_pct"),
        **drone_quality.carried(layer),
    }
    result["indicator_product"] = raster_indicator_product.from_grid_response(
        result,
        provenance=ProvenanceRecord(
            scene_id=layer.get("scene_id"),
            acquisition_datetime=layer["acquisition_date"],
            source_uri=layer["cog_url"],
            algorithm_version=layer.get("algorithm_version"),
            qa_mask_version=drone_quality.proof(layer) or layer.get("qa_mask_version"),
        ),
    )
    return result


def install_snapshot(tenant, secret, payload):
    """Replace the tenant's prepared rows at once; 0 when these are the ones it already has.

    A read still recomputes the whole tenant-bound key, so a changed image is read again.
    """
    import hashlib

    from geo_prepared import Snapshot
    from raster_security_context import REQ_TENANT

    if tenant != REQ_TENANT.get():
        raise ValueError("tenant context mismatch")
    digest = hashlib.sha256(payload).digest()
    with _summary_lock:
        if tenant in _prepared and _prepared[tenant][0] == digest:
            _prepared.move_to_end(tenant)
            return 0
    ready = Snapshot(secret).restore(tenant, payload)
    if any(v != round(v, 4) for stats in ready.values() for v in stats.values()):
        raise ValueError("not native precision")
    with _summary_lock:
        _prepared[tenant] = digest, ready
        _prepared.move_to_end(tenant)
        if len(_prepared) > _PREPARED_TENANTS:
            _prepared.popitem(last=False)
    return len(ready)


def forget_snapshots(tenant=None):
    """What the operator withdrew (one tenant), or everything when the reader closes."""
    with _summary_lock:
        _prepared.clear() if tenant is None else _prepared.pop(tenant, None)


def prepared_entry(layer, known=(), blank=()):
    """(key, figures, whether the image was opened) of one image for a snapshot.

    Figures already ``known`` for this very image are kept; None: its pixels hold no measurement.
    """
    import layer_lookup
    from raster_security_context import REQ_TENANT

    args = (layer, "ndvi", layer["acquisition_date"], 16, REQ_TENANT.get())
    key = layer_lookup._local_cache_key(*args)
    stored = None if key else layer_lookup.stored_object_key(*args)
    if not (key or stored):
        raise ValueError("ineligible source")
    key = key or stored
    if key in blank:
        return key, None, False
    if key in known:
        return key, known[key], False
    stats, alone = _measure(layer["cog_url"])
    if not stored and key != layer_lookup._local_cache_key(*args):
        raise OSError("asset replaced while it was read")
    if not alone:
        raise ValueError("uncacheable source")
    return key, stats if stats["mean"] is not None else None, True


def export_snapshot(tenant, secret, layers):
    """For trusted preparation jobs, after the owner checks. Never accepts figures from a caller."""
    from geo_prepared import Snapshot
    from raster_security_context import REQ_TENANT

    if not tenant or tenant != REQ_TENANT.get() or not 1 <= len(layers) <= 256:
        raise ValueError("invalid scope")
    entries = {}
    for layer in layers:
        key, stats, _ = prepared_entry(layer)
        if stats is None:
            raise ValueError("unstable source")
        entries[key] = stats
    return Snapshot(secret).build(tenant, entries)


def _read_group(layers):
    """Up to 16 local images in one GDAL environment on one I/O worker.

    An image that cannot be read is left out: the ordinary path reads it again and names it.
    """
    import layer_lookup
    import rasterio

    read = {}
    with rasterio.Env():
        for fid, layer in layers:
            try:
                read[fid] = layer, read_stats(layer, "ndvi", layer["acquisition_date"], 16)
            except layer_lookup.CogReadFailure:
                continue
    return read


async def _first_local(grouped, tenant, read_resolved):
    """The newest image of every field that lies on a local disk, read in groups.

    A signed image may need its predecessor and a remote one its own worker: both keep to the
    ordinary path.
    """
    import raster_field_runtime as runtime

    if read_resolved is not runtime.read_resolved_grid:
        return {}
    layers = [
        (fid, {**rows[0], "_report_cog_io_failure": True})
        for fid, rows in grouped.items()
        if rows
        and rows[0].get("field_id") == fid
        and rows[0].get("tenant_id") == tenant
        and not rows[0].get("signed_ndvi_verified")
        and isinstance(rows[0].get("cog_url"), str)
        and rows[0]["cog_url"].startswith("file:///")
    ]
    # The groups run side by side: one after another, a slow disk is waited for file by file.
    groups = await asyncio.gather(
        *(
            runtime.run_raster_io(_read_group, layers[start : start + 16])
            for start in range(0, len(layers), 16)
        )
    )
    return {fid: seen for group in groups for fid, seen in group.items()}


async def observe(ids, tenant, read_resolved, validate):
    import layer_lookup

    grouped = await select_candidates(ids, tenant)
    first = await _first_local(grouped, tenant, read_resolved)
    limit = asyncio.Semaphore(8)

    async def one(fid):
        async with limit:
            for position, layer in enumerate(grouped[fid]):
                day = layer["acquisition_date"]
                if layer.get("_inspection_unasked"):
                    # An older day must not stand in for it. The one reason the reader of this
                    # batch knows: any other would cost it the whole answer.
                    return {"point": None, "reason": field_series.UNREADABLE}
                try:
                    if position == 0 and fid in first:
                        source, measured = first[fid]
                    else:
                        source, measured = await read_resolved(
                            layer, fid, "ndvi", day, 16, read_stats, required=True
                        )
                except layer_lookup.CogReadFailure:
                    # An older day must not pass for the current one, and one bad file must
                    # not take the answer from the other fields.
                    return {"point": None, "reason": field_series.UNREADABLE}
                if (
                    measured is None
                    or source.get("tenant_id") != tenant
                    or source.get("field_id") != fid
                ):
                    continue
                point = validate(measured, fid, day)
                if point:
                    # Expose only the observation, never the COG URI or database provenance.
                    shown = {
                        k: point[k]
                        for k in (
                            "datetime",
                            "scene_id",
                            "mean",
                            "quality_gate_passed",
                            "valid_pixel_ratio",
                            "cloud_pct",
                            "coverage_ratio",
                        )
                    }
                    return {"point": shown | {"real_data": True}}
                if measured.get("successor_unreadable"):
                    return {"point": None, "reason": field_series.UNREADABLE}
        return {"point": None}

    try:
        async with asyncio.TaskGroup() as group:
            tasks = {fid: group.create_task(one(fid)) for fid in ids}
    except ExceptionGroup as failed:
        if failed.subgroup(ConnectionError) is None:
            raise
        # A field whose lookup failed must not be answered with an older day or with none.
        raise HTTPException(503, "raster_lookup_failed") from failed
    return {
        "tenant_id": tenant,
        "index": "ndvi",
        "observations": [{"field_id": f, **tasks[f].result()} for f in ids],
    }
