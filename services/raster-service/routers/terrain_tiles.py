"""
routers/terrain_tiles.py — طبقات التضاريس الثلاث كنقاط خريطة مستقلّة.

توصية التصميم (لكلّ طبقة استعمالها):
  • Hillshade — بلاطة Raster رماديّة: GET /v1/elevation/hillshade/{z}/{x}/{y}.png
  • Slope     — بلاطة Raster مُصنّفة: GET /v1/slope/{z}/{x}/{y}.png
  • Contours  — خطوط Vector (GeoJSON): GET /v1/fields/{field_id}/contours.geojson
  • TileJSON موحّد للطبقتين النقطيّتين: GET /v1/terrain/tilejson?layer=hillshade|slope

صدق صارم: بلا مصدر ارتفاع قابل للفتح (السجلّ أو ``FIELD_DEM_PATH``) ⇒ بلاطة شفّافة / ``features: []`` +
``available:false``/``computed:false`` — لا تلفيق تضاريس. auth كبلاطات CDSE: ``tid``
في الرابط (``<img>`` بلا ترويسات) ⇒ سياق مستأجِر؛ بلا سياق ⇒ شفّاف (لا وصول مجهول).
"""

from __future__ import annotations

import logging
import os
from typing import Annotated

import terrain_render as _tr
import terrain_source_registry as _tsr
from fastapi import APIRouter, Query, Response
from raster_clip_query import parse_mask_parts as _parse_poly_points
from raster_runtime_state import FIELD_LAYERS, LAYERS
from raster_security_context import REQ_TENANT, require_field_tenant
from raster_settings import TRANSPARENT_PNG

logger = logging.getLogger("raster-service")

router = APIRouter()

_PUBLIC_PREFIX = os.getenv("RASTER_PUBLIC_PREFIX", "/api/raster").rstrip("/")


def _dem_for(bbox: list[float] | None) -> str | None:
    """The elevation file to read for this area: the preferred one that covers all of it."""
    return _tsr.resolve_terrain_source(_tsr.servable_sources(), field_bbox=bbox)["dem_path"]


def _tile_cache(png: bytes | None) -> dict[str, str]:
    """An empty tile is not kept: a source supplied later must show, not a week-old blank. A drawn
    one is the browser's alone, its address carries the tenant."""
    return {"Cache-Control": "private, max-age=3600" if png else "no-store"}


def _tile_dem(z: int, x: int, y: int) -> str | None:
    """As ``_dem_for``; where no source holds the whole tile, one that holds a part of it (the
    rest of the tile stays transparent)."""
    west, south, east, north = box = _tr.tile_lonlat_bounds(z, x, y)
    sources = _tsr.servable_sources()  # asked once: a file that appears meanwhile changes nothing
    whole = _tsr.resolve_terrain_source(sources, field_bbox=box)["dem_path"]
    if whole:
        return whole
    for source in _tsr.by_preference(sources):
        # A global one would have held the whole tile.
        w, s, e, n = map(float, source["coverage_bbox"])
        if w < east and west < e and s < north and south < n:
            return source["uri"]
    return None


def _tenant_ctx_ok() -> bool:
    # نفس عقد بلاطات CDSE: tid في الرابط ⇒ _REQ_TENANT مضبوط عبر الوسيط. بلا سياق ⇒ رفض.
    return REQ_TENANT.get() is not None


@router.get("/v1/terrain/status")
async def terrain_status():
    """حالة تفعيل طبقات التضاريس + سياسة الدقّة متعدّدة المصادر — شارة صادقة للواجهة.

    صدق: يعرض سجلّ المصادر (GLO-30 أساس + 10م/5م اختياريّ) وحالة تزويد كلٍّ منها. لا مصدر
    مُزوَّد ⇒ ``dem_configured:false`` + سبب (OPERATOR_BLOCKED) — لا تلفيق تفعيل. يبقى الحقل
    القديم ``dem_configured`` للتوافق، لكنّه الآن مشتقّ من وجود أيّ مصدر مُزوَّد لا من env وحده.
    """
    tsr = _tsr
    sources = tsr.load_terrain_sources()
    provisioned = [s for s in sources if s.get("provisioned")]
    configured = bool(tsr.servable_sources(sources))
    registry_ok = tsr.registry_readable()
    if configured:
        reason = None
    else:
        # I2: سجلٌّ غائب عيبُ بناء لا «لم يُزوِّد المشغّل» — سببان مختلفان لا يُدمجان.
        reason = (
            "terrain_source_registry_missing"
            if not registry_ok
            # Switched on, but its file cannot be opened here or its status is not a usable one.
            else "terrain_source_not_servable"
            if provisioned
            else "no_provisioned_terrain_source"
        )
    return {
        "dem_configured": configured,
        "layers": ["hillshade", "slope", "contours"],
        "resolution_policy": tsr.resolution_policy(sources),
        "provisioned_source_count": len(provisioned),
        "source_registry_readable": registry_ok,
        "reason": reason,
        "user_message": None
        if configured
        else tsr.refusal(sources).get("user_message")
        or (
            "طبقات التضاريس غير مفعّلة: لا مصدر DEM مُزوَّد. الأساس المعتمد Copernicus GLO-30 (30م) "
            "يُفعَّل بتزويد بياناته؛ ويُدعَم 10م/5م موثّق عند التزويد."
        ),
    }


@router.get("/v1/elevation/hillshade/{z}/{x}/{y}.png")
async def hillshade_tile(z: int, x: int, y: int, tid: Annotated[str | None, Query()] = None):
    """بلاطة Hillshade (شكل الأرض). شفّافة عند غياب DEM/السياق (fail-closed صادق)."""
    if not _tenant_ctx_ok():
        return Response(content=TRANSPARENT_PNG, media_type="image/png", headers=_tile_cache(None))
    dem = _tile_dem(z, x, y)
    png = _tr.render_hillshade_tile(dem, z, x, y) if dem else None
    return Response(
        content=png or TRANSPARENT_PNG,
        media_type="image/png",
        headers=_tile_cache(png),
    )


@router.get("/v1/slope/{z}/{x}/{y}.png")
async def slope_tile(z: int, x: int, y: int, tid: Annotated[str | None, Query()] = None):
    """بلاطة Slope مُصنّفة بالألوان (الأهمّ زراعيّاً). شفّافة عند غياب DEM/السياق."""
    if not _tenant_ctx_ok():
        return Response(content=TRANSPARENT_PNG, media_type="image/png", headers=_tile_cache(None))
    dem = _tile_dem(z, x, y)
    png = _tr.render_slope_tile(dem, z, x, y) if dem else None
    return Response(
        content=png or TRANSPARENT_PNG,
        media_type="image/png",
        headers=_tile_cache(png),
    )


@router.get("/v1/terrain/tilejson")
async def terrain_tilejson(layer: Annotated[str, Query()] = "hillshade"):
    """TileJSON للطبقة النقطيّة (hillshade|slope) — يستهلكه Leaflet/MapLibre.

    صدق: ``available`` يعكس تهيئة DEM فعليّاً؛ بلا DEM ⇒ ``available:false`` + سبب
    كي تُظهر الواجهة حالة «التضاريس غير مُهيّأة» بدل طبقة فارغة صامتة.

    ملاحظة مصادقة (v31.9): روابط ``tiles`` هنا **بيانات وصفيّة** (tid فقط)؛ خلف بوّابة
    ``/api/raster/`` تحتاج بلاطة ``<img>`` توكناً — تبنيه الواجهة عبر ``hillshadeTileUrl``/
    ``slopeTileUrl`` (تُضيف access_token). لا تُستهلَك ``tiles`` مباشرةً بلا حقن توكن.
    """
    layer = "slope" if layer == "slope" else "hillshade"
    bounds = _tsr.coverage_bounds(_tsr.servable_sources())
    dem_configured = bounds is not None
    tenant = REQ_TENANT.get()
    path = "slope" if layer == "slope" else "elevation/hillshade"
    tid_q = f"?tid={tenant}" if tenant else ""
    out: dict = {
        "tilejson": "2.2.0",
        "name": f"terrain-{layer}",
        "scheme": "xyz",
        "tiles": [f"{_PUBLIC_PREFIX}/v1/{path}/{{z}}/{{x}}/{{y}}.png{tid_q}"],
        "minzoom": 8,
        "maxzoom": 17,
        "bounds": bounds or [-180.0, -85.0, 180.0, 85.0],
        "available": dem_configured,
        "layer": layer,
    }
    if not dem_configured:
        out["reason"] = "dem-not-configured"
        out["user_message"] = _tsr.refusal(_tsr.load_terrain_sources()).get("user_message") or (
            "نموذج الارتفاع (DEM) غير مُهيّأ: اضبط FIELD_DEM_PATH إلى ملفّ DEM "
            "(مثل Copernicus GLO‑30) أو زوِّد مصدراً في config/terrain_sources.yml، ثمّ أعِد التشغيل."
        )
    if layer == "slope":
        out["legend"] = _tr.slope_legend()
    return out


@router.get("/v1/fields/{field_id}/contours.geojson")
async def field_contours(
    field_id: str,
    bbox: Annotated[
        str | None, Query(description="minLon,minLat,maxLon,maxLat (EPSG:4326)")
    ] = None,
    interval_m: Annotated[float, Query(ge=1.0, le=500.0)] = 10.0,
    poly: Annotated[str | None, Query(description="lng,lat;... قصّ على حدّ الحقل")] = None,
):
    """خطوط كنتور الحقل (GeoJSON) من DEM مقصوصٍ على **مضلّع الحقل** (poly) وإلّا bbox — لتخطيط
    المدرّجات/الريّ.

    tenant-scoped كبقيّة نقاط الحقل. صدق: بلا DEM/bbox ⇒ ``features: []`` +
    ``computed:false`` بمصدره — لا كنتور مُلفَّق.
    """
    await require_field_tenant(
        field_id, hide_existence=True, layers=LAYERS, field_layers=FIELD_LAYERS, logger=logger
    )
    parsed_bbox: list[float] | None = None
    if isinstance(bbox, str) and bbox:
        try:
            parts = [float(v) for v in bbox.split(",")]
            if len(parts) == 4:
                parsed_bbox = parts
        except (TypeError, ValueError):
            parsed_bbox = None
    dem = _dem_for(parsed_bbox)
    result = _tr.compute_field_contours(dem, parsed_bbox, interval_m, _parse_poly_points(poly))
    if dem is None:
        result.update(_tsr.outside_coverage(parsed_bbox, _tsr.load_terrain_sources()))
    result["field_id"] = field_id
    return result
