"""Field clip binding on the stored, revisioned field geometry (T10).

Shared by the field routes (process-date, backfill, process-from-stac) through
``raster_field_runtime`` and by ``/v1/process`` (+ batch) through
``raster_processing_runtime``. Kept free of both so neither import forms a cycle.
"""

from __future__ import annotations

import raster_date_geo
import raster_security_context
from fastapi import HTTPException

_REQ_TENANT = raster_security_context.REQ_TENANT
_bbox_from_geojson = raster_date_geo.bbox_from_geojson


def _reject_stale_revision(requested: int | None, current: int | None) -> None:
    """مراجعةٌ في الجسم تخالف المراجعة المخزّنة ⇒ 409 ``stale_geometry_revision`` (عقد T10 واحد)."""
    if requested is not None and requested != current:
        raise HTTPException(
            409,
            {
                "code": "stale_geometry_revision",
                "requested_revision": requested,
                "current_revision": current,
                "message_ar": "مراجعة هندسة الحقل في الطلب ليست المراجعة المخزّنة الحاليّة.",
            },
        )


async def _clip_on_stored_field(field_id: str, req) -> tuple[dict | None, int | None]:
    """مضلّع القصّ **ومراجعته** لـprocess-date/backfill/process-from-stac من ``fields`` (قاعدة T10).

    ``req`` أيّ طلب يحمل ``clip_polygon_geojson`` و``geometry_revision`` (الثلاثة تحملهما).

    مع قاعدة: غياب مضلّع الجسم ⇒ الهندسة المخزّنة؛ مضلّع جسمٍ يُقبَل فقط إن احتوته الهندسة
    المخزّنة (وإلّا 400) — فلا يُقصّ ويُحفَظ باسم الحقل مضلّعٌ يختاره المُنادي؛ غياب المخزّنة ⇒ 400.
    والمراجعة تُقرأ مع الهندسة في جملة واحدة وتُرجَع معها: كانت المراجعة N من الجسم تُجدوَل
    مع هندسة N+1 المخزّنة فيُختَم أصلٌ بنَسَبٍ خاطئ ويُعاد استعمال أصلٍ بمفتاح مراجعةٍ خاطئ
    (مراجعة PR #1330). مراجعة جسمٍ تخالف المخزّنة ⇒ 409 كـprocess-cdse.
    بلا قاعدة (وضع مقصود) لا سجلّ نقارن به فيبقى مضلّع الجسم ومراجعته كما كانا (قد يكونان None).
    """
    import db_persist as _dbp

    body_clip, requested_revision = req.clip_polygon_geojson, req.geometry_revision
    if not _dbp.DATABASE_URL:
        return body_clip, requested_revision
    try:
        stored = await _dbp.fetch_field_geometry_with_revision(field_id, _REQ_TENANT.get())
    except Exception as e:  # noqa: BLE001 — تعذّر جلب الهندسة ⇒ 503 صادق
        raise HTTPException(503, "تعذّر جلب هندسة الحقل المخزّنة") from e
    geometry = (stored or {}).get("geometry")
    if geometry is None or _bbox_from_geojson(geometry) is None:
        raise HTTPException(400, "هندسة الحقل المخزّنة غير متاحة لاشتقاق bbox وقصّ الصور")
    revision = stored.get("revision")
    _reject_stale_revision(requested_revision, revision)
    if not body_clip:
        return geometry, revision
    if not raster_date_geo.clip_within_field(body_clip, geometry):
        raise HTTPException(400, "clip_polygon_geojson يقع خارج هندسة الحقل المخزّنة")
    return body_clip, revision


async def bind_clip_to_stored_field(req):
    """``/v1/process`` (+ batch) with ``field_id``: clip as the field routes do (T10).

    A request naming a field but carrying no clip polygon processed the whole raster and
    persisted it under that field id. With a database the stored field geometry (and its
    revision) is the clip, and a body clip must lie inside it (400 otherwise), exactly as
    in process-date/backfill/process-from-stac. Without a field id, or without a database
    (intended in-memory mode), the request is returned unchanged.
    """
    import db_persist as _dbp

    if not getattr(req, "field_id", None) or not _dbp.DATABASE_URL:
        return req
    clip, revision = await _clip_on_stored_field(req.field_id, req)
    if clip is req.clip_polygon_geojson and revision == req.geometry_revision:
        return req
    return req.model_copy(update={"clip_polygon_geojson": clip, "geometry_revision": revision})
