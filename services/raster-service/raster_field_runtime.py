"""Field-router runtime façade without importing main.py.

This adapter exists to finish the staged router decomposition: ``routers/fields.py``
can use the already-extracted modules directly while preserving the legacy helper
names that its endpoint code still expects.
"""

from __future__ import annotations

import functools
import logging
import os
import sys
from contextlib import contextmanager
from datetime import UTC, datetime

import layer_lookup
import object_store
import raster_api_models as api_models
import raster_backfill_scene_processing
import raster_cdse_processing
import raster_date_geo
import raster_field_clip
import raster_processing_runtime
import raster_quality
import raster_runtime_state
import raster_security_context
import raster_settings
import scene_policy
import stac_search as stac_search_helpers
import tile_cache_io
import tile_cache_maint
import tile_observability
from anyio import CapacityLimiter, to_thread
from anyio.lowlevel import RunVar
from fastapi import Header, HTTPException
from raster_indicator_product import FOR_VIEWING, for_viewing

logger = logging.getLogger("raster-service")

# API models/enums re-exported for router type hints and object construction.
IndicatorKind = api_models.IndicatorKind
SourceFormat = api_models.SourceFormat
JobStatus = api_models.JobStatus
BandMapping = api_models.BandMapping
ProcessRequest = api_models.ProcessRequest
ProcessFromStacRequest = api_models.ProcessFromStacRequest
ProcessCdseRequest = api_models.ProcessCdseRequest
HistoricalBackfillRequest = api_models.HistoricalBackfillRequest
ProcessDateRequest = api_models.ProcessDateRequest
GeoParquetExportRequest = api_models.GeoParquetExportRequest
PrescriptionRequest = api_models.PrescriptionRequest
FieldChangeRequest = api_models.FieldChangeRequest

# Runtime registries.
_jobs = raster_runtime_state.JOBS
_layers = raster_runtime_state.LAYERS
_field_layers = raster_runtime_state.FIELD_LAYERS

# Settings / constants.


def _upload_dir() -> str:
    main_mod = sys.modules.get("main")
    return getattr(main_mod, "UPLOAD_DIR", raster_settings.UPLOAD_DIR)


UPLOAD_DIR = raster_settings.UPLOAD_DIR
TITILER_URL = raster_settings.TITILER_URL
SENTINEL_COLLECTION = raster_settings.SENTINEL_COLLECTION
LANDSAT_UNIQUE_INDICES = raster_settings.LANDSAT_UNIQUE_INDICES
LANDSAT_DIRECT_RASTER_INDICES = raster_settings.LANDSAT_DIRECT_RASTER_INDICES
LANDSAT_DERIVED_INDICES = raster_settings.LANDSAT_DERIVED_INDICES
LANDSAT_DUPLICATE_SENTINEL_INDICES = raster_settings.LANDSAT_DUPLICATE_SENTINEL_INDICES
_TRANSPARENT_PNG = raster_settings.TRANSPARENT_PNG

# Backfill scene selection policy.
NDVI_PULL_MIN_CLEAR_PCT = scene_policy.NDVI_PULL_MIN_CLEAR_PCT
NDVI_HIGH_QUALITY_CLEAR_PCT = scene_policy.NDVI_HIGH_QUALITY_CLEAR_PCT
NDVI_PULL_MIN_SPACING_DAYS = scene_policy.NDVI_PULL_MIN_SPACING_DAYS
NDVI_PULL_TARGET_SPACING_DAYS = scene_policy.NDVI_PULL_TARGET_SPACING_DAYS
_select_backfill_scenes_by_policy = scene_policy.select_backfill_scenes_by_policy

# Security / tenancy helpers.
_REQ_TENANT = raster_security_context.REQ_TENANT
# Stored-geometry clip helpers live in raster_field_clip (no import cycle); names kept.
_reject_stale_revision = raster_field_clip._reject_stale_revision
_clip_on_stored_field = raster_field_clip._clip_on_stored_field
bind_clip_to_stored_field = raster_field_clip.bind_clip_to_stored_field
_public_cog_url = raster_security_context.public_cog_url


def _require_service_token(x_agent_token: str | None = Header(None)) -> None:
    main_mod = sys.modules.get("main")
    token = getattr(main_mod, "AGENT_TOKEN", raster_settings.AGENT_TOKEN)
    raster_security_context.require_service_token(x_agent_token, token)


async def _require_field_tenant(
    field_id: str, *, hide_existence: bool = False, owner_lookup=None
) -> None:
    if owner_lookup is None:
        owner_lookup = getattr(sys.modules.get("main"), "_field_owner", None)
    await raster_security_context.require_field_tenant(
        field_id,
        hide_existence=hide_existence,
        layers=_layers,
        field_layers=_field_layers,
        logger=logger,
        owner_lookup=owner_lookup,
    )


async def _cdse_request_on_stored_field(
    field_id: str, req: api_models.ProcessCdseRequest, owner: str
) -> api_models.ProcessCdseRequest:
    """هندسة process-cdse ومراجعتها من جدول ``fields`` (مصدر الحقيقة) لا من جسم الطلب (T10).

    هندسة الجسم كانت تُقصّ بها الطبقات وتُحفَظ باسم الحقل، فيُعالَج أيّ مضلّع تحت معرّف
    حقل. مع قاعدة: الهندسة المخزّنة تحكم (وbbox يُشتقّ منها) والجسم يُتجاهَل؛ غيابها ⇒ 400.
    ومراجعتها (``geometry_revision``) تُقرأ معها في جملة واحدة وتُختَم على الطلب: مراجعةُ
    الجسم كانت تبقى فتُحفَظ N نَسَباً لأصلٍ قُصّ بهندسة N+1 (مراجعة PR #1324). مراجعةٌ في
    الجسم تخالف المخزّنة ⇒ 409 ``stale_geometry_revision`` بلا مهمّة، لا خلط نَسَب.
    بلا قاعدة (وضع مقصود، كفحص الملكيّة بالذاكرة) لا سجلّ نقارن به فتبقى هندسة الجسم.
    والمستأجر ``owner`` (مستأجر السياق) يُثبَّت على الطلب فتُنسَب الطبقات لمالكها.
    """
    import db_persist as _dbp

    geometry, bbox, revision = req.geometry, list(req.bbox), req.geometry_revision
    if _dbp.DATABASE_URL:
        try:
            stored = await _dbp.fetch_field_geometry_with_revision(field_id, _REQ_TENANT.get())
        except Exception as e:  # noqa: BLE001 — تعذّر جلب الهندسة ⇒ 503 صادق
            raise HTTPException(503, "تعذّر جلب هندسة الحقل المخزّنة") from e
        geometry = (stored or {}).get("geometry")
        bbox = _bbox_from_geojson(geometry)
        if geometry is None or bbox is None:
            raise HTTPException(400, "هندسة الحقل المخزّنة غير متاحة لمعالجة CDSE")
        revision = stored.get("revision")
        _reject_stale_revision(req.geometry_revision, revision)
        if req.geometry is not None and req.geometry != geometry:
            logger.warning("process-cdse field=%s: body geometry ignored (stored wins)", field_id)
    return req.model_copy(
        update={
            "geometry": geometry,
            "bbox": bbox,
            "geometry_revision": revision,
            "tenant_id": owner,
        }
    )


def _clip_resolvable(req) -> bool:
    """هل سيُحلّ لهذا الطلب مضلّع قصّ؟ — لحارس process-from-stac الذي يسبق فحص المستأجر.

    كان الحارس يفحص ``req.clip_polygon_geojson`` الخام، فيُرفَض 422 ``radiometry_unresolved``
    طلبٌ بلا مضلّع قبل أن يُطبَّق افتراض T10 (الهندسة المخزّنة) — مراجعة #1330. مع قاعدة
    يُرجِع ``_clip_on_stored_field`` دائماً مضلّعاً غير فارغ أو يرفع (400/409/503)، فالقصّ
    محلولٌ حتماً؛ بلا قاعدة يبقى مضلّع الجسم وحده. فيُحكَم على الطلب الموروث مبكّراً بلا قراءة.
    """
    import db_persist as _dbp

    return bool(req.clip_polygon_geojson) or bool(_dbp.DATABASE_URL)


def _cdse_job_record(job_id: str, owner: str, req, gate_decision) -> dict:
    """سجلّ مهمّة process-cdse المعلَّقة، مربوطاً بمستأجِره وبقرار بوّابة satellite_cdse."""
    job_record = {
        "job_id": job_id,
        "tenant_id": owner,
        "status": JobStatus.pending,
        "progress_pct": 0,
        "created_at": datetime.now(UTC).isoformat(),
        "indicators": list(req.indicators),
        "provider": "cdse",
    }
    if gate_decision is not None:
        # Bind the job to the exact activation generation it was authorized under (proof #4/#5):
        # a later revoke/expiry bumps the generation, so the persisted evidence is non-repudiable.
        job_record["gate"] = gate_decision.evidence()
    return job_record


def _safe_raster_source(url: str | None) -> str:
    return raster_security_context.safe_raster_source(
        url,
        upload_dir=_upload_dir(),
        blocked_hosts=raster_settings.SSRF_BLOCKED_HOSTS,
    )


# Date/geometry helpers.
_bbox_from_geojson = raster_date_geo.bbox_from_geojson
_month_windows = raster_date_geo.month_windows


def _backfill_date_range(req: api_models.HistoricalBackfillRequest):
    return raster_date_geo.backfill_date_range(req, api_models.BACKFILL_PRESET_MONTHS)


# STAC helpers.


async def _stac_search(bbox, dt_start, dt_end, max_cloud, limit):
    main_mod = sys.modules.get("main")
    patched = getattr(main_mod, "_stac_search", None)
    if patched is not None and patched is not _stac_search:
        return await patched(bbox, dt_start, dt_end, max_cloud, limit)
    return await stac_search_helpers.stac_search(bbox, dt_start, dt_end, max_cloud, limit)


async def _stac_search_landsat_unique(bbox, dt_start, dt_end, max_cloud, limit):
    main_mod = sys.modules.get("main")
    patched = getattr(main_mod, "_stac_search_landsat_unique", None)
    if patched is not None and patched is not _stac_search_landsat_unique:
        return await patched(bbox, dt_start, dt_end, max_cloud, limit)
    return await stac_search_helpers.stac_search_landsat_unique(
        bbox, dt_start, dt_end, max_cloud, limit
    )


# Layer/grid helpers.
_normalize_index = layer_lookup.normalize_index
_display_index = layer_lookup.display_index


def _grid_from_cog(layer: dict, index: str, date: str, grid: int) -> dict | None:
    if layer.get("_report_cog_io_failure") and not object_store.exists_locally(layer["cog_url"]):
        raise layer_lookup.CogReadFailure("asset unavailable")
    return layer_lookup.grid_from_cog(
        layer, index, date, grid, object_store, cache_tenant=_REQ_TENANT.get()
    )


@contextmanager
def store_must_answer():
    """For an answer to decide on: a store that cannot be asked is said so, and may be asked again."""
    try:
        yield
    except ConnectionError as exc:
        raise HTTPException(503, "raster_lookup_failed") from exc


async def _resolve_field_layer(
    field_id: str, index: str, date: str, *, required: bool = False
) -> dict | None:
    """``required`` (``layer_lookup.resolve_field_layer``): for every caller that leads to a decision."""
    with store_must_answer():
        return await layer_lookup.resolve_field_layer(
            field_id,
            index,
            date,
            layers=_layers,
            field_layers=_field_layers,
            tenant_getter=_REQ_TENANT.get,
            logger=logger,
            object_store_module=object_store,
            required=required,
        )


def _as_found(layer, result):
    for mark in FOR_VIEWING:
        if result and layer.get(mark) and not result.get(mark):
            result = for_viewing(result, mark)
    return result


async def read_to_decide(layer, field_id, index, date, grid, reader):
    """``read_resolved_grid`` for a caller that decides on the grid.

    An image that exists and cannot be read is told apart from one without a measurement (None): its
    answer holds the mark alone, which passes no gate.
    """
    with store_must_answer():
        try:
            return await read_resolved_grid(
                layer, field_id, index, date, grid, reader, required=True
            )
        except layer_lookup.CogReadFailure:
            logger.warning("image of %s (%s, %s) cannot be read", field_id, index, date)
            return layer, {"image_unreadable": True}


async def grid_to_decide(field_id: str, index: str, date: str, grid: int) -> dict | None:
    layer = await _resolve_field_layer(field_id, index, date, required=True)
    if layer is None:
        return None
    return (await read_to_decide(layer, field_id, index, date, grid, _grid_from_cog))[1]


# Of a layer the store does not answer for: what GDAL remembers of its image is only looked at.
SHOWN = {"_only_shown": True, "image_unconfirmed": True}


async def read_resolved_grid(layer, field_id, index, date, grid, reader, *, required=False):
    """Return the actual source alongside its grid, trying one predecessor only on COG I/O failure.

    ``required``: the caller answers for the measurement. The predecessor's lookup must succeed (as in
    ``rehydrate_field_layer_from_db``), and an image that cannot be read raises ``CogReadFailure``:
    None would read as a day without a measurement. A store that does not answer raises
    ``ConnectionError``.

    Whoever asks, the image is read from the store itself (``object_store.open_to_decide``): what
    the map shows is also read by services that decide on it. When the store does not answer, what
    is remembered of the image is shown, marked ``image_unconfirmed``.

    A predecessor's answer is marked ``successor_unreadable`` for every caller, however the
    predecessor was found: it may be shown, and nothing may be decided on it.
    """
    ask = (field_id, index, date, grid, reader)
    if required:
        return await _read_or_predecessor({**layer, "_report_cog_io_failure": True}, *ask, required)
    try:
        return await _read_or_predecessor({**layer, "_for_the_map": True}, *ask, required)
    except ConnectionError as lost:
        found, result = await _read_or_predecessor({**layer, **SHOWN}, *ask, required)
        if result is None:  # nothing to show, and nobody said that there is nothing
            raise HTTPException(503, "raster_lookup_failed") from lost
        return found, result


async def _read_or_predecessor(layer, field_id, index, date, grid, reader, required):
    shown = {mark: layer[mark] for mark in ("_for_the_map", *SHOWN) if mark in layer}
    if not layer.get("signed_ndvi_verified"):
        return layer, _as_found(layer, await run_raster_io(reader, layer, index, date, grid))
    try:
        asked = {**layer, "_report_cog_io_failure": True}
        result = await run_raster_io(reader, asked, index, date, grid)
        return layer, _as_found(layer, result)  # A decoded NoData raster remains NoData.
    except layer_lookup.CogReadFailure as unread:
        prior = await layer_lookup.rehydrate_field_layer_from_db(
            field_id,
            "ndvi",
            layer["acquisition_date"],
            layers=_layers,
            field_layers=_field_layers,
            tenant_getter=_REQ_TENANT.get,
            logger=logger,
            object_store_module=object_store,
            unreadable_signed_uri=layer["cog_url"],
            **({"required": True} if required else {}),
        )
        if prior is None:
            if required:
                raise
            return layer, None
        prior = {**prior, **shown, **({"_report_cog_io_failure": True} if required else {})}
        result = await run_raster_io(reader, prior, index, date, grid)
        if required and result is None:
            raise layer_lookup.CogReadFailure(str(unread)) from unread
        return prior, _as_found({**prior, "successor_unreadable": True}, result)


async def _real_field_grid(
    field_id: str,
    index: str,
    date: str,
    grid: int,
    *,
    required: bool = False,
) -> dict | None:
    # Same contract as layer_lookup.real_field_grid, but the COG read runs off the loop (R9).
    import db_persist

    if required and db_persist.DATABASE_URL:
        # A local layer may have been withdrawn or superseded by a different worker.
        layer = await layer_lookup.rehydrate_field_layer_from_db(
            field_id,
            index,
            date,
            layers={},
            field_layers={},
            tenant_getter=_REQ_TENANT.get,
            logger=logger,
            object_store_module=object_store,
            required=True,
        )
    else:
        layer = await _resolve_field_layer(field_id, index, date)
    if layer is None:
        return None
    _, result = await read_resolved_grid(
        layer, field_id, index, date, grid, _grid_from_cog, required=required
    )
    return result


# R9: Blocking raster I/O off the event loop, bounded.
# قراءة GDAL/rasterio متزامنة داخل معالج async على عامل uvicorn واحد كانت تُجمّد الخدمة كلّها
# خلف COG بعيد بطيء. تُنفَّذ في خيط بحدّ تزامن (RASTER_IO_CONCURRENCY) كي لا تستهلك الخيوط
# كلّها؛ والمحدِّد لكلّ حلقة أحداث (RunVar) كمحدِّد anyio الافتراضيّ نفسه.
_RASTER_IO_LIMITER: RunVar[CapacityLimiter] = RunVar("raster_io_limiter")


def raster_io_concurrency() -> int:
    try:
        return max(1, int(os.getenv("RASTER_IO_CONCURRENCY", "8")))
    except ValueError:
        return 8


def _raster_io_limiter() -> CapacityLimiter:
    try:
        return _RASTER_IO_LIMITER.get()
    except LookupError:
        limiter = CapacityLimiter(raster_io_concurrency())
        _RASTER_IO_LIMITER.set(limiter)
        return limiter


async def run_raster_io(func, /, *args, **kwargs):
    """Run a blocking GDAL/rasterio call in a worker thread under the raster I/O limiter."""
    call = functools.partial(func, *args, **kwargs)
    return await to_thread.run_sync(call, limiter=_raster_io_limiter())


def _read_index_pixel(path: str, lon: float, lat: float) -> float | None:
    """Open ``path`` and sample the index pixel (blocking; call via ``run_raster_io``)."""

    with object_store.open_image(path) as src:
        return _sample_index_pixel(src, lon, lat)


class InvalidPixelSource(ValueError):
    """The raster cannot supply a georeferenced scalar measurement."""


def _sample_index_pixel(src, lon: float, lat: float) -> float | None:
    """قيمة بكسل المؤشّر عند (lon, lat) بـEPSG:4326 من راستر مفتوح، أو None إن لم تصلح.

    ``IndexError`` إن وقعت النقطة خارج الراستر. ``masked=True``: القناع الداخليّ للبيانات
    يُبطل البكسل كما يُبطله nodata — بدونه تُرجَع قيمة بكسل مخفيّ كأنّها صالحة (T10).
    """
    import math

    import numpy as np
    from rasterio.enums import ColorInterp
    from rasterio.warp import transform

    if src.crs is None:
        raise InvalidPixelSource("نظام إحداثيات طبقة المؤشر غير معروف")
    if any(band != ColorInterp.alpha for band in src.colorinterp[1:]):
        raise InvalidPixelSource("تتطلب قراءة البكسل طبقة مؤشر أحادية القيم")
    xs, ys = [lon], [lat]
    if str(src.crs).upper() not in ("EPSG:4326", "OGC:CRS84"):
        xs, ys = transform("EPSG:4326", src.crs, xs, ys)
    row, col = src.index(xs[0], ys[0])
    if row < 0 or col < 0 or row >= src.height or col >= src.width:
        raise IndexError("point outside raster")
    value = next(src.sample([(xs[0], ys[0])], masked=True))[0]
    if value is np.ma.masked or (src.nodata is not None and value == src.nodata):
        return None
    return float(value) if math.isfinite(float(value)) else None


def _tile_cache_enabled() -> bool:
    return os.getenv("TILE_CACHE_ENABLED", "true").lower() == "true"


def _tile_cache_key(
    field_id: str,
    index: str,
    date: str,
    z: int,
    x: int,
    y: int,
    tenant_id: str | None,
    v: str | None = None,
) -> str:
    return tile_cache_io.tile_cache_key(
        _upload_dir(),
        tile_cache_maint.safe_cache_segment,
        field_id,
        index,
        date,
        z,
        x,
        y,
        tenant_id,
        v,
    )


def _read_tile_cache(path: str) -> bytes | None:
    return tile_cache_io.read_tile_cache(path, enabled=_tile_cache_enabled())


def _write_tile_cache(path: str, data: bytes) -> None:
    try:
        tile_cache_io.write_tile_cache(path, data, enabled=_tile_cache_enabled())
    except OSError as exc:
        logger.warning("tile cache write skipped: %s", type(exc).__name__)


# Quality/observability.
_pixel_quality = raster_quality.pixel_quality
_obs_inc = tile_observability.obs_inc


# Job runners.
def _run_processing(job_id: str, req: api_models.ProcessRequest) -> None:
    main_mod = sys.modules.get("main")
    patched = getattr(main_mod, "_run_processing", None)
    if patched is not None and patched is not _run_processing:
        return patched(job_id, req)
    return raster_processing_runtime.run_processing(job_id, req)


def _run_cdse_processing(job_id: str, field_id: str, req: api_models.ProcessCdseRequest) -> None:
    ctx = raster_processing_runtime.make_processing_context()
    ctx.IndicatorKind = api_models.IndicatorKind
    ctx.SourceFormat = api_models.SourceFormat
    ctx.BandMapping = api_models.BandMapping
    ctx._rank_scenes = scene_policy.rank_scenes
    ctx._bbox_from_geojson = raster_date_geo.bbox_from_geojson
    raster_cdse_processing.run_cdse_processing(ctx, job_id, field_id, req)


def _process_backfill_scene_cdse(
    scene: dict,
    index: str,
    field_id: str,
    tenant_id: str | None,
    clip: dict | None,
    geometry_revision,
    jid: str,
) -> None:
    ctx = raster_processing_runtime.make_processing_context()
    ctx.IndicatorKind = api_models.IndicatorKind
    ctx.SourceFormat = api_models.SourceFormat
    ctx.BandMapping = api_models.BandMapping
    ctx._bbox_from_geojson = raster_date_geo.bbox_from_geojson
    raster_backfill_scene_processing.process_backfill_scene_cdse(
        ctx, scene, index, field_id, tenant_id, clip, geometry_revision, jid
    )


def _field_revision_identity(layer: dict) -> tuple:
    grid = layer.get("grid_identity")
    grid = grid if isinstance(grid, dict) else {}
    return (
        layer.get("geometry_revision"),
        layer.get("field_geometry_hash"),
        grid.get("geometry_revision"),
        grid.get("field_geometry_hash"),
        layer.get("qa_mask_version"),
    )


def _versioned_field_asset(asset: dict, index: str | None) -> bool:
    return bool(index == "ndvi" and asset.get("algorithm_version")) or any(
        value is not None for value in _field_revision_identity(asset)
    )


def _local_tile_path(path: str) -> bool:
    return bool(path) and "://" not in path and not path.startswith("/vsi")


def _local_tile_stamp(path: str) -> list | None:
    """Local raster and GDAL sidecars; an absent/unreadable source is uncacheable."""
    import stat

    stamp = []
    for suffix in ("", ".msk", ".aux.xml", ".ovr", ".msk.ovr", ".ovr.msk"):
        try:
            meta = os.stat(path + suffix)
        except FileNotFoundError:
            if not suffix:
                return None
            continue
        except OSError:
            return None
        if not stat.S_ISREG(meta.st_mode):
            return None
        stamp.append(
            (suffix, meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns)
        )
    return stamp


def tile_asset_revision(
    layer: dict, cog_path: str, date: str, v: str | None
) -> tuple[str, str, bool]:
    """``(resolved_date, version, cacheable)`` for a resolved field tile asset.

    The cache key follows the resolved asset (URI, capture day, revision columns and, for a
    local file, its change stamps including masks and overviews), not the requested date.
    A remote asset without a revision may be overwritten at the same URI, so it is not cacheable.
    """
    import hashlib
    import json

    from raster_available_dates import utc_day

    resolved_date = utc_day(layer.get("acquisition_date")) or date
    revision = [layer.get(key) for key in ("created_at", "processing_job_id", "data_available_at")]
    cacheable = any(revision)
    if _local_tile_path(cog_path):
        # A caller's stale v must not create another copy or override the file revision.
        stamp = _local_tile_stamp(cog_path)
        if stamp is None:
            return resolved_date, "", False
        cacheable = True
        revision.append(stamp)
        v = None
    identity = json.dumps(
        [
            layer["cog_url"],
            resolved_date,
            *revision,
            layer.get("algorithm_version"),
            v,
            *_field_revision_identity(layer),
        ],
        default=str,
    )
    return resolved_date, hashlib.sha256(identity.encode()).hexdigest(), cacheable


def tilejson_asset_version(layer: dict | None, date: str, v: str | None) -> tuple[str, str]:
    """The resolved day and version; an unavailable local file has no version."""
    import hashlib

    from raster_available_dates import utc_day

    asset = layer or {}
    resolved_date = utc_day(asset.get("acquisition_date")) or date
    path = object_store.to_gdal_path(asset.get("cog_url") or "")
    if _local_tile_path(path):
        return tile_asset_revision(asset, path, date, None)[:2]
    if _versioned_field_asset(asset, asset.get("index")):
        from json import dumps

        version = dumps(
            [
                asset.get("cog_url"),
                asset.get("algorithm_version"),
                asset.get("created_at"),
                asset.get("processing_job_id"),
                asset.get("data_available_at"),
                *_field_revision_identity(asset),
            ],
            default=str,
        )
        return resolved_date, hashlib.sha256(version.encode()).hexdigest()
    resolved_version = v or str(asset.get("created_at") or "")
    if not resolved_version:
        uri = asset.get("cog_url")
        resolved_version = hashlib.sha256(uri.encode()).hexdigest() if uri else "default"
    return resolved_date, resolved_version


# Field time series.
def _timeseries_point(real: dict, date: str) -> dict:
    """One ``/v1/fields/{id}/timeseries`` point from a real field grid (no invented values)."""
    product = real.get("indicator_product") or {}
    provenance = product.get("provenance") or {}
    return {
        "datetime": str(real.get("date") or date)[:10],
        "mean": real["stats"]["mean"],
        # Measured quality (RS-4) and the grid's own scene lineage (vegetation's
        # /v1/ndvi/current needs it) — None = "not reported", never a fabricated value.
        "valid_pixel_ratio": real.get("valid_pixel_ratio"),
        "coverage_ratio": real.get("coverage_ratio"),
        "cloud_pct": real.get("cloud_pct"),
        "scene_id": provenance.get("scene_id"),
        # S4-a: هويّة الأصل لا الرقم وحده — المشهد نفسه على حدٍّ أحدث للحقل أصلٌ آخر.
        # مراجعة الهندسة من هويّة الشبكة والأصل المقروء من نَسَب المنتج؛ None حين يغيب.
        "geometry_revision": (real.get("grid_identity") or {}).get("geometry_revision"),
        "source_uri": provenance.get("source_uri"),
        "published_observation": real.get("published_observation"),
        # W1-11: the product revision of this point (the producer's algorithm and QA mask), so
        # indicators-service serves a stored observation only for this exact revision; None
        # when the layer does not record it.
        "algorithm_version": provenance.get("algorithm_version"),
        "qa_mask_version": provenance.get("qa_mask_version"),
        **({"successor_unreadable": True} if real.get("successor_unreadable") else {}),
        # ADR-0061: one drone image is evidence of its day; a trend is not drawn through it.
        **({"drone_image": True} if "drone_quality" in real else {}),
        # Shown for diagnosis only: whoever infers something from a series leaves these points out.
        **(
            {
                "quality_gate_passed": False,
                "quality_gate_reasons": product.get("quality_gate_reasons") or [],
            }
            if product.get("quality_gate_passed") is False
            else {}
        ),
    }


async def _common_mask_analysis(
    field_id: str, points: list[dict], analysis: dict, min_common_coverage: float
) -> dict:
    """Recompute the field trend over the pixels valid in every scene (``common_mask=true``).

    Each point's source COG is resampled onto one field grid bound to the saved field
    geometry and its revision; see ``time_series.COMMON_MASK_RULE`` for scene exclusion.
    """
    import raster_field_coverage
    import time_series

    geometry = revision = None
    try:
        import db_persist

        saved = await db_persist.fetch_field_geometry_with_revision(field_id, _REQ_TENANT.get())
        if saved:
            geometry, revision = saved.get("geometry"), saved.get("revision")
    except Exception as exc:  # noqa: BLE001 — without the boundary the mask basis is declared
        logger.warning("common mask: field geometry unavailable (%s)", type(exc).__name__)
    scenes = [
        {
            "datetime": p.get("datetime"),
            "scene_id": p.get("scene_id"),
            "geometry_revision": p.get("geometry_revision"),
            "path": object_store.to_gdal_path(p["source_uri"]) if p.get("source_uri") else None,
            "excluded_reason": (
                "quality_gate_refused"
                if p.get("quality_gate_passed") is False
                else "drone_image"
                if p.get("drone_image")
                else None
            ),
        }
        for p in points
    ]
    try:
        aligned = await run_raster_io(
            raster_field_coverage.align_scenes_to_field_grid, scenes, geometry, revision
        )
    except ConnectionError as exc:
        raise HTTPException(503, "raster_lookup_failed") from exc
    except Exception as exc:  # noqa: BLE001 — declared as unavailable, never a silent fallback
        logger.warning("common mask: alignment failed (%s)", type(exc).__name__)
        aligned = None
    return time_series.apply_common_mask(
        analysis, points, aligned, min_common_coverage=min_common_coverage
    )


def tile_response_version(layer: dict, index: str, date: str, v, version: str, cache_path):
    """``(X-Sahool-Tile-Version, no_cache)`` for a rendered field tile.

    An asset with field/mask identity or versioned NDVI uses its TileJSON version,
    and a client holding a different ``v`` must not reuse a cached copy; "latest", an unversioned
    request and an uncacheable tile are never cached either.
    """
    authoritative = None
    if _local_tile_path(object_store.to_gdal_path(layer.get("cog_url") or "")):
        # Reuse the exact stamp used for the disk lookup, without a second stat.
        authoritative = version
    elif _versioned_field_asset(layer, index):
        authoritative = tilejson_asset_version(layer, date, None)[1]
    no_cache = (
        date == "latest"
        or not v
        or bool(layer.get("image_unconfirmed"))  # to be asked for again, not kept
        or cache_path is None
        or bool(authoritative and authoritative != v)
    )
    # Older, untyped layers echo an opaque caller version for compatibility.
    # This never selects bytes or permits reuse of a stale response.
    if v and not layer.get("index") and not _versioned_field_asset(layer, index):
        return v, no_cache
    return authoritative if authoritative is not None else (v or version), no_cache
