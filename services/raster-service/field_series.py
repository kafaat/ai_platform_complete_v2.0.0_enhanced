"""A field's index series: which days exist, their points, and what a current NDVI must prove."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import layer_lookup
import raster_field_runtime
import raster_http_policy as rhp
import raster_security_context
from fastapi import HTTPException
from raster_available_dates import utc_day
from raster_backfill_admission import layer_serves_timeseries
from raster_indicator_product import eligible_observation_product

# Said of a field whose newest image exists and cannot be read: neither its figure nor "none".
UNREADABLE = "raster_image_unreadable"


def asserted_tenant() -> str:
    """The tenant of a call between services, whose token the route has checked."""
    tenant = raster_security_context.REQ_TENANT.get()
    try:
        tenant = str(uuid.UUID(tenant)) if tenant else None
    except (ValueError, TypeError, AttributeError):
        tenant = None
    if not tenant:
        raise HTTPException(403, "tenant_required")
    return tenant


async def archived_days(
    field_id, index, tenant, cached_layers, list_asset_dates, *, required
) -> set[str]:
    """كلّ تواريخ الصور الحقيقيّة المتاحة للحقل والمؤشّر: من طبقات هذا العامل ثمّ ``raster_assets``.

    بلا القاعدة يصبح الخطّ الزمنيّ فارغاً بعد إعادة التشغيل رغم وجود الصور. لا تُنشأ نقاط هنا.

    With ``required`` the store alone answers, and a store that does not answer is said so:
    "no imagery" would advise a backfill. Without a store the series goes on with what is cached.
    """
    seen: set[str] = set()
    for layer in () if required else cached_layers:
        if layer_serves_timeseries(layer, index, tenant):
            day = utc_day(layer.get("acquisition_date"))
            if day:
                seen.add(day)
    # A cached historical day does not exhaust the durable date index: a
    # different worker can publish a later acquisition between two requests.
    if not seen or index == "ndvi":
        try:
            seen.update(
                await list_asset_dates(field_id, index, tenant_id=tenant, required=required)
            )
        except Exception as e:  # noqa: BLE001 — لا نكسر السلسلة الزمنية عند غياب DB
            if required:
                raise HTTPException(503, "raster_lookup_failed") from e
            raster_field_runtime.logger.warning(
                "raster_assets dates rehydrate skipped (%s): %s", field_id, e
            )
    return seen


async def is_absent(field_id, index, window, since, before) -> bool:
    """May a caller withdraw the value it keeps, once no point was found? Only when every day it
    asked about was looked at, and no image of theirs is on its way back or failed on it."""
    import db_persist

    if window is None or window["truncated"]:
        return False
    tenant = raster_security_context.REQ_TENANT.get()
    try:
        return not await db_persist.has_unpublished_asset(
            field_id, index, tenant_id=tenant, since=since, before=before
        )
    except ConnectionError as e:
        raise HTTPException(503, "raster_lookup_failed") from e


async def read_points(field_id, index, days, grid, latest, read, validated, before=None):
    """The points of ``days``, how many days were read and refused as a current NDVI, and which
    images could not be read.

    An unreadable image refuses the answer only while no newer point stands: the days are read
    newest first. Behind a newer point it is a gap in the past, and named as one. So it is in an
    answer about the time ``before`` a day gone by, which does not stand for the present.
    ``before`` is the discovery's own bound: None when the caller named the days.
    """
    rejected, newest, unreadable = 0, "", []
    past = bool(before) and before <= datetime.now(UTC).date().isoformat()

    async def point_of(day: str):  # S4-a asset identity + RS-4 quality
        nonlocal rejected, newest
        if not validated:
            real = await read(field_id, index, day, grid, confirmed=True)
            if real is not None:
                return raster_field_runtime._timeseries_point(real, day)
            if raster_field_runtime.image_unreadable(field_id, index, day):
                unreadable.append(day)
            return None
        try:
            real = await read(field_id, index, day, grid, required=True)
        except ConnectionError as e:
            raise HTTPException(503, "raster_lookup_failed") from e
        except layer_lookup.CogReadFailure as e:
            return refuse(day, e)
        if real is None:
            # The archive holds a discovered day; its image holds no measurement.
            rejected += before is not None
            return None
        point = validated_ndvi_point(real, field_id, day)
        if point is None and real.get("successor_unreadable"):
            return refuse(day, None)
        rejected += point is None
        newest = max(newest, day) if point else newest
        return point

    def refuse(day, cause):
        if day > newest and not past:
            # Skipping this day would present an older one as the current observation.
            raise HTTPException(503, UNREADABLE) from cause
        raster_field_runtime.logger.warning("image of %s on %s cannot be read", field_id, day)
        unreadable.append(day)

    if validated:
        days, latest = sorted(days), latest or len(days)
    points = await rhp.latest_points(days, point_of, latest)
    if validated and unreadable and not points:
        raise HTTPException(503, UNREADABLE)
    return points, rejected, {"unreadable_dates": unreadable[::-1]} if unreadable else {}


def approved(points: list[dict]) -> list[dict]:
    """What a trend or an anomaly may be drawn from; the others are only shown."""
    return [p for p in points if p.get("quality_gate_passed") is not False]


def why_unavailable(real: dict | None, layer: dict) -> str:
    unread = layer.get("image_unreadable") if real is None else real.get("successor_unreadable")
    return UNREADABLE if unread else "product_quality_unavailable"


def no_grid(layer: dict | None) -> dict:
    """What a refused grid says: there is no image, or there is one that cannot be read."""
    if layer and layer.get("image_unreadable"):
        return {"code": "RASTER_GRID_READ_FAILED", "message": "تعذرت قراءة شبكة المؤشر الحقيقية"}
    return {
        "code": "RASTER_INDICATOR_PRODUCT_UNAVAILABLE",
        "message": "لا توجد شبكة مؤشر حقيقية موثقة لهذا الحقل/التاريخ",
    }


def tile_state(layer: dict, day: str) -> dict:
    """The headers of a tile that say which image it shows. A map draws a tile without reading them:
    the TileJSON (``shown_state``) and the grid say the same in their answers."""
    unconfirmed = {"X-Sahool-Tile-Unconfirmed": "1"} if layer.get("image_unconfirmed") else {}
    return {"X-Sahool-Tile-Date": day, **unconfirmed}


def shown_state(available: bool, layer: dict | None) -> dict:
    unconfirmed = layer and layer.get("image_unconfirmed")
    return {"available": available, **({"image_unconfirmed": True} if unconfirmed else {})}


def unread_dates(field_id: str, index: str, missing: list[str]) -> dict:
    days = [d for d in missing if raster_field_runtime.image_unreadable(field_id, index, d)]
    return {"unreadable_dates": days} if days else {}


def validated_ndvi_point(real: dict, field_id: str, day: str) -> dict | None:
    """Reject before selecting the newest N points or aggregating a trend."""
    product = eligible_observation_product(real)
    if (
        not product
        or product.get("source") != "raster-service"
        or product.get("estimated") is not False
        or real.get("synthetic", False) is not False
        or real.get("degraded", False) is not False
        or real.get("quality_gate_passed", True) is not True
        or not isinstance(product.get("provenance"), dict)
        or day > datetime.now(UTC).date().isoformat()
    ):
        return None
    for row in (real, product):
        if row.get("field_id") != field_id or row.get("index") != "ndvi":
            return None
        try:
            if utc_day(row.get("date")) != day:
                return None
        except (OverflowError, ValueError):
            return None
    scene = product["provenance"].get("scene_id")
    if not isinstance(scene, str) or not scene.strip():
        return None
    stats = real.get("stats")
    mean = stats.get("mean") if isinstance(stats, dict) else None
    if type(mean) not in (int, float) or not -1 <= mean <= 1:
        return None
    ratio = real.get("valid_pixel_ratio")
    if type(ratio) not in (int, float) or not 0 < ratio <= 1:
        return None
    if product.get("valid_pixel_ratio") != ratio:
        return None
    coverage, clouds = real.get("coverage_ratio"), real.get("cloud_pct")
    if coverage is not None and (type(coverage) not in (int, float) or not 0 < coverage <= 1):
        return None
    if clouds is not None and (type(clouds) not in (int, float) or not 0 <= clouds <= 100):
        return None
    return {
        **raster_field_runtime._timeseries_point(real, day),
        "datetime": day,
        "quality_gate_passed": True,
    }
