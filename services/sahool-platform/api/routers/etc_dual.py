"""api/routers/etc_dual.py — ETc المزدوج (FAO-56) لحقل، مُغذّى بـNDVI الحيّ + طقس weather-service.

يُغلق حلقة «Kc الديناميكيّ من NDVI» (#461): محرّك `compute_etc_dual` كان قادراً على اشتقاق Kcb
**رصداً** من NDVI لكنّه **غير مكشوف**. هذه النقطة field-scoped تجلب **NDVI الحقيقيّ المخزَّن للحقل**
وتمرّره فعليّاً إلى المحرّك — فيرتبط قرار الماء بالقمر.

صدق منهجيّ:
  - **NDVI لا يُختلَق:** سلّم أولويّة صادق — تجاوز الطلب (`req.ndvi`) > **COG طازج** من
    raster-service (`/v1/fields/{id}/indicator-grid?index=ndvi&date=latest` تحت المستأجِر،
    فقط إن `real_data=true` ومنتجٌ مرصود اجتاز بوّابة الجودة وله تاريخ اقتناء)
    > المخزَّن (`imagery_automation_fields.last_ndvi_mean` عبر
    `gather_field_freshness`) إن أكّد raster اليوم أنّ صورته ما زالت معتمَدة > لا شيء.
    غيابه كلّه ⇒ ``ndvi=None`` ⇒ Kcb عمريّ + ملاحظة. وتعذّر قراءة الصور ليس غيابها:
    ⇒ 503 ``raster_lookup_failed`` (قرار المالك 2026-12-29)، لا رقم قديم بلا تأكيد.
  - **الطقس ذاتيّ-الاكتفاء:** يُمرَّر كاملاً، أو يُجلب **حيّاً من weather-service** بإحداثيّات الحقل؛
    تعذّر الجلب ولا طقس مُمرَّر ⇒ 503 صادق (لا اختلاق طقس). مصدر الطقس مُعلَن في الردّ.
  - **المحصول/العمر/الملوحة** تُشتقّ من الحقل (بطاقة المحصول + تاريخ الزراعة + أحدث فحص تربة).
  - **مصدر كلّ قيمة مُعلَن** (`weather_source`, `ndvi.source`, `soil_ece_source`) + افتراضات المحرّك.
  - بطاقة/عمر/إحداثيّات مفقودة ⇒ 422 صادق؛ حقل خارج المستأجِر ⇒ 404؛ القاعدة معطّلة ⇒ 503.

نمط الاستيراد من `api.main` يطابق `routers/water_twin.py`. الفيزياء كلّها في `core/engines/fao56.py`؛
جلب الطقس يتمّ **خارج** اتّصال القاعدة (لا حبس وصلة أثناء HTTP). هذا الموجِّه تنسيق فقط.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import date, timedelta

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from core.engines.fao56 import WeatherDay, compute_etc_dual
from core.season_phenology import crop_kc_profile, resolve_crop_id
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field

from api import platform_runtime
from api.evidence_policy import RequestNdvi, current_ndvi
from api.field_state_projection import gather_field_freshness
from api.irrigation_models import resolve_day_of_year
from api.platform_runtime import (
    _assert_field_in_tenant,
    _db_unavailable,
    require_permission,
    tenant_connection,
)
from api.raster_service_client import (
    approved_field_mean,
    get_indicator_grid,
    newest_approved_ndvi,
)
from api.water_ledger_inputs import et0_weather_inputs
from api.weather_service_client import et0_unavailable_http_exception, get_et0_product

logger = logging.getLogger(__name__)

router = APIRouter()

# مهلة قصيرة: صفحة تنتظر الجواب. تجاوزها تعذّرُ قراءة ⇒ 503، لا رقم مخزَّن بلا تأكيد.
_FRESH_NDVI_TIMEOUT_S = 8.0


class EtcDualRequest(BaseModel):
    """مدخل ETc المزدوج. **الطقس اختياريّ:** مرّره كاملاً، أو اتركه فيُجلب حيّاً من weather-service.

    NDVI/المحصول/العمر/الملوحة/الإحداثيّات تُحقَن من الحقل تلقائيّاً ما لم تُمرَّر صراحةً.
    """

    # الطقس (لـET0 — Penman-Monteith). غياب temp_max_c ⇒ جلب حيّ من weather-service بإحداثيّات الحقل.
    temp_max_c: float | None = None
    temp_min_c: float | None = None
    humidity_pct: float | None = Field(default=None, ge=0, le=100)
    wind_speed_m_s: float | None = Field(default=None, ge=0)
    solar_radiation_mj_m2: float | None = Field(default=None, ge=0)
    latitude_deg: float | None = Field(default=None, ge=-90, le=90)
    elevation_m: float | None = None
    day_of_year: int | None = Field(default=None, ge=1, le=366)
    # تجاوزات اختياريّة (الافتراضات FAO-56 موثّقة في المحرّك)
    de_mm: float = Field(default=0.0, ge=0, description="استنزاف الطبقة السطحيّة (مم)")
    texture: str = "loam"
    crop_height_m: float = Field(default=0.5, gt=0)
    fw: float = Field(default=1.0, ge=0, le=1, description="كسر السطح المبلّل (1=سطحيّ، ~0.3=تنقيط)")
    ndvi_bare: RequestNdvi = 0.15
    ndvi_full: RequestNdvi = 0.85
    # تجاوزات تسبق الحقن من الحقل (None ⇒ يُحقَن من الحقل)
    ndvi: RequestNdvi | None = Field(default=None, description="تجاوز NDVI (وإلّا طازج COG ثمّ مخزَّن)")
    prefer_fresh_ndvi: bool = Field(
        default=True,
        description="حاوِل جلب NDVI طازجاً من COG (raster-service) قبل المخزَّن؛ False ⇒ مخزَّن فقط"
        " (بعد تأكيد أنّ صورته ما زالت معتمَدة).",
    )
    soil_ece: float | None = Field(
        default=None, ge=0, description="تجاوز ملوحة التربة (وإلّا أحدث فحص)"
    )
    days_after_planting: int | None = Field(
        default=None, ge=0, description="تجاوز العمر (وإلّا من تاريخ الزراعة)"
    )


def _pick_ndvi(
    req_ndvi: float | None,
    fresh_ndvi: float | None,
    stored_ndvi: float | None,
) -> tuple[float | None, str]:
    """يختار NDVI ومصدره بسلّم أولويّة صادق (دالّة نقيّة قابلة للاختبار مباشرةً).

    الأولويّة: تجاوز الطلب (``req_ndvi``) > COG طازج (``fresh_ndvi``) > مخزَّن
    (``stored_ndvi``) > لا شيء. كلّ مدخل ``None`` يعني «غير متاح» فيُتدرَّج للتالي.
    يُرجِع ``(ndvi, source)`` حيث source ∈ {"request", "raster_fresh_cog",
    "imagery_automation_fields", "none"}. لا يخترع قيمة: الطازج يُمرَّر هنا فقط حين
    ثبت ``real_data=true`` عند الجلب (انظر ``_fetch_fresh_ndvi``).
    """
    if req_ndvi is not None:
        return req_ndvi, "request"
    if fresh_ndvi is not None:
        return float(fresh_ndvi), "raster_fresh_cog"
    if stored_ndvi is not None:
        return float(stored_ndvi), "imagery_automation_fields"
    return None, "none"


def _images_unread(field_id: str, exc: BaseException) -> HTTPException:
    """An image that could not be read is not an image that is not there. The log takes the kind
    of failure only: the text of a transport error may quote a header."""
    logger.warning(
        "NDVI unread for field %s: %s %s",
        field_id,
        type(exc).__name__,
        getattr(exc, "status_code", ""),
    )
    return HTTPException(
        status_code=503,
        detail="تعذّرت قراءة صور الحقل الآن (raster_lookup_failed) — أعد المحاولة، أو مرّر ndvi صراحةً.",
    )


async def _still_approved(
    field_id: str, tenant_id: str | None, mean: float | None, day: date | None
) -> float | None:
    """The stored ``mean`` as raster approves it today, or ``None`` once it approves no image of
    that day any more (withdrawn, or refused since). An unread image raises."""
    if mean is None or day is None or not tenant_id:
        return None
    try:
        own = await newest_approved_ndvi(
            field_id, tenant_id=str(tenant_id), since=day, before=day + timedelta(days=1)
        )
    except Exception as e:  # noqa: BLE001 — لا جواب عن الصورة ⇒ لا رقم منها
        raise _images_unread(field_id, e) from e
    return own[0] if own else None


async def _fetch_fresh_ndvi(
    field_id: str, tenant_id: str | None
) -> tuple[float | None, date | None]:
    """يجلب NDVI الطازج من COG عبر raster-service ويُرجِع ``(mean, acquisition_date)``.

    يقرأ ``GET /v1/fields/{id}/indicator-grid?index=ndvi&date=latest`` **تحت المستأجِر**
    (``X-Tenant-Id`` — W1-01/remote-5: raster يحلّ طبقات الحقل بالمستأجِر، وبدونه لا طبقة
    فيسقط الجلب دائماً إلى المخزَّن). **صدق:** يُقبَل المتوسّط فقط حين:
      · ``real_data is True``؛
      · و``observed_indicator_product`` (حكم raster نفسه: منتجٌ مرصود اجتاز بوّابة الجودة،
        لهذا الحقل وهذا المؤشّر، غير مُقدَّر)؛
      · ولِلقطة تاريخُ اقتناءٍ معلَن (``acquisition_date`` من نَسَب المنتج) — يُعاد هو
        نفسه كتاريخ NDVI بدل ``date.today()`` (كان التاريخ يُختلَق).
    شرطٌ ناقص، أو لا منتج (424 ``RASTER_INDICATOR_PRODUCT_UNAVAILABLE``)، أو بلا مستأجِر ⇒
    ``(None, None)``. وأيّ تعذّرٍ آخر ⇒ 503: لا يُعرَف أهناك صورة أحدث أم لا.
    """
    if not tenant_id:
        return None, None
    try:
        data = await get_indicator_grid(
            field_id,
            tenant_id=str(tenant_id),
            index="ndvi",
            date="latest",
            timeout_s=_FRESH_NDVI_TIMEOUT_S,
        )
    except Exception as e:  # noqa: BLE001 — لا جواب، إلّا قول raster إنّه لا منتج
        if _says_no_product(e):
            return None, None
        raise _images_unread(field_id, e) from e

    approved = approved_field_mean(data, field_id=field_id, index="ndvi")
    return approved[:2] if approved else (None, None)


def _says_no_product(exc: BaseException) -> bool:
    detail = getattr(exc, "detail", None)
    detail = detail.get("detail", detail) if isinstance(detail, dict) else None
    return (
        getattr(exc, "status_code", None) == 424
        and isinstance(detail, dict)
        and detail.get("code") == "RASTER_INDICATOR_PRODUCT_UNAVAILABLE"
    )


async def _resolve_weather(
    req: EtcDualRequest, field_lat: float | None, field_lon: float | None
) -> tuple[WeatherDay, str]:
    """يبني ``WeatherDay`` من الطلب (إن مُرِّر) أو يجلبه حيّاً من weather-service (إحداثيّات الحقل).

    صدق: طقس ناقص جزئيّاً ⇒ 422 (مرّره كاملاً أو اتركه كلّه)؛ تعذّر weather-service ⇒ 503 (لا اختلاق).
    يُرجِع ``(weather, source)`` حيث source ∈ {"request", "weather-service"}.
    """
    # مسار الطلب: temp_max_c حاضر ⇒ يجب اكتمال المجموعة الأساسيّة.
    if req.temp_max_c is not None:
        required = {
            "temp_min_c": req.temp_min_c,
            "humidity_pct": req.humidity_pct,
            "wind_speed_m_s": req.wind_speed_m_s,
            "solar_radiation_mj_m2": req.solar_radiation_mj_m2,
        }
        missing = [k for k, v in required.items() if v is None]
        if missing:
            raise HTTPException(
                status_code=422,
                detail=f"طقس ناقص ({missing}) — مرّر الطقس كاملاً أو اتركه كلّه للجلب الحيّ.",
            )
        lat = req.latitude_deg if req.latitude_deg is not None else field_lat
        if lat is None:
            raise HTTPException(
                status_code=422, detail="خطّ العرض مفقود (لا في الطلب ولا في الحقل)."
            )
        return (
            WeatherDay(
                temp_max_c=req.temp_max_c,
                temp_min_c=req.temp_min_c,
                humidity_pct=req.humidity_pct,
                wind_speed_m_s=req.wind_speed_m_s,
                solar_radiation_mj_m2=req.solar_radiation_mj_m2,
                latitude_deg=lat,
                elevation_m=(req.elevation_m if req.elevation_m is not None else 0.0),
                day_of_year=resolve_day_of_year(req.day_of_year)[0],
            ),
            "request",
        )

    # مسار الجلب الحيّ: نحتاج إحداثيّات الحقل.
    if field_lat is None or field_lon is None:
        raise HTTPException(
            status_code=422,
            detail="إحداثيّات الحقل مفقودة — تعذّر جلب الطقس؛ مرّر الطقس صراحةً.",
        )
    # W1-22: الطقسُ من weather-service (نظامُ السجلّ ومخبّؤه) لا من موصّل المزوّد. تعذّرُ الخدمة
    # (502/504) أو مشاهدةٌ بلا `days` ⇒ 503 صريح، كما كان تعذّرُ المزوّد.
    from api.weather_service_client import forecast_readings

    try:
        daily = await forecast_readings(field_lat, field_lon, days=1)
    except Exception as e:  # noqa: BLE001 — تعذّر خدمة الطقس ⇒ 503 fail-closed (لا اختلاق)
        raise HTTPException(
            status_code=503,
            detail="تعذّر جلب الطقس من خدمة الطقس — مرّر الطقس صراحةً.",
        ) from e
    if not daily or daily[0].solar_radiation_mj_m2 is None:
        raise HTTPException(
            status_code=503,
            detail="خدمة الطقس لم تُرجِع إشعاعاً شمسيّاً لليوم — مرّر الطقس صراحةً.",
        )
    today = daily[0]
    # AGR-001: نفس اليوم والإحصاء في المدخلات؛ الرطوبة الحاليّة والريح القصوى ليستا
    # متوسّطين يوميّين. المحوّل المشترك يحوّل متوسّط الريح من 10م إلى 2م مرّة واحدة.
    # غياب المتوسّطات/عدم صلاحيّتها ⇒ 503 معلَن، فلا تدخل WeatherDay بقيمة مفترضة.
    et0_inputs = et0_weather_inputs(asdict(today))
    missing = [
        name
        for name, value in (
            ("temp_max_c", today.temp_max_c),
            ("temp_min_c", today.temp_min_c),
            ("rh_mean_pct", et0_inputs["rh_mean_pct"]),
            ("wind_mean_10m_ms", et0_inputs["wind_2m_ms"]),
        )
        if value is None
    ]
    if missing:
        raise HTTPException(
            status_code=503,
            detail=f"خدمة الطقس لم تُرجِع {', '.join(missing)} لليوم — مرّر الطقس صراحةً.",
        )
    return (
        WeatherDay(
            temp_max_c=today.temp_max_c,
            temp_min_c=today.temp_min_c,
            humidity_pct=et0_inputs["rh_mean_pct"],
            wind_speed_m_s=et0_inputs["wind_2m_ms"],
            solar_radiation_mj_m2=et0_inputs["solar_rad_mj_m2"],
            latitude_deg=field_lat,
            elevation_m=(req.elevation_m if req.elevation_m is not None else 0.0),
            day_of_year=resolve_day_of_year(req.day_of_year)[0],
        ),
        "weather-service",
    )


@router.post("/api/v1/fields/{field_id}/etc-dual")
async def field_etc_dual(
    req: EtcDualRequest,
    field_id: str = Path(..., description="معرّف الحقل"),
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """يحسب ETc المزدوج (FAO-56) للحقل: Kcb مرصود من NDVI الحيّ + طقس weather-service (أو مُمرَّر).

    يقرأ الحقل (محصول/تاريخ زراعة/إحداثيّات) + أحدث NDVI/ملوحة (RLS)، يبني الطقس (مُمرَّر أو حيّ)،
    ويستدعي `compute_etc_dual`. صدق: NDVI/طقس مفقودان ⇒ تدرّج/503 معلَن؛ بطاقة/عمر ⇒ 422؛ DB ⇒ 503.
    """
    if platform_runtime._DB_POOL is None:
        raise HTTPException(status_code=503, detail="القاعدة غير مفعّلة (DATABASE_URL)")
    try:
        async with tenant_connection(user) as conn:
            await _assert_field_in_tenant(conn, field_id)
            field_row = await conn.fetchrow(
                "SELECT crop, planting_date, lat, lon FROM fields WHERE field_id = $1", field_id
            )
            freshness = await gather_field_freshness(conn, field_id)
    except HTTPException:
        raise  # 404 (حقل خارج المستأجِر) يصعد كما هو
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("قراءة الحقل لحساب ETc المزدوج", e) from e

    # 1. المحصول → بطاقة → CropKcProfile (إعادة استخدام مصدر الحقيقة)
    crop_name = field_row["crop"] if field_row else None
    crop_id = resolve_crop_id(crop_name)
    profile = crop_kc_profile(crop_id)
    if profile is None:
        raise HTTPException(
            status_code=422,
            detail=f"بطاقة محصول غير متوفّرة للحقل (المحصول: {crop_name or '—'}) — تعذّر حساب Kc.",
        )

    # 2. العمر (تجاوز الطلب يسبق تاريخ الزراعة)
    das = req.days_after_planting
    if das is None:
        planting = field_row["planting_date"] if field_row else None
        if planting is None:
            raise HTTPException(
                status_code=422,
                detail="تاريخ الزراعة مفقود — مرّر days_after_planting أو سجّل تاريخ الزراعة.",
            )
        das = (date.today() - planting).days
        if das < 0:
            raise HTTPException(status_code=422, detail="تاريخ الزراعة في المستقبل (عمر سالب).")

    # 3. NDVI الحيّ (جوهر الربط): تجاوز الطلب > COG طازج > المخزَّن > لا شيء (تدرّج صادق).
    #    الطازج يُجلب خدميّاً من raster-service (خارج اتّصال القاعدة) فقط إن لم يُمرَّر تجاوز
    #    و prefer_fresh_ndvi=True. والمخزَّن يُسأل عنه raster قبل استعماله: قد تكون صورته سُحِبت.
    #    ولا تُستعمَل قيمةٌ أقدم من عمر NDVI المقبول، طازجةً كانت أو مخزَّنة: لا تصف محصول اليوم.
    ndvi_date = freshness.get("ndvi_date")
    stored_ndvi = current_ndvi(freshness.get("ndvi_mean"), ndvi_date)
    fresh_ndvi = fresh_ndvi_date = None
    if req.ndvi is None and req.prefer_fresh_ndvi:
        fresh_ndvi, fresh_ndvi_date = await _fetch_fresh_ndvi(
            field_id, getattr(user, "tenant_id", None)
        )
        fresh_ndvi = current_ndvi(fresh_ndvi, fresh_ndvi_date)
    if req.ndvi is None and fresh_ndvi is None:
        stored_ndvi = await _still_approved(
            field_id, getattr(user, "tenant_id", None), stored_ndvi, ndvi_date
        )
    ndvi_used, ndvi_source = _pick_ndvi(req.ndvi, fresh_ndvi, stored_ndvi)
    if ndvi_source == "raster_fresh_cog":
        ndvi_date = fresh_ndvi_date  # تاريخ اقتناء المنتج المرصود (لا date.today())
    elif ndvi_source != "imagery_automation_fields":
        ndvi_date = None  # تاريخ قيمةٍ لم تُستعمَل، ولا يومَ لقيمةٍ كتبها صاحب الطلب

    # 4. الملوحة (تجاوز الطلب > أحدث ECe معتمَد > 0)
    soil_ece, soil_ece_source, salinity_review_required = _soil_ece_input(req.soil_ece, freshness)

    # 5. الطقس (مُمرَّر أو حيّ من weather-service) — خارج اتّصال القاعدة (لا حبس وصلة أثناء HTTP)
    field_lat = field_row["lat"] if field_row else None
    field_lon = field_row["lon"] if field_row else None
    weather, weather_source = await _resolve_weather(req, field_lat, field_lon)

    # 6. ET0 من **منتج محرّك الطقس** (المصدر الوحيد؛ لا نواة محلّيّة) بطقس اللقطة. تعذّر
    #    المحرّك ⇒ 503 fail-closed (لا حساب ET0 محلّيّ بديل). WS-C.1b Zero-Legacy.
    try:
        et0_prod = await get_et0_product(
            t_max_c=weather.temp_max_c,
            t_min_c=weather.temp_min_c,
            solar_rad_mj_m2=weather.solar_radiation_mj_m2,
            rh_mean_pct=weather.humidity_pct,
            wind_2m_ms=weather.wind_speed_m_s,
            lat_deg=weather.latitude_deg,
            elevation_m=weather.elevation_m,
            day_of_year=weather.day_of_year,
            tenant_id=getattr(user, "tenant_id", None),
        )
    except HTTPException as exc:
        if exc.status_code in (502, 503, 504):
            raise HTTPException(
                status_code=503,
                detail="weather-engine ET0 unavailable — fail-closed (no local ET0 fallback)",
            ) from exc
        raise
    et0_mm = et0_prod.get("et0_mm")
    if et0_mm is None:
        raise et0_unavailable_http_exception(et0_prod)

    try:
        result = compute_etc_dual(
            weather,
            profile,
            das,
            soil_ece=soil_ece,
            de_mm=req.de_mm,
            texture=req.texture,
            fw=req.fw,
            crop_height_m=req.crop_height_m,
            ndvi=ndvi_used,
            ndvi_bare=req.ndvi_bare,
            ndvi_full=req.ndvi_full,
            et0_override=float(et0_mm),
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"تعذّر حساب ETc المزدوج: {e}") from e

    if ndvi_used is None:
        result.assumptions.append("NDVI غير متاح للحقل ⇒ Kcb من العمر (تدرّج صادق، لا اختلاق)")

    payload = asdict(result)
    payload["field_id"] = field_id
    payload["weather_source"] = weather_source
    # نَسَب ET0 من منتج محرّك الطقس المرجعيّ (المصدر الوحيد) — يُعرَض في مخرَج etc-dual.
    payload["et0"] = {
        "et0_mm": et0_prod.get("et0_mm"),
        "method": et0_prod.get("method"),
        "quality_status": et0_prod.get("quality_status"),
        "formula_version": et0_prod.get("formula_version"),
        "valid_time": et0_prod.get("valid_time"),
        "weather_snapshot_id": et0_prod.get("weather_snapshot_id"),
        "source": "weather-engine",
    }
    payload["ndvi"] = {
        "used": ndvi_used,
        "source": ndvi_source,
        "date": ndvi_date.isoformat() if hasattr(ndvi_date, "isoformat") else ndvi_date,
    }
    payload["inputs"] = {
        "crop_id": crop_id,
        "days_after_planting": das,
        "soil_ece": soil_ece,
        "soil_ece_source": soil_ece_source,
        # A critical ECe behind a newer non-ECe extract (field_state escalates it).
        "salinity_review_required": salinity_review_required,
        # يومُ السنة الذي حُسِب به ET0 ومصدرُه (مُرسَل أو تاريخ الخادم) — G15.
        "day_of_year": weather.day_of_year,
        "day_of_year_source": resolve_day_of_year(req.day_of_year)[1],
    }
    return payload


def _soil_ece_input(request_ece, freshness: dict) -> tuple[float, str, bool]:
    """(ECe, its source, salinity review required) — request > approved ECe > 0.

    The ECe rule is field_state's (gather_field_freshness): a newest EC that is not an ECe
    leaves the ECe unknown, so the default 0 is labelled unknown, never a measured low; so does
    an ECe past its age, or one of another depth than the surface. A critical ECe of any depth
    that the surface does not show is reported (``salinity_review_required``)."""
    if request_ece is not None:
        return request_ece, "request", False
    if freshness.get("soil_ec") is not None:
        # W1-03: the store the ECe came from (soil_lab_results or the labelled legacy table).
        source = (
            freshness.get("soil_ec_source")
            or freshness.get("soil_lab_source")
            or "soil_lab_results"
        )
        return float(freshness["soil_ec"]), source, freshness.get("soil_ec_critical") is not None
    review = freshness.get("soil_ec_critical") is not None
    if freshness.get("soil_ec_other_extract"):
        return 0.0, "default_ece_unknown_newer_extract_not_ece", review
    if freshness.get("soil_ec_prior_ece"):
        return 0.0, "default_ece_unknown_last_ece_too_old", review
    if freshness.get("soil_ec_layers"):
        return 0.0, "default_ece_unknown_surface_not_measured", review
    return 0.0, "default", False
