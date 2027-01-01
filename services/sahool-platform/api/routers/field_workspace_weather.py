"""api/routers/field_workspace_weather.py — Field Workspace weather façade (UI-27).

يوحّد endpoints الطقس التي تحتاجها صفحة Field Workspace حول field_id، بدلاً من أن
تعرف الواجهة lat/lon أو تجمع مصادر متعددة بنفسها. لا توجد توصيات وهمية: عند فشل
مصدر الطقس نرجع 503/502 واضحاً، وعند غياب الحقل نرجع 404.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException, Query

from api.field_context import _field_weather_context, _latest_soil_moisture
from api.platform_runtime import _db_unavailable, require_permission, tenant_connection
from api.weather_service_client import (
    get_chill_accumulation,
    get_current_weather,
    get_lodging_risk,
    get_operation_plan,
    get_pollination_risk,
    get_thermal_stress,
    get_weather_forecast,
)

router = APIRouter()
_OPERATIONS = "spraying,irrigation,harvesting,sowing,fertilizing"


# ─── مُحوِّلُ غلافِ خدمة الطقس ──────────────────────────────────────
#
# **لمَ مُحوِّلٌ أصلاً:** موصّلُ المزوّد (`api.connectors.openmeteo`) يُعيد **كائناتٍ
# مُصنَّفة** (`CurrentWeather` · `list[DailyForecast]`) فيقرأ منها المستدعي بالنقطة،
# بينما `weather_service_client` يُعيد **قاموساً** هو مشاهدةٌ من
# `CanonicalWeatherState`: الآنُ مُسطَّحٌ في المستوى الأعلى، والتوقّعُ تحت المفتاح
# `days`. فالفرقُ ليس في المفاتيح — **هي متطابقة حرفيّاً** (`temperature_c` ·
# `humidity_pct` · `precipitation_mm` · `et0_mm` · `date`) — بل في **شكل الوصول**
# وفي أنّ المفتاحَ قد يغيب رأساً.
#
# **والناقصُ يصل `None` مُسمّى، لا صفراً:** مقيسٌ بالتنفيذ على المسار الحقيقيّ —
# رطوبةٌ غائبةٌ عن المزوّد ⇒ `humidity_pct: None` في المشاهدة، واسمُها في
# `missing_fields`، و`quality_status: degraded`. فالخدمةُ **تُصرِّح** بما غاب بدل
# أن تُصفّره؛ والخطرُ كلُّه في المستهلك: `sum(... or 0.0)` بلا فحصٍ يُعيد الكذبَ
# الذي أزالته الخدمة. ولذلك يُعيد `_reading` قيمةً أو `None` ويقرّر كلُّ مسارٍ
# صراحةً — لا يُخفي القسرَ داخل المُحوِّل.


def _forecast_days(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """أيّامُ التوقّع من غلاف `forecast_view` — لا من جذر الردّ.

    `forecast_view` مجموعةٌ فائقة: `days`/`range`/`model`/`timezone`/`location`
    مع غلافِ الجودة (`quality_status`/`day_count`/`days_missing_fields`). فالقائمةُ
    تحت `days`، وقراءتُها من الجذر تُعطي فراغاً صامتاً.
    """
    days = payload.get("days") if isinstance(payload, dict) else None
    if not isinstance(days, list):
        return []
    return [day for day in days if isinstance(day, dict)]


def _reading(source: dict[str, Any] | None, key: str) -> float | None:
    """قراءةٌ رقميّة أو `None` — **ولا افتراضَ صفريّ هنا**.

    الصفرُ قراءةٌ فيزيائيّة مشروعة (`0.0 mm` = لا مطر)، فلا يُميَّز من الغياب
    بعد القسر. يُعيدُها المُحوِّلُ صادقةً ويقرّر كلُّ مسارٍ ما يفعله بالمفقود.
    """
    if not isinstance(source, dict):
        return None
    value = source.get(key)
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _complete_precipitation_total(
    sources: list[dict[str, Any]], *, expected_count: int
) -> tuple[float | None, list[int]]:
    """يستخرج القراءات من القواميس ثمّ يسأل **السياسة المشتركة** — لا يُعيد حكمَها.

    كان الحكمُ مكتوباً هنا وحدَه بينما `fields.py` و`main.py` تجمعان
    ``sum(... or 0.0)`` بلا حارس — علاجٌ ضيّقٌ تحت فجوةٍ عريضة. فانتقل الحكمُ إلى
    `weather_advice.complete_rain_total` على ``list[float | None]`` مُجرَّدةٍ من
    الشكل، وبقي هنا **الاستخراجُ** وحدَه: القاموسُ شكلٌ، والسياسةُ واحدة.
    """
    from api.weather_advice import complete_rain_total  # استيرادٌ كسول كسائر الملفّ

    readings = [
        _reading(sources[index], "precipitation_mm") if index < len(sources) else None
        for index in range(expected_count)
    ]
    return complete_rain_total(readings, expected_count=expected_count)


def _precipitation_incomplete(*, context: str, missing_intervals: list[int]) -> HTTPException:
    """يلفّ **جسمَ الخطأ المشترك** — فلا يُبلَّغ العطلُ نفسُه برمزين في مسارين."""
    from api.weather_advice import precipitation_incomplete_detail

    return HTTPException(
        status_code=503,
        detail=precipitation_incomplete_detail(
            context=context, missing_intervals=missing_intervals
        ),
    )


def _score_to_suitability(score: float | None) -> str:
    if score is None:
        return "unknown"
    if score >= 0.8:
        return "optimal"
    if score >= 0.55:
        return "acceptable"
    if score >= 0.3:
        return "poor"
    return "unsafe"


# سُلَّمُ الإزاحات الذي تعمل به خدمةُ الطقس — كثيفٌ قريباً ومتباعدٌ بعيداً.
_HORIZON_LADDER = (0, 1, 3, 6, 12, 24, 48, 72, 96, 120, 144, 168)


def _series_for_horizon(horizon_hours: int) -> str:
    """يبني سلسلةَ الإزاحات من الأفق المطلوب — **لا من عتبةٍ ثنائيّة**.

    كان الأفقُ يُقبَل ويُتحقَّق منه (`ge=1, le=168`) ثمّ يُستعمَل قيمةً منطقيّةً
    وحدها (`> 48`): **١٦٨ قيمةً مقبولة تُكرِم سلوكين**، فـ`49` و`168` يُنتِجان
    الطلبَ نفسَه حرفيّاً. مُعامِلٌ يَعِد بأفقٍ ويُسلّم إحدى دلوَين يكذب على
    مستهلكه بلا أن يُخطئ.

    والتعميمُ **يحفظ السلوكين القائمين عند نقطتيهما بالضبط**: `48` يُعطي
    `0,1,3,6,12,24,48` كما كان، و`168` يُعطي السلسلةَ الطويلةَ كما كانت. وما
    بينهما — وما دونهما — صار له سلسلتُه: آخرُ نقطةٍ هي الأفقُ المطلوب نفسُه، فمن
    طلب `49` ساعةً حصل على إطارٍ عندها لا عند `48`.
    """
    points = [h for h in _HORIZON_LADDER if h < horizon_hours]
    points.append(horizon_hours)
    return ",".join(str(h) for h in points)


def _window_from_operation(item: dict[str, Any]) -> dict[str, Any]:
    best = item.get("best") if isinstance(item.get("best"), dict) else {}
    decision = best.get("operation") if isinstance(best.get("operation"), dict) else {}
    score_raw = decision.get("score") if isinstance(decision, dict) else None
    try:
        score = float(score_raw) if score_raw is not None else None
    except Exception:  # noqa: BLE001 — upstream value malformed
        score = None
    limiting = decision.get("limiting_factors") if isinstance(decision, dict) else None
    # `best` يحمل مفتاحين: `time` **رمزيّ** (`"now"` / `"+72h"` من
    # `tiles.time_key_from_hour`) و`weather_time` **طابعٌ زمنيٌّ حقيقيّ** من
    # المزوّد. وكانت الأولويّةُ للرمزيّ — فحقلٌ اسمُه `start_at` يحمل `"+72h"`،
    # ويُصيَّر كما هو للمزارع في `FieldWorkspaceWeatherPanel.tsx` («`+72h` → —»).
    # وأحدُهم لاحظ التناقضَ فعالج **تسميةَ العَرَض** («وقتُ البدء — أفقٌ ساعيّ»)
    # بدل المصدر.
    #
    # فالأولويّةُ انعكست: `start_at` طابعٌ زمنيٌّ أو `None`، ولا يحمل رمزاً أبداً.
    # والإزاحةُ لم تُفقَد — لها حقلُها المُسمّى `start_offset_hours`. حقلٌ يَعِد
    # بوقتٍ ويُسلّم رمزاً يكذب على كلّ مَن يُحلّله.
    start_at = best.get("weather_time")
    return {
        "operation": item.get("operation"),
        "start_at": start_at if isinstance(start_at, str) else None,
        "start_offset_hours": best.get("hour_offset"),
        "end_at": None,
        "suitability": _score_to_suitability(score),
        "score": score,
        "owner_status": decision.get("status"),
        "limiting_factors": limiting if isinstance(limiting, list) else [],
        "confidence": None,
        "advice_ar": item.get("advice_ar"),
        "recommended": bool(item.get("recommended")),
    }


@router.get("/api/v1/fields/{field_id}/weather/thermal-stress")
async def field_weather_thermal_stress(
    field_id: str,
    days: int = Query(3, ge=1, le=16),
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """الإجهاد الحراريّ المركّب (حرّ نهار × برد ليل) للحقل مشروطاً بالمحصول/المرحلة.

    الخادم يستنتج lat/lon والمحصول/المرحلة من سياق الحقل ثم يطلب منتج الطقس الحتميّ
    من weather-service (منطق الطقس لا يُحسب في المتصفّح). صدق: غياب المحصول/المرحلة
    ⇒ الخدمة تُرجِع insufficient_context (دور supporting، لا حجب قرار).
    """
    try:
        async with tenant_connection(user) as conn:
            lat, lon, crop, stage, _days = await _field_weather_context(conn, field_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة سياق طقس الحقل", exc) from exc

    try:
        product = await get_thermal_stress(
            lat, lon, crop=crop, stage=stage, days=days, model="best_match"
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=503,
            detail="تعذّر جلب منتج الإجهاد الحراريّ من خدمة الطقس. حاول لاحقاً.",
        ) from exc

    return {"field_id": field_id, "crop": crop, "growth_stage": stage, **product}


@router.get("/api/v1/fields/{field_id}/weather/crop-stress")
async def field_weather_crop_stress(
    field_id: str,
    plant_height_cm: float | None = Query(None, ge=0, le=1000),
    chill_start_date: str | None = Query(None, min_length=10, max_length=10),
    chill_end_date: str | None = Query(None, min_length=10, max_length=10),
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """عائلة إجهاد المحصول للحقل في نداء واحد: الرقود + التلقيح + تراكم البرودة.

    مُجمَّع كي لا يُنمّي عدد راوترات المنصّة (فلسفة التفكيك)؛ منطق الطقس كلّه في
    weather-service. كلّ منتج **best-effort**: تعذّر أحدها يُسجَّل خطأً مُعلَناً لا يُسقِط
    الباقي. المحصول/المرحلة يُمرَّران من سياق الحقل (شرط التصنيف؛ fail-closed عند الغياب).
    """
    from datetime import UTC, datetime, timedelta

    try:
        async with tenant_connection(user) as conn:
            lat, lon, crop, stage, _days = await _field_weather_context(conn, field_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة سياق طقس الحقل", exc) from exc

    if (chill_start_date is None) != (chill_end_date is None):
        raise HTTPException(status_code=422, detail="حدّد بداية فترة البرودة ونهايتها معاً.")
    default_window = chill_start_date is None and chill_end_date is None
    if default_window:
        today = datetime.now(UTC).date()
        chill_end_date = (today - timedelta(days=1)).isoformat()
        chill_start_date = (today - timedelta(days=120)).isoformat()

    products: dict[str, Any] = {}
    errors: dict[str, str] = {}

    async def _collect(name: str, coro):
        try:
            products[name] = await coro
        except Exception as exc:  # noqa: BLE001 — best-effort: خطأ منتج لا يُسقِط الباقي
            errors[name] = str(exc)[:200]

    await _collect(
        "lodging_risk",
        get_lodging_risk(
            lat, lon, crop=crop, stage=stage, plant_height_cm=plant_height_cm, model="best_match"
        ),
    )
    await _collect(
        "pollination_weather_risk",
        get_pollination_risk(lat, lon, crop=crop, stage=stage, model="best_match"),
    )
    await _collect(
        "chill_accumulation",
        get_chill_accumulation(
            lat, lon, crop=crop, start_date=chill_start_date, end_date=chill_end_date
        ),
    )

    if isinstance(products.get("chill_accumulation"), dict):
        products["chill_accumulation"]["window_basis"] = (
            "rolling_120_utc_days" if default_window else "user_supplied"
        )
    if not products:
        raise HTTPException(status_code=503, detail="تعذّر جلب منتجات إجهاد المحصول من خدمة الطقس.")
    return {
        "field_id": field_id,
        "crop": crop,
        "growth_stage": stage,
        "products": products,
        "partial": bool(errors),
        "errors": errors,
    }


@router.get("/api/v1/fields/{field_id}/weather/operation-windows")
async def field_weather_operation_windows(
    field_id: str,
    season_id: str | None = Query(None),
    horizon_hours: int = Query(48, ge=1, le=168),
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """نوافذ العمليات الزراعية للحقل من weather-service.

    الواجهة تمرّر field_id فقط؛ الخادم يستنتج lat/lon من الحقل ضمن المستأجر ثم يطلب
    خطة تشغيل من weather-service. لا يتم حساب النوافذ في المتصفح.
    """
    try:
        async with tenant_connection(user) as conn:
            lat, lon, _crop, _stage, _days = await _field_weather_context(conn, field_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة سياق طقس الحقل", exc) from exc

    return await read_operation_windows(
        field_id, lat=lat, lon=lon, season_id=season_id, horizon_hours=horizon_hours
    )


def _valid_owner_operation(item: Any, names: list[str], offsets: set[int]) -> bool:
    if not isinstance(item, dict) or item.get("operation") not in names:
        return False
    recommended, best = item.get("recommended"), item.get("best")
    if not isinstance(recommended, bool) or not isinstance(best, dict):
        return False
    decision, offset = best.get("operation"), best.get("hour_offset")
    if not isinstance(decision, dict) or decision.get("operation") != item["operation"]:
        return False
    score, status = decision.get("score"), decision.get("status")
    if (
        type(score) not in (int, float)
        or not 0 <= score <= 1
        or status not in ("ok", "insufficient_data")
        or (status == "insufficient_data" and recommended)
        or type(offset) is not int
        or offset not in offsets
    ):
        return False
    timestamp = best.get("weather_time")
    if timestamp is None:
        return not recommended
    if not isinstance(timestamp, str) or "T" not in timestamp:
        return False
    try:
        datetime.fromisoformat(timestamp)
    except ValueError:
        return False
    return True


async def read_operation_windows(
    field_id: str,
    *,
    lat: float,
    lon: float,
    season_id: str | None = None,
    horizon_hours: int = 48,
) -> dict[str, Any]:
    """Project the owner's operation plan for an already authorized field location."""
    hours = _series_for_horizon(horizon_hours)
    try:
        plan = await get_operation_plan(
            lat,
            lon,
            operations=_OPERATIONS,
            hours=hours,
            model="best_match",
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=503,
            detail="تعذّر جلب نوافذ العمليات من خدمة الطقس. حاول لاحقاً.",
        ) from exc

    location = plan.get("location") if isinstance(plan, dict) else None
    if not isinstance(location, dict) or (location.get("lat"), location.get("lon")) != (lat, lon):
        raise HTTPException(status_code=502, detail="موقع نوافذ العمليات لا يطابق موقع الحقل.")
    operations = plan.get("operations")
    names = _OPERATIONS.split(",")
    allowed_offsets = {int(hour) for hour in hours.split(",")}
    if (
        not isinstance(operations, list)
        or len(operations) != len(names)
        or not all(_valid_owner_operation(op, names, allowed_offsets) for op in operations)
        or {op["operation"] for op in operations} != set(names)
    ):
        raise HTTPException(
            status_code=502, detail="استجابة نوافذ العمليات من مالك الطقس غير صالحة."
        )
    windows = [_window_from_operation(op) for op in operations]
    return {
        "field_id": field_id,
        "season_id": season_id,
        "windows": windows,
        "degraded": bool(plan.get("partial")),
        "warning_ar": "بعض مصادر الطقس تعذّرت؛ النتيجة جزئية." if plan.get("partial") else None,
        "source": plan.get("source"),
    }


async def _irrigation_field_inputs(
    user: UserSchema, field_id: str
) -> tuple[float, float, str | None, str | None, int | None, Any]:
    """مُدخلاتُ القاعدة لتوصية الريّ: سياقُ الحقل وآخرُ قراءة رطوبة — في اتّصالٍ مستأجرٍ واحد.

    ``(lat, lon, crop, stage, days_since_sowing, soil_reading)``. فاصلٌ بين القراءة من
    القاعدة وما يُبنى عليها: فاختبارُ القرار يُبدِّل هذا الفاصل لا مُورِّدَ الاتّصال.
    """
    try:
        async with tenant_connection(user) as conn:
            lat, lon, crop, stage, days_since_sowing = await _field_weather_context(conn, field_id)
            soil_reading = await _latest_soil_moisture(conn, field_id, root_zone=True)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة سياق الحقل", exc) from exc
    return lat, lon, crop, stage, days_since_sowing, soil_reading


@router.get("/api/v1/fields/{field_id}/weather/irrigation-advice")
async def field_irrigation_advice_facade(
    field_id: str,
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """توصية ريّ خادمية من ET0/Kc/المطر ورطوبة التربة إن توفرت."""
    from core.season_phenology import resolve_crop_id, stage_kc

    from api.soil_telemetry import irrigation_soil_input
    from api.weather_advice import (
        RAIN_RECENT_NOT_OBSERVED,
        irrigation_advice,
        irrigation_rain_window,
    )

    lat, lon, crop, stage, days_since_sowing, soil_reading = await _irrigation_field_inputs(
        user, field_id
    )

    if stage is None:
        raise HTTPException(
            422,
            {
                "code": "FIELD_GROWTH_STAGE_UNAVAILABLE",
                "message_ar": "يلزم موسم وتاريخ زراعة صالحان لحساب احتياج الري.",
            },
        )

    try:
        forecast = await get_weather_forecast(lat, lon, days=3)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="تعذّر جلب الطقس من خدمة الطقس.") from exc

    days = _forecast_days(forecast)
    et0 = _reading(days[0], "et0_mm") if days else None
    if et0 is None:
        raise HTTPException(status_code=503, detail="بيانات ET₀ غير متوفّرة حالياً.")
    # G8 + مراجعة #1329: مجموعُ اليوم توقّعٌ لا رصد ⇒ لا يُخصَم؛ نافذةٌ واحدة مع مسار التوصية.
    recent_rain, forecast_rain, missing_rain = irrigation_rain_window(
        [_reading(day, "precipitation_mm") for day in days[:3]]
    )
    if missing_rain:
        raise _precipitation_incomplete(
            context="irrigation_advice",
            missing_intervals=missing_rain,
        )
    assert recent_rain is not None and forecast_rain is not None
    # G9: الوحدةُ والعمرُ يُمرَّران — القديمةُ لا تبلغ المُقرِّر، وVWC لا تُقرأ «ماءً متاحاً».
    soil = irrigation_soil_input(soil_reading)
    advice = irrigation_advice(
        et0_mm=et0,
        crop=crop,
        stage=stage,
        rain_recent_mm=recent_rain,
        forecast_rain_mm=forecast_rain,
        soil_moisture_pct=soil.pop("usable_pct"),
        soil_moisture_unit_kind=soil["soil_moisture_unit_kind"] or "available_pct",
        # G1: Kc اليوميّ (FAO-56) من عمر المحصول — لا قيمة المرحلة الواحدة لكامل المرحلة.
        kc_override=stage_kc(resolve_crop_id(crop), days_since_sowing),
    )
    advice.update(
        {
            "field_id": field_id,
            "crop": crop,
            "stage": stage,
            "source": "weather-service",
            "rain_recent_source": RAIN_RECENT_NOT_OBSERVED,
            **soil,
        }
    )
    return advice


@router.get("/api/v1/fields/{field_id}/weather/disease-risk")
async def field_disease_risk_facade(
    field_id: str,
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """مخاطر أمراض فطرية من بيانات الطقس فقط، بدون تخمين من الواجهة."""
    from api.weather_advice import disease_risk

    try:
        async with tenant_connection(user) as conn:
            lat, lon, crop, _stage, _days = await _field_weather_context(conn, field_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة سياق الحقل", exc) from exc

    try:
        current = await get_current_weather(lat, lon)
        forecast = await get_weather_forecast(lat, lon, days=3)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="تعذّر جلب الطقس من خدمة الطقس.") from exc

    # مُدخَلا الخطر إلزاميّان، والفحصُ هنا يُغلِق **عطلين سابقين** للموصّل معاً
    # (`openmeteo.py:279-280`: `c.get("temperature_2m", 0)`):
    #   • مفتاحٌ **غائب** ⇒ `0` صامت. و`0°م` مع `0٪` رطوبةً ليسا خطأً واضحاً بل
    #     قراءةً تخفض خطرَ الأمراض إلى `low` — **جوابٌ مطمئنٌّ من لا-بيانات**.
    #   • مفتاحٌ **حاضرٌ بقيمة null** ⇒ `None` ⇒ `float(None)` في `disease_risk`
    #     ⇒ `TypeError` غيرَ ملتقَط ⇒ ٥٠٠.
    # فالمُدخَلُ الواحدُ كان يُنتِج كذبةً أو انهياراً حسب شكلِ نقصِه. وخدمةُ الطقس
    # تُصرِّح بالناقص (`missing_fields`)، فيصير الجوابُ الصادقُ ٥٠٣ يُسمّيه.
    temp_c = _reading(current, "temperature_c")
    humidity_pct = _reading(current, "humidity_pct")
    if temp_c is None or humidity_pct is None:
        missing = [
            name
            for name, value in (("الحرارة", temp_c), ("الرطوبة", humidity_pct))
            if value is None
        ]
        raise HTTPException(
            status_code=503,
            detail=f"قياسات الطقس ناقصة ({' و'.join(missing)}) — لا يمكن تقدير مخاطر الأمراض.",
        )

    rain_3d, missing_rain = _complete_precipitation_total(
        _forecast_days(forecast)[:3], expected_count=3
    )
    if missing_rain:
        raise _precipitation_incomplete(
            context="disease_risk",
            missing_intervals=missing_rain,
        )
    assert rain_3d is not None
    risk = disease_risk(
        temp_c=temp_c,
        humidity_pct=humidity_pct,
        rain_mm_3d=rain_3d,
        crop=crop,
    )
    risk.update(
        {
            "field_id": field_id,
            "crop": crop,
            "temperature_c": round(temp_c, 1),
            "humidity_pct": round(humidity_pct, 1),
            "rain_mm_3d": round(rain_3d, 1),
            "source": "weather-service",
        }
    )
    return risk


# ════════════════════════════════════════════════════════════════════════════
# W1-17 — server-derived weather signals for the field-bound decision playbook
# ════════════════════════════════════════════════════════════════════════════
# The decision playbook (``POST /api/v1/agro/decision-playbook`` with ``field_id``) reads its
# weather from here, never from the request: operation plan (spraying), thermal stress and
# disease risk from weather-service, reduced to ``WeatherSignal`` by ``core.weather_signals``.
# Each product is fetched on its own; a failed product is named in ``unavailable`` and its
# signals are absent, except spraying, which fails closed to ``spray_unsafe``. When every
# product fails the playbook answers 503. Tests replace ``fetch_decision_field_context`` and
# the weather_service_client names bound in this module (store-function level, no fake DB).

# Include the following hour for every spray start. The last pair ends at the 48 h horizon.
SPRAY_HOURS = "0,1,2,3,4,6,7,12,13,24,25,47,48"
WEATHER_MODEL = "best_match"


async def fetch_decision_field_context(
    user, field_id: str
) -> tuple[float, float, str | None, str | None]:
    """Field location, crop and stage, read under the caller's tenant (RLS)."""
    try:
        async with tenant_connection(user) as conn:
            lat, lon, crop, stage, _days = await _field_weather_context(conn, field_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("قراءة سياق طقس الحقل", exc) from exc
    return lat, lon, crop, stage


async def fetch_decision_disease_risk(lat: float, lon: float, crop: str | None) -> dict[str, Any]:
    """Disease risk from weather-service current + 3-day forecast; incomplete inputs raise.

    Same rule and same fail-closed inputs as ``GET /fields/{id}/weather/disease-risk``:
    missing temperature, humidity or any of the three rain days is absence, never zero.
    """
    import asyncio

    from api.weather_advice import complete_rain_total, disease_risk

    current, forecast = await asyncio.gather(
        get_current_weather(lat, lon, model=WEATHER_MODEL),
        get_weather_forecast(lat, lon, days=3, model=WEATHER_MODEL),
    )

    def _reading(source: Any, key: str) -> float | None:
        if not isinstance(source, dict):
            return None
        try:
            return float(source.get(key))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None

    temp_c = _reading(current, "temperature_c")
    humidity_pct = _reading(current, "humidity_pct")
    days = forecast.get("days") if isinstance(forecast, dict) else None
    days = [d for d in days if isinstance(d, dict)] if isinstance(days, list) else []
    rain_3d, missing = complete_rain_total(
        [_reading(days[i], "precipitation_mm") if i < len(days) else None for i in range(3)],
        expected_count=3,
    )
    if temp_c is None or humidity_pct is None or rain_3d is None or missing:
        raise ValueError("disease risk inputs incomplete (temperature, humidity or 3-day rain)")
    risk = disease_risk(temp_c=temp_c, humidity_pct=humidity_pct, rain_mm_3d=rain_3d, crop=crop)
    risk.update(
        {
            "temperature_c": round(temp_c, 1),
            "humidity_pct": round(humidity_pct, 1),
            "rain_mm_3d": round(rain_3d, 1),
            "current_snapshot_id": (
                current.get("source_snapshot_id") or current.get("weather_snapshot_id")
            )
            if isinstance(current, dict)
            else None,
        }
    )
    return risk


async def derive_field_weather_signals(user, field_id: str) -> dict[str, Any]:
    """``{crop, signals, weather_snapshot_id, unavailable, sources, ...}`` for one field.

    ``context_missing`` names the field facts that were absent (no active crop, no growth
    stage), so a playbook built without them says so instead of reading as complete.
    ``stale_frames`` lists the operation-plan hours weather-service served from an old cache
    entry after a failed refresh (``cache_state == "stale_fallback"`` or ``upstream_error``).
    """
    import asyncio
    import logging

    from core.weather_signals import (
        WeatherSignal,
        decision_weather_snapshot_id,
        disease_signals,
        spray_signals_from_operation_plan,
        spraying_frames_for_snapshot,
        thermal_signals,
    )

    logger = logging.getLogger("sahool.field_decision_weather")
    lat, lon, crop, stage = await fetch_decision_field_context(user, field_id)

    products: dict[str, Any] = {}
    unavailable: dict[str, str] = {}

    async def _collect(name: str, coro) -> None:
        try:
            products[name] = await coro
        except Exception as exc:  # noqa: BLE001 — each product is optional; absence is named
            logger.warning("decision weather product %s unavailable: %s", name, type(exc).__name__)
            unavailable[name] = type(exc).__name__

    # The three products are independent: fetched concurrently, so the latency is the
    # slowest call, not the sum. ``_collect`` never raises (absence is named instead).
    await asyncio.gather(
        _collect(
            "operation_plan",
            get_operation_plan(
                lat, lon, operations="spraying", hours=SPRAY_HOURS, model=WEATHER_MODEL
            ),
        ),
        _collect(
            "thermal_stress",
            get_thermal_stress(lat, lon, crop=crop, stage=stage, days=3, model=WEATHER_MODEL),
        ),
        _collect("disease_risk", fetch_decision_disease_risk(lat, lon, crop)),
    )

    if not products:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "FIELD_DECISION_WEATHER_UNAVAILABLE",
                "message_ar": "تعذّر جلب أيّ منتج طقس للحقل؛ لا يمكن بناء دليل القرار.",
                "unavailable": unavailable,
            },
        )

    plan = products.get("operation_plan")
    thermal = products.get("thermal_stress")
    disease = products.get("disease_risk")

    signals: list[WeatherSignal] = [
        *spray_signals_from_operation_plan(plan),
        *thermal_signals(thermal),
        *disease_signals(disease),
    ]
    if isinstance(thermal, dict) and thermal.get("status") not in (None, "ok"):
        unavailable.setdefault("thermal_stress", str(thermal.get("status")))

    snapshot_id = decision_weather_snapshot_id(
        {
            "location": {"lat": round(float(lat), 4), "lon": round(float(lon), 4)},
            "model": WEATHER_MODEL,
            "crop": crop,
            "stage": stage,
            "spraying_frames": spraying_frames_for_snapshot(plan),
            "thermal_stress": {k: v for k, v in thermal.items() if k != "location"}
            if isinstance(thermal, dict)
            else None,
            "disease_inputs": {
                k: disease.get(k)
                for k in ("temperature_c", "humidity_pct", "rain_mm_3d", "current_snapshot_id")
            }
            if isinstance(disease, dict)
            else None,
            "unavailable": sorted(unavailable),
        }
    )
    context_missing = [
        name for name, value in (("crop", crop), ("growth_stage", stage)) if not value
    ]
    stale_frames = [
        frame.get("hour_offset")
        for frame in spraying_frames_for_snapshot(plan)
        if str(frame.get("cache_state") or "") == "stale_fallback" or frame.get("upstream_error")
    ]
    plan_errors = plan.get("upstream_errors") if isinstance(plan, dict) else None
    return {
        "crop": crop,
        "growth_stage": stage,
        "context_missing": context_missing,
        "stale_frames": stale_frames,
        "operation_plan_partial": bool(plan.get("partial")) if isinstance(plan, dict) else None,
        "operation_plan_upstream_errors": list(plan_errors)
        if isinstance(plan_errors, list)
        else [],
        "signals": signals,
        "weather_snapshot_id": snapshot_id,
        "unavailable": unavailable,
        "sources": {
            "operation_plan": "weather-service:/v1/weather/operation-plan"
            if plan is not None
            else None,
            "thermal_stress": "weather-service:/v1/weather/thermal-stress"
            if thermal is not None
            else None,
            "disease_risk": "weather-service:/v1/weather/current+forecast"
            if disease is not None
            else None,
        },
    }
