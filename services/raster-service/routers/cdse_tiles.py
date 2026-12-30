"""routers/cdse_tiles.py — بلاطات CDSE الحيّة ومعالجة CDSE (CDSE Live Tiles)."""

from __future__ import annotations

import logging
import os
from typing import Annotated
from urllib.parse import urlencode

import cdse_client as _cdse
import db_persist as _db
import layer_lookup
import raster_cdse_tile_runtime as _cdse_rt
import raster_date_geo
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from raster_available_dates import utc_day
from raster_field_runtime import run_raster_io
from raster_http_policy import TENANT_PRIVATE_IMAGE_HEADERS, validate_xyz
from raster_runtime_state import FIELD_LAYERS, LAYERS
from raster_security_context import REQ_TENANT, require_field_tenant
from raster_settings import TRANSPARENT_PNG

router = APIRouter()
logger = logging.getLogger("raster-service")

# بادئة البوّابة العامّة في روابط TileJSON: الواجهة تصل عبر nginx ``/api/raster/`` لا
# ``/v1/`` المباشر، فمصفوفة ``tiles`` يجب أن تحمل البادئة لتُحلّ من أصل الصفحة.
_PUBLIC_PREFIX = os.getenv("RASTER_PUBLIC_PREFIX", "/api/raster").rstrip("/")


async def _require_field(field_id: str) -> None:
    await require_field_tenant(field_id, layers=LAYERS, field_layers=FIELD_LAYERS, logger=logger)


def _state_response(state: str, *, body: bytes = TRANSPARENT_PNG, **headers: str) -> Response:
    """استجابة مصغّرة تحمل حالتها صراحةً في ``X-Imagery-State``.

    ``unavailable`` يعود بـ**404** لا 200: عنصر ``<img>`` **لا يقرأ ترويسات الاستجابة**،
    فترويسة وحدها فوق 200 + PNG شفّاف تُنتج بالضبط ما جئنا نُنهيه — مربّعاً فارغاً بلا
    تفسير. رمز 404 هو الإشارة الوحيدة التي تصل الواجهة عبر ``onError``، وهو صادق: المورد
    المُعلَن غير قابل للتقديم. الترويسة تبقى للفاحص البرمجيّ (curl/اختبار).

    ``outage`` هو 503: لم تُجب القاعدة أو المخزن، فلا يُقال إنّ الصورة غائبة.

    ``ready`` يبقى 200 مع تاريخ الالتقاط الفعليّ. المسار الحيّ (``auto``) لا يمرّ من هنا
    ولم يتغيّر عقده.
    """
    status = {"unavailable": 404, "outage": 503}.get(state, 200)
    if state == "outage":
        headers["Cache-Control"] = "private, no-store"
    return Response(
        content=body,
        status_code=status,
        media_type="image/png",
        headers={"X-Imagery-State": state, **headers},
    )


async def _persisted_thumbnail(
    field_id: str, index: str, date: str, size: int, asset_id: int | None = None
) -> Response:
    """يصيّر المصغّرة من **الأصل المُدَام حصراً** — صفر نداء CDSE في كلّ الفروع.

    عقد صريح: يُحلّ ``raster_assets`` (``asset_status='ready'`` ومقيَّد بالمستأجِر عبر
    ``fetch_latest_asset``) للتاريخ المطلوب **بالضبط**. غياب الأصل، أو غيابه عن القرص،
    أو فشل التصيير — كلّها ``unavailable``؛ **لا** يُستبدَل بمشهد قريب ولا يُشتَقّ حيّاً.
    فالبطاقة إمّا تعرض أصلها المُعلَن أو تُعلن أنّها لا تملكه. وقاعدةٌ أو مخزنٌ لا يجيب
    (ومنه قاعدةٌ غيرُ مضبوطة) ``outage`` بـ503: لا يُعرَف أيوجد الأصلُ أم لا.
    """
    internal = layer_lookup.GRID_INDEX_ALIASES.get(index, index)
    requested = None
    if date not in (None, "", "latest", "today"):
        # T3/T4 (acq-provenance): تاريخ صريح غير صالح كان يصير NULL في فلتر SQL ⇒ «الأحدث»
        # تحت تاريخ مطلوب. نرفضه 422، ونطبّع الطابع الزمنيّ إلى يوم UTC (لا أوّل 10 محارف).
        requested = utc_day(date)
        if requested is None:
            raise HTTPException(422, "date يجب أن يكون YYYY-MM-DD أو طابعاً ISO8601 صالحاً")
    tenant_id = REQ_TENANT.get()
    try:
        if asset_id is None:
            asset = await _db.fetch_latest_asset(
                field_id, internal, requested, tenant_id=tenant_id, required=True
            )
        else:
            asset = await _db.fetch_latest_asset(
                field_id,
                index,
                requested,
                tenant_id=tenant_id,
                asset_id=asset_id,
                required=True,
            )
    except ConnectionError:
        return _state_response("outage")
    except Exception as e:  # noqa: BLE001 — تعذّر القراءة ⇒ حالة مُعلَنة لا احتياطيّ حيّ
        logger.warning(
            "persisted thumbnail lookup failed (%s/%s): %s", field_id, internal, type(e).__name__
        )
        return _state_response("unavailable")

    cog_url = (asset or {}).get("cog_url")
    if not cog_url:
        return _state_response("unavailable")

    import object_store

    if not object_store.exists_locally(cog_url):
        # القاعدة تقول ready والملفّ غائب ⇒ ادّعاء لا يقابله أصل. يُعلَن ولا يُخفى.
        logger.warning("persisted asset missing on host (%s/%s)", field_id, internal)
        return _state_response("unavailable")

    acquired = str((asset or {}).get("acquisition_date") or "")
    # النَّسَب: التاريخ المُعاد هو تاريخ الالتقاط الفعليّ. تساويه مع المطلوب مضمون هنا
    # (الاستعلام يطابق التاريخ بالضبط)، والترويسة تُبقيه قابلاً للفحص من العميل.
    try:
        import tile_render

        style = tile_render.task_preview_style(internal.lower())
        if asset_id is not None and style == "inputs":
            return _state_response("unavailable")
        if asset_id is not None and style == "relative":
            png = await run_raster_io(
                tile_render.render_cog_thumbnail_png, cog_url, internal, size, relative=True
            )
        else:
            png = await run_raster_io(
                tile_render.render_cog_thumbnail_png, cog_url, internal.lower(), size
            )
    except object_store.StoreUnavailable:
        return _state_response("outage")
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "persisted thumbnail render failed (%s/%s): %s", field_id, internal, type(e).__name__
        )
        return _state_response(
            "unavailable", **({"X-Acquisition-Date": acquired} if acquired else {})
        )

    if not png:
        # أصل مُدَام لكنّه غير قابل للعرض (تالف/فارغ) — هذا هو BUG-1A مرئيّاً بدل صمت.
        return _state_response(
            "unavailable", **({"X-Acquisition-Date": acquired} if acquired else {})
        )

    headers = dict(TENANT_PRIVATE_IMAGE_HEADERS)
    if asset_id is not None:
        headers["X-Preview-Style"] = style
        headers["X-Raster-Asset-Id"] = str(asset_id)
    if acquired:
        headers["X-Acquisition-Date"] = acquired
    return _state_response("ready", body=png, **headers)


# Backwards-compatible helper names retained for tests/imports while implementation lives outside router.
_parse_poly = _cdse_rt.parse_poly
_normalize_cdse_request = _cdse_rt.normalize_cdse_request
_tilejson_availability = _cdse_rt.tilejson_availability


async def _ensure_field_cog(*args, **kwargs):
    return await _cdse_rt.ensure_field_cog(*args, logger=logger, **kwargs)


@router.get("/v1/fields/{field_id}/cdse-tiles/{z}/{x}/{y}.png")
async def field_cdse_tile(
    field_id: str,
    z: int,
    x: int,
    y: int,
    index: str = Query("ndvi"),
    date: str = Query("latest"),
    bbox_w: float | None = Query(None),
    bbox_s: float | None = Query(None),
    bbox_e: float | None = Query(None),
    bbox_n: float | None = Query(None),
    poly: str | None = Query(None),
):
    """بلاطة Sentinel Hub حيّة: تجلب COG مقصوص للحقل وتصيّر بلاطة XYZ."""
    validate_xyz(z, x, y)  # 422 قبل التفويض وأيّ اكتشاف/جلب CDSE
    await _require_field(field_id)

    params = await _normalize_cdse_request(
        field_id, index, date, (bbox_w, bbox_s, bbox_e, bbox_n), poly
    )
    if params is None:
        return Response(content=TRANSPARENT_PNG, media_type="image/png")
    internal = params["internal"]
    field_bbox = params["field_bbox"]

    if field_bbox:
        try:
            from rasterio.warp import transform_bounds as _tb
            from tile_render import tile_bounds_3857

            b3857 = tile_bounds_3857(z, x, y)
            tw, ts, te, tn = _tb("EPSG:3857", "EPSG:4326", *b3857)
            fw, fs, fe, fn = field_bbox
            if te < fw or tw > fe or tn < fs or ts > fn:
                return Response(content=TRANSPARENT_PNG, media_type="image/png")
        except Exception:  # noqa: BLE001
            pass

    cog_path = await _ensure_field_cog(
        field_id,
        internal,
        params["today"],
        params["date_from"],
        params["date_to"],
        field_bbox,
        params["field_geom"],
        params["has_poly"],
    )
    if cog_path is None:
        return Response(content=TRANSPARENT_PNG, media_type="image/png")

    try:
        import tile_render

        # R9: تصيير GDAL خارج حلقة الأحداث بحدّ تزامن — COG بطيء لا يُجمّد الخدمة.
        png = await run_raster_io(tile_render.render_tile_png, cog_path, z, x, y, internal)
        if png:
            return Response(
                content=png,
                media_type="image/png",
                headers=TENANT_PRIVATE_IMAGE_HEADERS,
            )
        logger.info(
            "cdse-tile شفّاف: لا بيانات صالحة في البلاطة (%s/%s z%s/%s/%s)",
            field_id,
            internal,
            z,
            x,
            y,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("CDSE tile render failed (%s): %s", field_id, type(e).__name__)

    return Response(content=TRANSPARENT_PNG, media_type="image/png")


@router.get("/v1/fields/{field_id}/cdse-thumbnail.png")
async def field_cdse_thumbnail(
    field_id: str,
    index: str = Query("ndvi"),
    date: str = Query("latest"),
    bbox_w: float | None = Query(None),
    bbox_s: float | None = Query(None),
    bbox_e: float | None = Query(None),
    bbox_n: float | None = Query(None),
    poly: str | None = Query(None),
    asset_id: Annotated[int | None, Query(gt=0, le=9223372036854775807)] = None,
    size: int = Query(160, ge=48, le=512),
    source: str = Query(
        "auto",
        description=(
            "persisted = الأصل المحفوظ حصراً بلا أيّ نداء CDSE (مسار بطاقات السجلّ "
            "الزمنيّ). auto = السلوك القديم (اكتشاف حيّ عند الحاجة)."
        ),
    ),
):
    """مُصغَّرة كاملة لصورة الحقل (مؤشّر) لتاريخ مُعطى."""
    await _require_field(field_id)

    # IMAGERY-BLANK-THUMBNAIL-01: بطاقة أعلنت has_cog=true تعني أنّ أصلاً مُدَاماً
    # موجود — فيجب أن تُقرأ من ذلك الأصل لا أن تُعيد تنفيذ اكتشاف حيّ. الاكتشاف الحيّ
    # هنا كان يفتح باب استبدال صامت: مشهد من تاريخ آخر يُعرَض تحت التاريخ المطلوب.
    # المسار المُدام fail-closed: لا أصل جاهز ⇒ حالة مُعلَنة، لا احتياطيّ CDSE.
    if asset_id is not None:
        return await _persisted_thumbnail(field_id, index, date, size, asset_id)
    if source == "persisted":
        return await _persisted_thumbnail(field_id, index, date, size)

    params = await _normalize_cdse_request(
        field_id, index, date, (bbox_w, bbox_s, bbox_e, bbox_n), poly
    )
    if params is None:
        return Response(content=TRANSPARENT_PNG, media_type="image/png")

    cog_path = await _ensure_field_cog(
        field_id,
        params["internal"],
        params["today"],
        params["date_from"],
        params["date_to"],
        params["field_bbox"],
        params["field_geom"],
        params["has_poly"],
    )
    if cog_path is None:
        return Response(content=TRANSPARENT_PNG, media_type="image/png")

    try:
        import tile_render

        render = tile_render.render_cog_thumbnail_png
        png = await run_raster_io(render, cog_path, params["internal"], size)
        if png:
            return Response(
                content=png,
                media_type="image/png",
                headers=TENANT_PRIVATE_IMAGE_HEADERS,
            )
    except Exception as e:  # noqa: BLE001
        logger.warning("CDSE thumbnail render failed (%s): %s", field_id, type(e).__name__)

    return Response(content=TRANSPARENT_PNG, media_type="image/png")


@router.get("/v1/fields/{field_id}/cdse-tilejson")
async def field_cdse_tilejson(
    field_id: str,
    index: str = Query("ndvi"),
    date: str = Query("latest"),
    bbox_w: float | None = Query(None),
    bbox_s: float | None = Query(None),
    bbox_e: float | None = Query(None),
    bbox_n: float | None = Query(None),
    poly: str | None = Query(None),
):
    """TileJSON 2.2.0 لبلاطات CDSE الحيّة."""
    await _require_field(field_id)

    _GLOBAL_BOUNDS = [-180.0, -85.0, 180.0, 85.0]
    geom_resolved = True
    poly_geom = _parse_poly(poly) if isinstance(poly, str) and poly else None
    if poly_geom is not None:
        bounds = raster_date_geo.bbox_from_geom(poly_geom) or _GLOBAL_BOUNDS
        geom_resolved = bounds is not _GLOBAL_BOUNDS
    elif all(isinstance(v, (int, float)) for v in (bbox_w, bbox_s, bbox_e, bbox_n)):
        bounds = [float(bbox_w), float(bbox_s), float(bbox_e), float(bbox_n)]
    else:
        field_geom = await _db.fetch_field_geometry(field_id)
        bounds = raster_date_geo.bbox_from_geom(field_geom) or _GLOBAL_BOUNDS
        geom_resolved = bounds is not _GLOBAL_BOUNDS

    specific_date = date if (date and date not in ("latest", "today")) else None
    tile_params: dict[str, str] = {"index": index}
    if specific_date:
        tile_params["date"] = specific_date
    req_tenant = REQ_TENANT.get()
    if req_tenant:
        tile_params["tid"] = req_tenant
    if poly:
        tile_params["poly"] = poly
    elif bbox_w is not None and bbox_s is not None and bbox_e is not None and bbox_n is not None:
        tile_params["bbox_w"] = str(bbox_w)
        tile_params["bbox_s"] = str(bbox_s)
        tile_params["bbox_e"] = str(bbox_e)
        tile_params["bbox_n"] = str(bbox_n)
    qs = urlencode(tile_params)

    configured = _cdse.is_configured()
    available, reason, user_message = _tilejson_availability(configured, index)
    # satellite_cdse activation gate: when enforced and not enabled, report CDSE tiles unavailable
    # truthfully (so the UI shows the honest reason) rather than advertising a layer that will not
    # render. Default-off preserves legacy behaviour.
    if available:
        import imagery_source_gate

        if imagery_source_gate.enforce_enabled():
            decision = await imagery_source_gate.resolve_active_source()
            if not decision.use_cdse:
                available = False
                reason = "cdse_gate_inactive"
                user_message = (
                    "بوّابة تفعيل satellite_cdse غير مُفعّلة لهذه البيئة — صور CDSE الحيّة غير "
                    "متاحة حاليّاً؛ يُستخدم مصدر element84 الاحتياطيّ."
                )
    if available and not geom_resolved:
        available = False
        reason = reason or "field_geometry_unavailable"
        user_message = user_message or (
            "تعذّر تحديد حدود الحقل (لا poly/bbox ولا هندسة محفوظة) — مرّر هندسة الحقل أو "
            "تحقّق من حفظ الحدود قبل عرض بلاطات CDSE."
        )
    out = {
        "tilejson": "2.2.0",
        "name": f"cdse-{field_id}-{index}",
        "scheme": "xyz",
        "tiles": [f"{_PUBLIC_PREFIX}/v1/fields/{field_id}/cdse-tiles/{{z}}/{{x}}/{{y}}.png?{qs}"],
        "minzoom": 10,
        "maxzoom": 18,
        "bounds": bounds,
        "center": [
            round((bounds[0] + bounds[2]) / 2.0, 6),
            round((bounds[1] + bounds[3]) / 2.0, 6),
            14,
        ],
        "available": available,
    }
    if reason:
        out["reason"] = reason
    if user_message:
        out["user_message"] = user_message
    return out
