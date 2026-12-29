"""Field-scoped raster layer lookup and COG grid helpers.

Extracted from ``main.py`` as phase 3 of raster-service decomposition.  The
functions are intentionally dependency-injected for the mutable in-memory maps
(``_layers``/``_field_layers``), tenant context, logger, and object store.  This
keeps public ``main._*`` compatibility wrappers small while avoiding importing
``main`` from this module.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from contextvars import ContextVar
from functools import wraps
from math import isfinite
from threading import Lock
from typing import Any

import drone_quality
import ndvi_revision
from object_store import StoreUnavailable, open_image
from raster_available_dates import utc_day, utc_instant

GRID_INDEX_ALIASES = {
    "salinity": "ndsi",
    "salt": "ndsi",
    "soil_salinity": "ndsi",
    "ndvu": "ndvi",
    "vegetation": "ndvi",
    "moisture": "ndmi",
}


def normalize_index(index: str | None) -> str:
    key = (index or "").strip().lower().replace(" ", "_").replace("-", "_") or "ndvi"
    return GRID_INDEX_ALIASES.get(key, key)


def display_index(index: str | None) -> str:
    key = (index or "").strip().lower().replace(" ", "_").replace("-", "_") or "ndvi"
    if key in ("salinity", "salt", "soil_salinity"):
        return "salinity"
    if key == "ndvu":
        return "ndvi"
    return key


def _finite_rank(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return float("-inf")
    if not isfinite(number):
        return float("-inf")
    return number


def _cloud_rank(value: Any) -> float:
    """Less cloud ranks higher; a figure that is no percentage ranks with an unknown one."""
    cloud = _finite_rank(value)
    return -cloud if type(value) is not bool and 0 <= cloud <= 100 else float("-inf")


def find_field_layer(
    layers: dict[str, dict[str, Any]],
    field_layers: dict[str, list[str]],
    field_id: str,
    index: str,
    date: str,
    *,
    tenant_id: str | None = None,
) -> dict[str, Any] | None:
    """Find a persisted COG-backed layer for ``field_id``/``index``/``date``.

    ``date='latest'`` returns the newest acquisition date.  A concrete
    YYYY-MM-DD date is strict and never falls back to latest.

    T10: a layer owned by another tenant is never a candidate — the in-memory
    registry is keyed by ``field_id`` only, so ownership is checked on every read.
    """
    layer_ids = field_layers.get(field_id, [])
    internal = normalize_index(index)
    exact = bool(date and date != "latest")
    newest_day = utc_day(date) if exact else None
    if exact and newest_day is None:
        return None
    candidates: list[dict[str, Any]] = []
    for layer_id in layer_ids:
        layer = layers.get(layer_id)
        if not layer or not layer.get("cog_url"):
            continue
        # T10: طبقة مستأجر آخر لا تُقرأ (الذاكرة مفهرسة بالحقل وحده) — نفس قاعدة
        # require_field_tenant: مالك مُسجَّل يخالف مستأجر الطلب ⇒ تُتخطّى.
        owner = layer.get("tenant_id")
        if owner and str(owner) != str(tenant_id or ""):
            continue
        if (
            internal == "ndvi"
            and layer.get("algorithm_version") == ndvi_revision.SIGNED_NATIVE
            and layer.get("signed_ndvi_verified") is not True
        ):
            continue
        if layer.get("index") != internal:
            continue
        # Older memory records lack lifecycle/coverage metadata. When present,
        # apply the same publication and nonempty-coverage gates as raster_assets.
        if layer.get("asset_status") not in (None, "ready"):
            continue
        valid_ratio = layer.get("valid_pixel_ratio")
        if valid_ratio is not None and _finite_rank(valid_ratio) <= 0:
            continue
        day = utc_day(layer.get("acquisition_date"))
        if day is None or (exact and day != newest_day) or (newest_day and day < newest_day):
            continue
        if day != newest_day:
            newest_day = day
            candidates.clear()
        candidates.append(layer)
    if not candidates:
        return None

    if internal == "ndvi":
        corrected = {
            ndvi_revision.scope(row)
            for row in candidates
            if row.get("algorithm_version") == ndvi_revision.SIGNED_NATIVE
            and row.get("signed_ndvi_verified") is True
        }
        corrected.discard(None)
        candidates = [
            row
            for row in candidates
            if not (
                row.get("algorithm_version") == ndvi_revision.LEGACY_NATIVE
                and ndvi_revision.scope(row) in corrected
            )
        ]

    # A PostgreSQL DATE supplies no within-day instant. If the candidates cannot
    # all be ordered by capture time, use fetch_latest_asset's same-day ordering.
    instants = [utc_instant(layer["acquisition_date"]) for layer in candidates]
    if all(instant is not None for instant in instants):
        newest = max(instants)
        candidates = [
            layer for layer, instant in zip(candidates, instants, strict=True) if instant == newest
        ]

    def metadata_rank(layer):
        created = utc_instant(layer.get("created_at"))
        return (
            _finite_rank(layer.get("quality_score")),
            _cloud_rank(layer.get("cloud_pct")),
            created is not None,
            created,
        )

    return max(candidates, key=metadata_rank)


class CogReadFailure(RuntimeError):
    """I/O/decode failed; distinct from reading valid all-NoData pixels."""


def _local_cache_key(layer, index, date, grid, tenant):
    """Only small, single-file, versioned field products. Called off the ASGI loop."""
    import hashlib
    import json
    import os
    import stat

    uri = layer.get("cog_url", "")
    if not (
        tenant
        and tenant == layer.get("tenant_id")
        and layer.get("field_id")
        and index == layer.get("index") == "ndvi"
        and grid <= 16
        and layer.get("asset_status") == "ready"
        and layer.get("scene_id")
        and layer.get("algorithm_version")
        and type(layer.get("geometry_revision")) is int
        and isinstance(uri, str)
        and uri.startswith("file:///")
        and uri.endswith(".tif")
    ):
        return None
    path = uri[7:]
    if path.startswith(("/vsi", "//")):
        return None
    try:
        meta = os.lstat(path)
        if not stat.S_ISREG(meta.st_mode) or not 0 < meta.st_size <= 1024 * 1024:
            return None
        # A newly created sidecar invalidates a prior self-contained TIFF.
        parent = os.stat(os.path.dirname(path))
        fingerprint = (
            parent.st_dev,
            parent.st_ino,
            parent.st_mtime_ns,
            meta.st_dev,
            meta.st_ino,
            meta.st_ctime_ns,
            meta.st_mtime_ns,
        )
        descriptor = json.dumps([layer, date, grid, fingerprint], sort_keys=True, allow_nan=False)
        with open(path, "rb") as stream:
            payload = stream.read(meta.st_size + 1)
        if len(payload) != meta.st_size:
            return None
        return hashlib.sha256(descriptor.encode() + b"\0" + payload).digest()
    except (OSError, ValueError, TypeError, OverflowError):
        return None


_local_grids: OrderedDict[bytes, bytes] = OrderedDict()
_grid_lock = Lock()


def grid_from_cog(
    layer: dict[str, Any],
    index: str,
    date: str,
    grid: int,
    object_store_module: Any,
    *,
    cache_tenant: str | None = None,
) -> dict[str, Any] | None:
    """Read a COG and downsample it to a classified grid.

    Returns ``None`` honestly when rasterio/COG access is unavailable.
    """
    try:
        import indicator_grid as ig
        import numpy as np
        from affine import Affine
        from rasterio.enums import Resampling
        from rasterio.warp import transform_bounds
    except Exception:  # noqa: BLE001
        return None

    import json

    key = _local_cache_key(layer, index, date, grid, cache_tenant)
    if key is not None:
        with _grid_lock:
            cached = _local_grids.get(key)
            if cached is not None:
                _local_grids.move_to_end(key)
        if cached is not None:
            return json.loads(cached)
    cog_url = layer["cog_url"]
    path = object_store_module.to_gdal_path(cog_url)
    try:
        with open_image(path) as src:
            if normalize_index(index) == "sar" or (
                normalize_index(index) == "rvi" and src.count > 1
            ):
                return None  # Band 1 of a radar pair is VV power, not the index.
            if key and (src.driver != "GTiff" or len(src.files) != 1):
                key = None
            thermal_unit = None
            if index == "lst":
                from shared.contracts.remote_sensing.thermal import observation_unit

                thermal_unit = observation_unit(index, layer.get("algorithm_version"))
                if thermal_unit and src.units[0] != thermal_unit:
                    return None
            rows, cols = min(grid, src.height), min(grid, src.width)
            # Average onto a regular output grid. Rounded block boundaries are
            # not an affine grid when source dimensions are not divisible.
            arr = (
                src.read(1, out_shape=(rows, cols), resampling=Resampling.average, masked=True)
                .astype("float64")
                .filled(np.nan)
            )
            output_transform = src.transform * Affine.scale(src.width / cols, src.height / rows)
            revision = layer.get("geometry_revision")
            grid_identity = None
            if (
                src.crs is not None
                and isinstance(revision, int)
                and not isinstance(revision, bool)
                and revision >= 0
            ):
                grid_identity = {
                    "crs": src.crs.to_string(),
                    "transform": list(output_transform)[:6],
                    "geometry_revision": revision,
                    "rows": rows,
                    "cols": cols,
                    **({"camera": "drone"} if drone_quality.is_drone(layer) else {}),
                }
            if src.nodata is not None:
                arr = np.where(arr == src.nodata, np.nan, arr)
            # إحصاء الحقل من بكسلات المصدر الصالحة، لا من خلايا العرض المُصغَّرة (T8).
            field_stats = ig.source_pixel_stats(src)
            if src.crs is not None:
                bbox = list(transform_bounds(src.crs, "EPSG:4326", *src.bounds))
            else:
                bbox = list(src.bounds)
    except StoreUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        if layer.get("_report_cog_io_failure"):
            raise CogReadFailure(type(exc).__name__) from exc
        return None

    if not np.isfinite(arr).any():
        return None  # a historical all-nodata COG is not an observation
    layer = drone_quality.after_read(layer)
    part = ig.grid_from_array(arr, index, grid, field_stats=field_stats)
    result = {
        "field_id": layer.get("field_id") or "",
        "index": index,
        "date": (layer.get("acquisition_date") or date),
        "bbox": [round(float(x), 6) for x in bbox],
        "rows": part["rows"],
        "cols": part["cols"],
        "grid": part["grid"],
        "grid_identity": grid_identity,
        "spatial_sampling": layer.get("spatial_sampling"),
        "stats": part["stats"],
        "stats_basis": part["stats_basis"],
        **({"unit": thermal_unit} if index == "lst" else {}),
        "grid_stats": part["grid_stats"],
        "zones": part["zones"],
        "severity_supported": part["severity_supported"],
        "source": layer.get("source_format") or "raster",
        "real_data": True,
        "cloud_pct": layer.get("cloud_pct"),
        "cloud_cover": layer.get("cloud_cover"),
        "valid_pixel_ratio": layer.get("valid_pixel_ratio"),
        "field_coverage": layer.get("field_coverage"),
        "published_observation": layer.get("published_observation"),
        "coverage_ratio": layer.get("coverage_ratio"),
        "index_quality_flags": layer.get("index_quality_flags"),
        "confidence": layer.get("confidence"),
        "quality_score": layer.get("quality_score"),
        "data_available_at": layer.get("data_available_at"),
        "quality": layer.get("quality"),
        **drone_quality.carried(layer),
    }
    # Surface the typed provenance/quality envelope onto the wire alongside the
    # existing (unchanged) contract keys. source="raster-service", estimated=False,
    # quality gate passed. Provenance is built only from real layer metadata —
    # never fabricated (absent fields stay None).
    import raster_indicator_product as rip
    from raster_validated_product import ProvenanceRecord

    provenance = None
    if any(layer.get(k) for k in ("scene_id", "cog_url", "source_format")):
        _vpr = layer.get("valid_pixel_ratio")
        provenance = ProvenanceRecord(
            source=layer.get("source_format"),
            source_format=layer.get("source_format"),
            scene_id=layer.get("scene_id"),
            capture_datetime=layer.get("acquisition_date"),
            acquisition_datetime=layer.get("acquisition_date"),
            # Reading/downsampling a historical COG does not rerun its algorithm.
            # Keep its recorded producer identity; unknown provenance stays unknown.
            algorithm_version=layer.get("algorithm_version"),
            qa_mask_version=drone_quality.proof(layer)
            or (layer.get("qa_mask_version") if layer.get("cloud_mask_applied") is True else None),
            valid_pixel_pct=round(float(_vpr) * 100.0, 3) if _vpr is not None else None,
            source_uri=layer.get("cog_url"),
        )
    result["indicator_product"] = rip.from_grid_response(
        result,
        quality_score=layer.get("quality_score"),
        provenance=provenance,
    )
    # Both the publisher and DB read path validate the native receipt. Never
    # infer a provider from a scene name or a requested algorithm alone.
    if (
        index == "ndvi"
        and layer.get("signed_ndvi_verified") is True
        and layer.get("algorithm_version") == ndvi_revision.SIGNED_NATIVE
        and result["indicator_product"].get("quality_gate_passed") is True
    ):
        result["signed_ndvi_verified"] = True
    if key is not None and key == _local_cache_key(layer, index, date, grid, cache_tenant):
        try:
            encoded = json.dumps(result, allow_nan=False).encode()
        except (ValueError, TypeError, OverflowError):
            return result
        if len(encoded) <= 32768:
            with _grid_lock:
                _local_grids[key] = encoded
                if len(_local_grids) > 256:
                    _local_grids.popitem(last=False)
    return result


async def rehydrate_field_layer_from_db(
    field_id: str,
    internal: str,
    date: str,
    *,
    layers: dict[str, dict[str, Any]],
    field_layers: dict[str, list[str]],
    tenant_getter: Callable[[], str | None],
    logger: Any,
    object_store_module: Any,
    unreadable_signed_uri: str | None = None,
    confirm_absence: bool = False,
    confirmed: bool = False,
    required: bool = False,
) -> dict[str, Any] | None:
    """Restore a COG layer from ``raster_assets`` into in-memory layer maps.

    ``required``: a lookup that could not be made raises ``ConnectionError``; None then means that
    the store answered and holds no such layer. A file missing on this host is then left to the
    reader, which names it unreadable instead of passing the day over.

    Without it such a layer is returned as ``image_unreadable``, unless an earlier version can stand
    in: the day has an image, and no older copy of it may answer in its place.

    ``confirmed``: only the lookup must succeed; a missing file is still handled here.

    A layer returned in place of a newer image that cannot be read says ``successor_unreadable``,
    and so does every copy of it in memory, until the store names it for itself.
    """
    try:
        import db_persist

        tenant_id = tenant_getter()
        extra = (
            {"unreadable_signed_uri": unreadable_signed_uri}
            if unreadable_signed_uri is not None
            else {}
        )
        if confirm_absence:
            extra["confirm_absence"] = True
        demand = {"required": True} if required or confirmed else {}
        stands_in, unreadable = unreadable_signed_uri is not None, False
        asset = await db_persist.fetch_latest_asset(
            field_id, internal, date, tenant_id=tenant_id, **extra, **demand
        )
        if not asset or not asset.get("cog_url"):
            return None
        if not required and not object_store_module.exists_locally(asset["cog_url"]):
            if logger:
                logger.warning("raster_assets hit but COG missing on host")
            if unreadable_signed_uri:
                return None
            prior = None
            if internal == "ndvi" and asset.get("algorithm_version") == ndvi_revision.SIGNED_NATIVE:
                # A ready DB row cannot hide the previous readable COG if the successor
                # has vanished on this host. Retry once, on exactly the selected day.
                prior = await db_persist.fetch_latest_asset(
                    field_id,
                    internal,
                    asset["acquisition_date"],
                    tenant_id=tenant_id,
                    unreadable_signed_uri=asset["cog_url"],
                    **demand,
                )
            stands_in = bool(
                prior
                and prior.get("cog_url")
                and object_store_module.exists_locally(prior["cog_url"])
            )
            asset = prior if stands_in else asset
            unreadable = not stands_in
        acquisition_date = asset.get("acquisition_date")
        layer_id = f"db_{field_id}_{internal}_{acquisition_date or 'nodate'}"
        layers[layer_id] = {
            "cog_url": asset["cog_url"],
            **(
                {"_catalogue_version": asset["_catalogue_version"]}
                if asset.get("_catalogue_version")
                else {}
            ),
            "index": internal,
            "field_id": field_id,
            "tenant_id": tenant_id,
            "acquisition_date": acquisition_date,
            "bounds_4326": asset.get("bounds_4326"),
            "spatial_sampling": asset.get("spatial_sampling"),
            "cloud_pct": asset.get("cloud_pct"),
            "cloud_cover": asset.get("cloud_cover"),
            "valid_pixel_ratio": asset.get("valid_pixel_ratio"),
            "field_coverage": asset.get("field_coverage"),
            "published_observation": asset.get("published_observation"),
            "coverage_ratio": asset.get("coverage_ratio"),
            "index_quality_flags": asset.get("index_quality_flags"),
            "confidence": asset.get("confidence"),
            "quality_score": asset.get("quality_score"),
            "algorithm_version": asset.get("algorithm_version"),
            "qa_mask_version": asset.get("qa_mask_version")
            if asset.get("cloud_mask_applied") is True
            else None,
            "data_available_at": asset.get("data_available_at"),
            "quality": asset.get("quality"),
            "cloud_mask_applied": asset.get("cloud_mask_applied"),
            "scene_id": asset.get("scene_id"),
            "geometry_revision": asset.get("geometry_revision"),
            "field_geometry_hash": asset.get("field_geometry_hash"),
            # fetch_latest_asset verified the native evidence for this exact digest.
            "signed_ndvi_verified": internal == "ndvi"
            and asset.get("algorithm_version") == ndvi_revision.SIGNED_NATIVE,
            "asset_status": asset.get("asset_status"),
            "processing_job_id": asset.get("processing_job_id"),
            "created_at": asset.get("created_at"),
            **({"drone_image": True} if asset.get("drone_image") is True else {}),
        }
        field_layers.setdefault(field_id, [])
        if layer_id not in field_layers[field_id]:
            field_layers[field_id].append(layer_id)
        # The worker that made this image may hold it under a name of its own as well.
        for key in field_layers[field_id]:
            row = layers.get(key)
            if (
                row
                and row.get("cog_url") == asset["cog_url"]
                and row.get("index") == internal
                and str(row.get("tenant_id") or "") == str(tenant_id or "")
                and utc_day(row.get("acquisition_date")) == utc_day(acquisition_date)
            ):
                for mark, holds in (
                    ("successor_unreadable", stands_in),
                    ("image_unreadable", unreadable),
                ):
                    row.pop(mark, None)
                    if holds:
                        row[mark] = True
        return await _with_drone_verdict(layers[layer_id], tenant_id, logger, required=required)
    except ndvi_revision.NoReadyNativeAsset:
        raise
    except Exception as exc:  # noqa: BLE001
        if required or confirmed:
            # Whatever stopped it, the store did not say that the day has no image.
            raise ConnectionError("raster lookup failed") from exc
        if logger:
            logger.warning("DB rehydrate skipped (%s): %s", field_id, type(exc).__name__)
        return None


async def _with_drone_verdict(layer, tenant_id, logger, *, required):
    """A copy of a drone layer with its inspection as the store holds it now; others unchanged.

    The copy keeps the verdict out of memory, where a withdrawal would not reach it."""
    if not drone_quality.is_drone(layer):
        return layer
    import db_persist
    from raster_read_pool import connect

    conn = await connect(db_persist.DATABASE_URL, db_persist._connect)
    try:
        if conn is None:
            raise ConnectionError("raster_store_unavailable")
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, false)", str(tenant_id or "")
        )
        records = await drone_quality.fetch(conn, tenant_id, [layer])
    except Exception as exc:  # noqa: BLE001 - could not look: refused as such, or raised by contract
        if required:
            raise ConnectionError("drone quality lookup failed") from exc
        if logger:
            logger.warning("drone quality lookup failed: %s", type(exc).__name__)
        records = None
    finally:
        if conn is not None:
            await conn.close()
    return await drone_quality.judged(records, layer)


async def resolve_field_layer(
    field_id: str,
    index: str,
    date: str,
    *,
    layers: dict[str, dict[str, Any]],
    field_layers: dict[str, list[str]],
    tenant_getter: Callable[[], str | None],
    logger: Any,
    object_store_module: Any,
) -> dict[str, Any] | None:
    """Resolve a field layer with strict-date semantics: the store decides, memory only holds.

    A copy in memory answers while the store still names its file: another worker may have withdrawn
    or replaced it since. A store that answers "none" is an answer, and every copy it no longer holds
    is withdrawn here too. A failed lookup raises, and a missing file cannot authorize a
    cached substitute. Only local development with no catalogue uses memory as its source.
    """
    import db_persist
    from raster_security_context import _ownership_source_expected

    internal = normalize_index(index)
    tenant_id = tenant_getter()
    stored = _ownership_source_expected(db_persist)
    if stored and not db_persist.DATABASE_URL:
        raise ConnectionError("raster_store_unavailable")
    exact = bool(date and date != "latest")
    if exact:
        date = utc_day(date)
        if date is None:
            return None
    mem = find_field_layer(layers, field_layers, field_id, index, date, tenant_id=tenant_id)
    native = ndvi_revision.is_native_layer(mem)
    # Listed before the store is asked: what is published in the meantime its answer does not know.
    copies = [
        (utc_day(row.get("acquisition_date")), row)
        for row in map(layers.get, field_layers.get(field_id, []))
        if row
        and row.get("index") == internal
        and str(row.get("tenant_id") or tenant_id or "") == str(tenant_id or "")
    ]

    try:
        durable = await rehydrate_field_layer_from_db(
            field_id,
            internal,
            date or "latest",
            layers=layers,
            field_layers=field_layers,
            tenant_getter=tenant_getter,
            logger=logger,
            object_store_module=object_store_module,
            **({"confirm_absence": True} if native or (mem is not None and tenant_id) else {}),
            **({"confirmed": True} if stored else {}),
        )
    except ndvi_revision.NoReadyNativeAsset:
        for day, row in copies:
            if not exact or day == date:
                row["asset_status"] = "stale"
        return None
    if durable is None:
        return None if stored else mem

    # What this worker holds of the same product in another file was made before the file the store
    # names; a signed version beside a legacy one it names was rejected. Withdraw them, so a later
    # outage cannot bring them back. Another scene or geometry of that day proves nothing about them,
    # and the maker's copy of an image that is not native names no geometry: that one stays.
    durable_day = utc_day(durable.get("acquisition_date"))
    if durable_day is None:
        if stored:
            raise ConnectionError("raster_lookup_failed")
        return None
    durable_scope, algorithm = ndvi_revision.scope(durable), durable.get("algorithm_version")
    legacy = algorithm == ndvi_revision.LEGACY_NATIVE
    for day, row in copies:
        newer = bool(not exact and day and day > durable_day)
        replaced = (
            day == durable_day
            and durable_scope is not None
            and ndvi_revision.scope(row) == durable_scope
            and row.get("cog_url") != durable["cog_url"]
            and (
                row.get("algorithm_version") == algorithm
                or (legacy and row.get("algorithm_version") == ndvi_revision.SIGNED_NATIVE)
            )
        )
        if newer or replaced:
            row["asset_status"] = "stale"
    return durable


_pending_reads: ContextVar[list | None] = ContextVar("raster_pending_reads", default=None)


def checked_answer(endpoint):
    """Confirm the whole answer together, including images read before the slowest day."""

    @wraps(endpoint)
    async def checked(*args, **kwargs):
        import db_persist
        from raster_field_runtime import store_must_answer

        pending = []
        scope = _pending_reads.set(pending)
        try:
            with store_must_answer():
                answer = await endpoint(*args, **kwargs)
                if pending:
                    await db_persist.confirm_asset_versions(pending)
                return answer
        finally:
            _pending_reads.reset(scope)

    return checked


async def confirm_after_read(layer, requested):
    """Refuse a decision if its catalogue row was withdrawn or replaced during raster I/O.

    Use a fresh read lease, never hold a transaction waiting for the object store.
    A display-only predecessor already carries a refusal for all decision callers.
    """
    import db_persist

    if not db_persist.DATABASE_URL or layer.get("successor_unreadable"):
        return
    if layer.get("_catalogue_version"):
        pending = _pending_reads.get()
        if pending is None:
            await db_persist.confirm_asset_versions([(layer, requested)])
        else:
            pending.append((layer, requested))
        return
    row = await db_persist.fetch_latest_asset(
        layer["field_id"], layer["index"], requested, tenant_id=layer["tenant_id"], required=True
    )
    keys = (
        "acquisition_date",
        "scene_id",
        "cog_url",
        "geometry_revision",
        "field_geometry_hash",
        "algorithm_version",
        "processing_job_id",
        "created_at",
        "asset_status",
        "cloud_pct",
        "valid_pixel_ratio",
        "cloud_mask_applied",
        "coverage_ratio",
        "field_coverage",
        "quality_score",
        "qa_mask_version",
        "confidence",
        "quality",
        "index_quality_flags",
    )
    if not row or any(row.get(k) != layer.get(k) for k in keys):
        raise ConnectionError("raster_publication_changed")


async def rvi_from_sar_cog(
    field_id: str,
    date: str,
    *,
    layers: dict[str, dict[str, Any]],
    field_layers: dict[str, list[str]],
    tenant_getter: Callable[[], str | None],
    logger: Any,
    object_store_module: Any,
) -> tuple[float | None, dict[str, Any] | None]:
    """RVI of the field's newest dual-band SAR COG, and whether that image may be approved.

    The image is stored as ``rvi`` or as ``sar``. ``latest`` asks each for its own newest day, so
    the newer of the two answers: an older mean would pass for today's. The evidence is that of
    every other index (``raster_indices_evidence.assess_layer``), and says so when an image exists
    and gives no mean. (None, None) without an image.
    """
    import raster_indices_evidence

    found = []
    for index in ("rvi", "sar"):
        layer = await resolve_field_layer(
            field_id,
            index,
            date,
            layers=layers,
            field_layers=field_layers,
            tenant_getter=tenant_getter,
            logger=logger,
            object_store_module=object_store_module,
        )
        if layer is not None:
            found.append((layer, raster_indices_evidence.assess_layer({**layer, "index": index})))
    if not found:
        return None, None
    days = [utc_day(layer.get("acquisition_date")) or "" for layer, _ in found]
    newest = [pair for pair, day in zip(found, days, strict=True) if day == max(days)]
    # Of two images of one day, the approved one, and the other if it can't be read.
    newest.sort(key=lambda pair: not pair[1]["sufficient"])
    unreadable = False
    for layer, evidence in newest:
        try:
            mean = _rvi_mean(field_id, object_store_module.to_gdal_path(layer["cog_url"]), logger)
        except CogReadFailure:
            unreadable = True
            continue
        if mean is not None:
            await confirm_after_read(layer, date)
            return mean, evidence
    evidence = newest[0][1]
    if unreadable:
        evidence = {**evidence, "image_unreadable": True}
    reasons = [*evidence["reasons"], "radar_image_gives_no_mean"]
    return None, {**evidence, "sufficient": False, "reasons": reasons}


def _rvi_mean(field_id: str, path: str, logger: Any) -> float | None:
    try:
        import numpy as np
        from sar_rvi import read_rvi

        with open_image(path) as src:
            rvi = read_rvi(src)
    except StoreUnavailable:
        raise
    except OSError as exc:
        raise CogReadFailure(type(exc).__name__) from exc
    except Exception:  # noqa: BLE001
        return None
    if rvi is None:
        logger.warning("SAR COG for %s is not a VV/VH pair of a declared unit: refused", field_id)
        return None
    values = rvi[np.isfinite(rvi)]
    return round(float(values.mean()), 4) if values.size else None


async def real_field_grid(
    field_id: str,
    index: str,
    date: str,
    grid: int,
    *,
    layers: dict[str, dict[str, Any]],
    field_layers: dict[str, list[str]],
    tenant_getter: Callable[[], str | None],
    logger: Any,
    object_store_module: Any,
) -> dict[str, Any] | None:
    """Return a real COG-backed field grid, never a simulated fallback."""
    layer = await resolve_field_layer(
        field_id,
        index,
        date,
        layers=layers,
        field_layers=field_layers,
        tenant_getter=tenant_getter,
        logger=logger,
        object_store_module=object_store_module,
    )
    if layer is None:
        return None
    return grid_from_cog(layer, index, date, grid, object_store_module)


def field_change_refusal(
    grid_a: dict[str, Any], grid_b: dict[str, Any], *, date_a: str, date_b: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """بوّابة قابليّة المقارنة لشبكتي ``/v1/fields/{field_id}/change`` قبل أيّ طرح.

    تساوي rows/cols لا يُثبت أنّ الخلايا تقابل الأرض نفسها، ولا يُطرح رصدٌ رفضته بوّابة
    جودته. يُعاد استعمال عقد ``/v1/change/detect`` (``ChangeGridIdentity`` +
    ``change_grid_alignment_error``: CRS + affine + geometry_revision + الأبعاد) وتُفحص بوّابة
    كلّ جانب (``eligible_observation_product``). يُرجِع ``(refusal, None)`` بحمولة
    ``not_assessable`` بلا أرقام تغيّر، أو ``(None, identity)`` بالهويّة المشتركة.
    """
    from pydantic import ValidationError
    from raster_api_models import ChangeGridIdentity, change_grid_alignment_error
    from raster_indicator_product import eligible_observation_product

    sides = ((date_a, grid_a), (date_b, grid_b))
    quality_failed = [d for d, g in sides if eligible_observation_product(g) is None]
    reasons = ["change_grid_quality_gate_failed"] if quality_failed else []
    identities: list[ChangeGridIdentity] = []
    for _, g in sides:
        if g.get("grid_identity") is None:
            reasons.append("change_grid_spatial_identity_required")
            break
        try:
            identities.append(ChangeGridIdentity.model_validate(g["grid_identity"]))
        except ValidationError:
            reasons.append("change_grid_spatial_identity_invalid")
            break
    else:
        error = change_grid_alignment_error(*identities, grid_a["grid"], grid_b["grid"])
        if error:
            reasons.append(error)
    if not reasons:
        return None, identities[0].model_dump(mode="json", exclude_none=True)
    return {
        "date_a": grid_a.get("date", date_a),
        "date_b": grid_b.get("date", date_b),
        "real_data": False,
        "available": False,
        "status": "not_assessable",
        "reason_codes": reasons,
        "quality_failed_dates": quality_failed,
        "note": "شبكتا التاريخين غير قابلتين للمقارنة (محاذاة مكانيّة/نسخة هندسة غير مُثبَتة، "
        "أو بوّابة جودة مرفوضة، أو صورة درون مقابل صورة قمر) — لا تغيّر مُفبرَك",
    }, None
