"""api/routers/scenario.py — سيناريوهات "ماذا لو" الفيزيائيّة (What-If)
=======================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدوالّ الثلاث حرفيّاً مع تغيير ``@app`` إلى ``@router``.

حساب فيزيائي offline فوق ميزان الماء/GDD — لا توأم رقمي، لا M2M، لا ML.
الدوالّ المساعِدة (``whatif_*``) والمحوّلات (``DailyTemp``/``WeatherInput``)
تُستورَد مباشرةً من وحداتها الأصليّة (نفس الكائنات التي كان ``main`` يستوردها —
نُقل الاستيراد هنا لإزالة F401 من ``main`` بعد نقل الدوالّ). نماذج الطلب تبقى
مُعرَّفةً في ``main`` وتُستورَد من ``api.main`` حفظاً لـ``_rebuild_pydantic_models``
واستيرادات الاختبارات. لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه
في نهايته فقط، فيُحلّ الاستيراد.
"""

from __future__ import annotations

from typing import Literal

from core.canonical_schemas import UserSchema
from core.economic_scenarios import compare_economic_scenarios
from core.gdd_phenology import complete_gdd_total, valid_temperature_pair
from core.season_phenology import resolve_crop_id
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool

from api.api_models import WhatIfPlantingRequest, WhatIfRainRequest, WhatIfTempRequest
from api.gdd_tracker import GDD_CROP_PARAMS, stage_result_from_cumulative, tracking_method
from api.irrigation_models import resolve_day_of_year, resolve_latitude
from api.platform_runtime import get_current_user
from api.scenario_whatif import (
    whatif_planting_date,
    whatif_rainfall_change,
    whatif_temperature_shift,
)
from api.water_balance import WeatherInput as _WInput
from api.water_twin import (
    DayPlan,
    compare_scenarios,
    delay_irrigation,
    scale_irrigation,
)
from api.weather_service_client import (
    et0_unavailable_http_exception,
    get_et0_product,
    get_gdd_product,
)
from shared.agronomy.numeric_validation import FiniteInteger, FiniteNumber, FiniteNumericInput

router = APIRouter()

# رموز تعذّر المحرّك ⇒ فشل مُغلَق (لا حساب ET0 محلّيّ بديل).
_ENGINE_DOWN_CODES = (502, 503, 504)


async def _engine_et0(
    *, t_min_c: float, t_max_c: float, lat_deg: float, elevation_m: float, day_of_year: int
) -> tuple[float, str]:
    """ET0 المرجعيّ (temp-only ⇒ Hargreaves) من منتج محرّك الطقس — المصدر الوحيد.

    تعذّر المحرّك/نقص ⇒ HTTPException(503) fail-closed (لا نواة ET0 محلّيّة).
    """
    try:
        prod = await get_et0_product(
            t_max_c=t_max_c,
            t_min_c=t_min_c,
            lat_deg=lat_deg,
            elevation_m=elevation_m,
            day_of_year=day_of_year,
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503,
                detail="weather-engine ET0 unavailable — fail-closed (no local ET0 fallback)",
            ) from exc
        raise
    et0 = prod.get("et0_mm")
    if et0 is None:
        raise et0_unavailable_http_exception(prod)
    return float(et0), str(prod.get("method") or "weather-engine")


# ─── Water Twin: مسار رطوبة التربة الأماميّ (ماذا لو أخّرتُ/خفّضتُ الريّ؟) ───────
# نماذج الطلب مُعرَّفة محليّاً (لا تحتاج _rebuild_pydantic_models) — إضافة لراوتر
# مُفكَّك قائم (يبقى حارس التفكيك أخضر؛ لا توسيع main.py).
class _WaterTwinDay(FiniteNumericInput):
    """خطّة يوم: ETc المحتمَل + مطر فعّال + ريّ مُطبَّق (مم، غير سالبة)."""

    etc_mm: FiniteNumber = Field(..., ge=0)
    rain_mm: FiniteNumber = Field(default=0.0, ge=0)
    irrigation_mm: FiniteNumber = Field(default=0.0, ge=0)
    wetting_before_et: StrictBool = False


class WaterTwinRequest(FiniteNumericInput):
    """طلب محاكاة Water Twin: حالة التربة + جدول الأساس + تحويل البديل.

    البديل إمّا تحويل على جدول الأساس (تأجيل/تحجيم الريّ) أو جدول صريح (``explicit``).
    حالة التربة (TAW/RAW/النضوب الابتدائيّ) تأتي من دفتر المياه اليوميّ (v98) أو تُمرَّر صراحةً.
    """

    taw_mm: FiniteNumber = Field(..., gt=0, description="إجماليّ الماء المتاح في منطقة الجذور")
    raw_mm: FiniteNumber = Field(..., gt=0, description="الماء المتاح بسهولة (= p·TAW)")
    initial_depletion_mm: FiniteNumber = Field(default=0.0, ge=0)
    days: list[_WaterTwinDay] = Field(..., min_length=1, description="جدول الأساس اليوميّ")
    scenario_kind: Literal["delay", "scale", "explicit"] = "delay"
    delay_days: FiniteInteger = Field(default=0, ge=0, description="أيّام تأجيل الريّ (kind=delay)")
    scale_factor: FiniteNumber = Field(default=1.0, ge=0, description="معامل عمق الريّ (kind=scale)")
    scenario_days: list[_WaterTwinDay] | None = Field(
        default=None, description="جدول البديل الصريح (kind=explicit)"
    )


class EconomicScenarioInputs(BaseModel):
    """Every quantity/price pair is optional at the schema level and required by the core.

    Optional here so a partial scenario reaches the core and is reported ``not_evaluated``
    with its gaps named, rather than being rejected as a malformed request — the caller
    learns which inputs are missing instead of only that something was.
    """

    expected_yield_t_ha: float | None = Field(default=None, ge=0)
    crop_price_per_t: float | None = Field(default=None, ge=0)
    irrigation_m3_ha: float | None = Field(default=None, ge=0)
    water_price_per_m3: float | None = Field(default=None, ge=0)
    energy_kwh_ha: float | None = Field(default=None, ge=0)
    energy_price_per_kwh: float | None = Field(default=None, ge=0)
    fertilizer_kg_ha: float | None = Field(default=None, ge=0)
    fertilizer_price_per_kg: float | None = Field(default=None, ge=0)


class EconomicAlternativeInputs(EconomicScenarioInputs):
    scenario_id: str | None = Field(default=None, min_length=1, max_length=128)


class EconomicScenarioRequest(BaseModel):
    currency: str = Field(..., min_length=3, max_length=12)
    baseline: EconomicScenarioInputs
    alternatives: list[EconomicAlternativeInputs] = Field(..., min_length=1, max_length=20)


@router.post("/api/v1/scenario/economics")
def scenario_economics(
    req: EconomicScenarioRequest,
    user: UserSchema = Depends(get_current_user),
):
    """مقارنة سيناريوهات اقتصاديّة صريحة — نقيّة للقراءة فقط، fail-closed على النقص.

    كلّ الأسعار والكمّيّات يمرّرها المستدعي؛ لا يُخترَع سعر ولا غلّة ولا تكلفة. سيناريو ناقص
    يعود `not_evaluated` بأسماء مدخلاته الغائبة **ولا يُصنَّف** مقابل سيناريو مكتمل — لأنّ
    غياب بند تكلفة كان سيجعله يبدو أفضل لمجرّد أنّه لم يُصرَّح به.
    """
    try:
        return compare_economic_scenarios(
            baseline=req.baseline.model_dump(),
            alternatives=[item.model_dump() for item in req.alternatives],
            currency=req.currency,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/v1/scenario/water-twin")
def scenario_water_twin(
    req: WaterTwinRequest,
    user: UserSchema = Depends(get_current_user),
):
    """توأم المياه: يحاكي مسار نضوب الجذور لجدولَي ريّ ويقارن أيّام الإجهاد/استهلاك الماء.

    حساب FAO-56 فيزيائيّ offline (لا غلّة مُلفّقة). مدخل غير صالح (TAW/RAW/قيم سالبة) ⇒ 422.
    """
    try:
        baseline = [
            DayPlan(d.etc_mm, d.rain_mm, d.irrigation_mm, d.wetting_before_et) for d in req.days
        ]
        if req.scenario_kind == "delay":
            scenario = delay_irrigation(baseline, req.delay_days)
        elif req.scenario_kind == "scale":
            scenario = scale_irrigation(baseline, req.scale_factor)
        else:
            if not req.scenario_days:
                raise HTTPException(422, detail="scenario_days مطلوب عندما scenario_kind=explicit.")
            scenario = [
                DayPlan(d.etc_mm, d.rain_mm, d.irrigation_mm, d.wetting_before_et)
                for d in req.scenario_days
            ]
        return compare_scenarios(
            req.taw_mm, req.raw_mm, req.initial_depletion_mm, baseline, scenario
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e


@router.post("/api/v1/scenario/temperature")
async def scenario_temperature(
    req: WhatIfTempRequest,
    user: UserSchema = Depends(get_current_user),
):
    """ماذا لو تغيّرت الحرارة؟ أثر فيزيائي على ET0 والاحتياج المائي.

    WS-C.1b Zero-Legacy: ET0 للأساس وللحرارة المُزاحة محقونان من محرّك الطقس (المصدر
    الوحيد؛ temp-only ⇒ Hargreaves). تعذّر المحرّك ⇒ 503 fail-closed (لا نواة محلّيّة).
    """
    day_of_year, day_of_year_source = resolve_day_of_year(req.day_of_year)
    latitude, latitude_source = resolve_latitude(req.latitude_deg)
    w = _WInput(
        t_min_c=req.t_min_c,
        t_max_c=req.t_max_c,
        latitude_deg=latitude,
        elevation_m=req.elevation_m,
        day_of_year=day_of_year,
    )
    base_et0, method = await _engine_et0(
        t_min_c=req.t_min_c,
        t_max_c=req.t_max_c,
        lat_deg=latitude,
        elevation_m=req.elevation_m,
        day_of_year=day_of_year,
    )
    scen_et0, _ = await _engine_et0(
        t_min_c=req.t_min_c + req.temp_shift_c,
        t_max_c=req.t_max_c + req.temp_shift_c,
        lat_deg=latitude,
        elevation_m=req.elevation_m,
        day_of_year=day_of_year,
    )
    out = whatif_temperature_shift(
        w,
        req.crop,
        req.stage,
        req.temp_shift_c,
        rain_mm=req.rain_mm,
        base_et0_mm=base_et0,
        scen_et0_mm=scen_et0,
        et0_method=method,
    )
    return {
        **out,
        "day_of_year": day_of_year,
        "day_of_year_source": day_of_year_source,
        "latitude_source": latitude_source,
    }


@router.post("/api/v1/scenario/planting-date")
async def scenario_planting_date(
    req: WhatIfPlantingRequest,
    user: UserSchema = Depends(get_current_user),
):
    """ماذا لو غيّرتُ تاريخ الزراعة؟ أثر على تراكم GDD وبلوغ المراحل.

    WS-C.1c Zero-Legacy: نواة GDD تُحسب في محرّك الطقس وفق سياسة المحصول؛ لا
    ``track_gdd`` محلّيّ. تعذّر المحرّك ⇒ 503 fail-closed. سياسة المراحل تبقى في المنصّة.
    """
    crop = resolve_crop_id(req.crop) or req.crop
    params = GDD_CROP_PARAMS.get(crop)
    if params is None:
        raise HTTPException(
            status_code=422,
            detail=f"محصول غير معروف لـGDD: {req.crop}. المتاح: {list(GDD_CROP_PARAMS)}",
        )
    t_base = params["t_base"]
    t_upper = params["t_upper"]

    if any(
        not valid_temperature_pair(day.get("t_min_c"), day.get("t_max_c"))
        for day in (*req.temps_baseline, *req.temps_scenario)
    ):
        raise HTTPException(status_code=422, detail={"reason": "invalid_daily_temperature"})

    async def _cumulative(temps: list[dict]) -> float:
        try:
            engine = await get_gdd_product(
                daily_t_min=[t["t_min_c"] for t in temps],
                daily_t_max=[t["t_max_c"] for t in temps],
                base_c=t_base,
                upper_cutoff_c=t_upper,
                method=tracking_method(crop),
            )
        except HTTPException as exc:
            if exc.status_code in (502, 503, 504):
                raise HTTPException(
                    status_code=503,
                    detail="weather-engine GDD unavailable — fail-closed (no local GDD fallback)",
                ) from exc
            raise
        cum = complete_gdd_total(engine, len(temps), require_series=True)
        if cum is None:
            raise HTTPException(
                status_code=422,
                detail={"reason": "gdd_insufficient", "limitations": engine.get("limitations")},
            )
        return cum

    base_cum = await _cumulative(req.temps_baseline)
    scen_cum = await _cumulative(req.temps_scenario)
    base = stage_result_from_cumulative(crop, base_cum, len(req.temps_baseline))
    scen = stage_result_from_cumulative(crop, scen_cum, len(req.temps_scenario))
    return {
        **whatif_planting_date(crop, base, scen),
        "stage_kind": "thermal_landmark",
    }


@router.post("/api/v1/scenario/rainfall")
async def scenario_rainfall(
    req: WhatIfRainRequest,
    user: UserSchema = Depends(get_current_user),
):
    """ماذا لو تغيّر المطر الموسمي؟ أثر على صافي الريّ المطلوب.

    WS-C.1b Zero-Legacy: ET0 واحد محقون من محرّك الطقس (نفس الطقس للأساس والبديل) —
    تعذّر المحرّك ⇒ 503 fail-closed (لا نواة ET0 محلّيّة).
    """
    day_of_year, day_of_year_source = resolve_day_of_year(req.day_of_year)
    latitude, latitude_source = resolve_latitude(req.latitude_deg)
    w = _WInput(
        t_min_c=req.t_min_c,
        t_max_c=req.t_max_c,
        latitude_deg=latitude,
        elevation_m=req.elevation_m,
        day_of_year=day_of_year,
    )
    et0_mm, method = await _engine_et0(
        t_min_c=req.t_min_c,
        t_max_c=req.t_max_c,
        lat_deg=latitude,
        elevation_m=req.elevation_m,
        day_of_year=day_of_year,
    )
    out = whatif_rainfall_change(
        w,
        req.crop,
        req.stage,
        req.rain_baseline_mm,
        req.rain_scenario_mm,
        et0_mm=et0_mm,
        et0_method=method,
    )
    return {
        **out,
        "day_of_year": day_of_year,
        "day_of_year_source": day_of_year_source,
        "latitude_source": latitude_source,
    }
