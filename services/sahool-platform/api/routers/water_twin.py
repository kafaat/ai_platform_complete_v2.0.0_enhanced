"""api/routers/water_twin.py — توأم المياه مُغذّى بدفتر المياه (المرحلة الثانية)

يُكمِّل نقطة ``/api/v1/scenario/water-twin`` النقيّة (المرحلة الأولى) بنقطة **field-scoped**
تستثمر **دفتر المياه اليوميّ v98**: تقرأ أحدث صفوف الدفتر للحقل (RLS) فتشتقّ منها الحالة
الابتدائيّة (النضوب) وتقدير ETc اليوميّ، ثمّ تحاكي «ماذا لو أخّرت/خفّضت الريّ؟» للأفق الأماميّ.

صدق منهجيّ صارم:
  - الاشتقاق من الدفتر فقط (``api/water_twin_seed.py`` النقيّ) — **لا اختراع أرقام**؛ غياب
    مصدر الاشتقاق ⇒ **422 صادق** يطلب مدخلاً صريحاً (لا حالة مُلفّقة).
  - **TAW/RAW** يُمرَّران صراحةً (إقرار زراعيّ)، أو **يُشتقّان ديناميكيّاً من عمق الجذور Zr**
    (محصول الحقل + عمره + قوام التربة) عبر دوالّ ``core/engines/fao56.py`` النقيّة: غياب
    بطاقة المحصول ⇒ **422 صادق** يطلب ``taw_mm`` صريحاً (لا تخمين). المصدر مُعلَن (``taw_source``).
  - **مصدر كلّ قيمة مُعلَن** في الردّ (``seed.*_source`` · ``taw_source``) للتدقيق.
  - الفيزياء كلّها في المحرّك النقيّ ``api/water_twin.py`` + ``core/engines/fao56.py`` (FAO-56) —
    هذا الموجِّه تنسيق فقط (لا يكرّر صيغة).
  - معزول بالمستأجِر (RLS، FIELD_VIEW)؛ حقل خارج المستأجِر ⇒ 404.

نمط الاستيراد من ``api.main`` يطابق ``routers/water_ledger.py``: التبعيّات تبقى في ``main``
ويستوردها هذا الموجِّه، و``api.main`` يستورده في نهايته فقط (يُحلّ الاستيراد الدائريّ).
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from typing import Literal

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from core.engines.fao56 import (
    canonical_texture,
    root_depth_for_crop,
    taw_from_root_depth,
    theta_fc_wp_for_texture,
)
from core.field_twin import water_twin_crop_context
from core.season_phenology import crop_kc_profile, resolve_crop_id
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import Field, StrictBool

from api import field_context, platform_runtime
from api.device_registry import get_device_type
from api.irrigation_state_guard import current_ledger_row
from api.platform_runtime import (
    _assert_field_in_tenant,
    _db_unavailable,
    require_permission,
    tenant_connection,
)
from api.water_ledger_compute import LEDGER_SELECT_COLS, last_entry_day, row_to_ledger_entry
from api.water_twin import DayPlan, compare_scenarios, delay_irrigation, scale_irrigation
from api.water_twin_seed import (
    join_sensor_with_ledger_seed,
    seed_daily_etc,
    seed_initial_depletion,
    sensor_depletion_mm,
)
from shared.agronomy.numeric_validation import FiniteInteger, FiniteNumber, FiniteNumericInput

logger = logging.getLogger(__name__)

router = APIRouter()


class FieldWaterTwinRequest(FiniteNumericInput):
    """طلب محاكاة توأم المياه لحقل، مُغذّى بالدفتر.

    ``taw_mm``/``raw_mm`` **اختياريّان**: إن غابا يُشتقّان ديناميكيّاً من عمق الجذور Zr
    (محصول الحقل + عمره + ``texture``) عبر دوالّ FAO-56 النقيّة؛ وإن تعذّر بناء بطاقة المحصول
    ⇒ 422 يطلب ``taw_mm`` صريحاً. ``initial_depletion_mm`` و``daily_etc_mm`` اختياريّان:
    إن غابا يُشتقّان من الدفتر؛ وإن تعذّر ⇒ 422 صادق.
    """

    taw_mm: FiniteNumber | None = Field(
        default=None, gt=0, description="إجماليّ الماء المتاح بمنطقة الجذور (وإلّا يُشتقّ من Zr)"
    )
    raw_mm: FiniteNumber | None = Field(
        default=None, gt=0, description="الماء المتاح بسهولة = p·TAW (وإلّا = taw·raw_fraction)"
    )
    texture: str = Field(default="loam", description="قوام التربة (لاشتقاق θFC/θWP — Table 19)")
    zr_min: FiniteNumber = Field(
        default=0.10, gt=0, description="أدنى عمق جذور Zr_min (m) عند الزراعة"
    )
    zr_max: FiniteNumber = Field(
        default=1.0, gt=0, description="أقصى عمق جذور Zr_max (m) عند النضج"
    )
    raw_fraction: FiniteNumber = Field(
        default=0.5, gt=0, le=1, description="نسبة الاستنزاف المسموح p (RAW = p·TAW)"
    )
    horizon_days: FiniteInteger = Field(default=7, ge=1, le=60, description="أفق المحاكاة الأماميّ")
    baseline_irrigation_mm: FiniteNumber = Field(
        default=0.0, ge=0, description="الريّ اليوميّ المخطّط (سيناريو الأساس)"
    )
    daily_rain_mm: FiniteNumber = Field(default=0.0, ge=0, description="مطر فعّال يوميّ متوقَّع")
    daily_etc_mm: FiniteNumber | None = Field(
        default=None, ge=0, description="ETc يوميّ صريح (وإلّا متوسّط الدفتر الأخير)"
    )
    initial_depletion_mm: FiniteNumber | None = Field(
        default=None, ge=0, description="نضوب ابتدائيّ صريح (وإلّا من أحدث صفّ دفتر)"
    )
    recent_days_window: FiniteInteger = Field(
        default=7, ge=1, le=60, description="عدد صفوف الدفتر الأخيرة لتقدير ETc"
    )
    wetting_before_et: StrictBool = False
    scenario_kind: Literal["delay", "scale"] = "scale"
    delay_days: FiniteInteger = Field(default=0, ge=0)
    scale_factor: FiniteNumber = Field(default=0.8, ge=0)


def resolve_taw_raw(
    req: FieldWaterTwinRequest,
    crop: str | None,
    days_after_planting: float | None,
) -> tuple[float, float, dict]:
    """يحسم (TAW، RAW، بيانات المصدر) — صريحاً من الطلب أو ديناميكيّاً من عمق الجذور Zr.

    إن مُرِّر ``taw_mm`` ⇒ يُستخدَم كما هو (RAW = ``raw_mm`` أو ``taw·raw_fraction``) ومصدره
    ``"request"`` (السلوك القائم تماماً — لا انحدار). وإلّا يُشتقّ من Zr عبر دوالّ FAO-56 النقيّة:

        profile = crop_kc_profile(resolve_crop_id(crop))
        Zr      = root_depth_for_crop(profile, DAP, zr_min, zr_max)   # FAO-56 §8 نموّ خطّيّ
        TAW     = taw_from_root_depth(Zr, texture)                    # FAO-56 Eq.82
        RAW     = TAW · raw_fraction (p)

    صدق: تعذّر بناء البطاقة (محصول مجهول) أو غياب العمر ⇒ ``ValueError`` (يُترجَم 422 يطلب
    ``taw_mm`` صريحاً — لا تخمين). Zr/θ تقديريّة تحتاج معايرة (موروث من docstrings المحرّك).
    """
    if req.taw_mm is not None:
        taw = req.taw_mm
        raw = req.raw_mm if req.raw_mm is not None else taw * req.raw_fraction
        return taw, raw, {"taw_source": "request", "root_depth_m": None, "notes": []}

    profile = crop_kc_profile(resolve_crop_id(crop))
    if profile is None:
        raise ValueError(
            f"تعذّر بناء بطاقة المحصول (المحصول: {crop or '—'}) لاشتقاق TAW من عمق الجذور — "
            "مرّر taw_mm صراحةً (لا تخمين)."
        )
    if days_after_planting is None:
        raise ValueError(
            "عمر المحصول مفقود (لا تاريخ زراعة للحقل) لاشتقاق TAW من عمق الجذور — مرّر taw_mm صراحةً."
        )
    if canonical_texture(req.texture) is None:
        raise ValueError("قوام التربة غير معروف — مرّر texture معتمداً أو taw_mm صراحةً.")
    zr = root_depth_for_crop(profile, days_after_planting, req.zr_min, req.zr_max)
    taw = taw_from_root_depth(zr, req.texture)
    if taw <= 0.0:
        raise ValueError(
            "TAW المُشتقّ من Zr = 0 (θFC≈θWP أو Zr=0) — مرّر taw_mm صراحةً أو راجِع قوام التربة."
        )
    raw = req.raw_mm if req.raw_mm is not None else taw * req.raw_fraction
    return (
        taw,
        raw,
        {
            "taw_source": "dynamic_zr",
            "root_depth_m": round(zr, 3),
            "notes": [
                "TAW مُشتقّ من عمق الجذور Zr (FAO-56 §8 + Eq.82): "
                "Zr/θFC/θWP تقديريّة نوعيّة تحتاج معايرة محلّيّة (لا قياسات موقعيّة).",
                *(
                    []
                    if "texture" in req.model_fields_set
                    else ["قوام loam افتراضيّ (لا قياس موقعيّ)."]
                ),
            ],
        },
    )


def _join_sensor(
    sensor_reading,
    init_dr: float | None,
    dr_source: str,
    taw_mm: float,
    taw_meta: dict,
    req: FieldWaterTwinRequest,
) -> dict:
    """يحوّل القراءةَ بوحدتها المُعلَنة ويقارنها بالبذرة — بلا سلطةٍ على الدفتر أو الطلب.

    θFC من قوام الطلب (Table 19، تقديريّ ومُعلَن كذلك في ``taw_notes``)، وZr من اشتقاق
    TAW الديناميكيّ إن وُجد؛ غيابُهما يُعلَن قيداً ولا يُخمَّن.
    """
    sensor_payload = None
    sensor_dep: float | None = None
    sensor_limit: str | None = None
    age_s: float | None = None
    if sensor_reading is not None:
        theta_fc, _ = theta_fc_wp_for_texture(req.texture)
        sensor_dep, sensor_limit = sensor_depletion_mm(
            value_pct=sensor_reading.value_pct,
            unit_kind=sensor_reading.unit_kind,
            taw_mm=taw_mm,
            root_depth_m=taw_meta.get("root_depth_m"),
            theta_fc=theta_fc,
        )
        recorded = sensor_reading.recorded_at
        now = datetime.now(UTC)
        if recorded.tzinfo is None:
            recorded = recorded.replace(tzinfo=UTC)
        age_s = (now - recorded).total_seconds()
        sensor_payload = sensor_reading.as_dict()
    device_type = get_device_type("soil_moisture_sensor")
    return join_sensor_with_ledger_seed(
        ledger_depletion_mm=init_dr,
        ledger_source=dr_source,
        sensor=sensor_payload,
        sensor_depletion=sensor_dep,
        sensor_limitation=sensor_limit,
        sensor_age_s=age_s,
        max_reading_age_s=None if device_type is None else device_type.get("max_reading_age_s"),
        taw_mm=taw_mm,
    )


@router.post("/api/v1/fields/{field_id}/water-twin")
async def field_water_twin(
    req: FieldWaterTwinRequest,
    field_id: str = Path(..., description="معرّف الحقل لمحاكاة توأم مياهه"),
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """يحاكي توأم مياه الحقل مُغذّى بأحدث صفوف دفتره (RLS) — «ماذا لو أخّرت/خفّضت الريّ؟».

    يحسم TAW/RAW (صريحاً أو ديناميكيّاً من عمق الجذور Zr بمحصول الحقل وعمره)، يشتقّ النضوب
    الابتدائيّ + ETc من الدفتر (أو من تجاوزات الطلب الصريحة)، يبني جدول الأساس للأفق، يطبّق
    البديل (تأجيل/تحجيم)، ويقارن (أيّام إجهاد/استهلاك ماء). صدق: تعذّر اشتقاق TAW (بطاقة مفقودة
    ولا taw_mm) ⇒ 422 يطلب taw_mm صريحاً؛ تعذّر اشتقاق الحالة (لا دفتر ولا تجاوز) ⇒ 422؛ حقل
    خارج المستأجِر ⇒ 404؛ تعذّر القاعدة ⇒ 503.
    """
    # اقرأ أحدث صفوف الدفتر (DESC) + محصول/تاريخ زراعة الحقل (لاشتقاق Zr عند غياب taw_mm).
    recent: list[dict] = []
    crop_name: str | None = None
    planting_date = None
    sensor_reading = None
    season_id: str | None = None
    season_context_source = "not_loaded"
    season_context_limitations: list[str] = []
    if platform_runtime._DB_POOL is not None:
        try:
            async with tenant_connection(user) as conn:
                await _assert_field_in_tenant(conn, field_id)
                field_row = await conn.fetchrow(
                    "SELECT crop, planting_date FROM fields WHERE field_id = $1", field_id
                )
                active_season = await conn.fetchrow(
                    "SELECT season_id, crops, sowing_date FROM seasons "
                    "WHERE field_id = $1 AND status = 'active' "
                    "ORDER BY created_at DESC LIMIT 1",
                    field_id,
                )
                rows = await conn.fetch(
                    f"SELECT {LEDGER_SELECT_COLS} FROM water_ledger "
                    "WHERE field_id = $1 AND ledger_date <= $3 "
                    "AND (ledger_date < $3 OR COALESCE(depletion_mm, NULLIF(irrigation_mm, 0), NULLIF(rain_mm, 0)) IS NOT NULL) "
                    "ORDER BY ledger_date DESC LIMIT $2",
                    field_id,
                    req.recent_days_window,
                    last_entry_day(),
                )
                # SOIL-MOISTURE-UNIT-IDENTITY-01: قراءةُ الحسّاس تُقارَن بالدفتر ولا تحكمه.
                sensor_reading = await field_context._latest_soil_moisture(conn, field_id)
            recent = [row_to_ledger_entry(r) for r in rows]
            ctx = water_twin_crop_context(active_season, field_row)
            crop_name = ctx["crop"]
            planting_date = ctx["planting_date"]
            season_id = ctx["season_id"]
            season_context_source = ctx["source"]
            season_context_limitations = ctx["limitations"]
        except HTTPException:
            raise  # 404 (حقل خارج المستأجِر) يصعد كما هو
        except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
            raise _db_unavailable("قراءة دفتر المياه لتوأم المياه", e) from e

    # العمر (الأيّام بعد الزراعة) لاشتقاق Zr — None إن غاب تاريخ الزراعة.
    das: float | None = None
    if planting_date is not None:
        das = (date.today() - planting_date).days
        if das < 0:
            raise HTTPException(status_code=422, detail="تاريخ الزراعة في المستقبل (عمر سالب).")

    # حسم TAW/RAW: صريحاً (السلوك القائم) أو ديناميكيّاً من Zr — مصدره مُعلَن في الردّ.
    try:
        taw_mm, raw_mm, taw_meta = resolve_taw_raw(req, crop_name, das)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    if raw_mm > taw_mm:
        raise HTTPException(status_code=422, detail="RAW يجب أن يكون ≤ TAW.")

    # أحدثُ صفٍّ أقدم من عتبة الدفتر (72 س، irrigation_state_guard) ليس حالةً حاضرة: لا يبذر
    # النضوب (يُعامَل غير متاح) ويُعلَن قيداً — LIMIT/DESC وحدهما لا يضمنان الحداثة.
    latest_row, ledger_freshness, seed_limitations = current_ledger_row(
        recent[0] if recent else None, datetime.now(UTC)
    )
    init_dr, dr_source = seed_initial_depletion(latest_row, taw_mm, req.initial_depletion_mm)
    soil_moisture_join = _join_sensor(sensor_reading, init_dr, dr_source, taw_mm, taw_meta, req)
    if init_dr is None and soil_moisture_join["depletion_mm"] is not None:
        # لا طلبَ ولا دفتر — الحسّاسُ الطازجُ القابلُ للتحويل يهيّئ Dr بقيدٍ مُعلَن.
        init_dr, dr_source = soil_moisture_join["depletion_mm"], soil_moisture_join["source"]
    try:
        daily_etc, etc_source = seed_daily_etc(recent, req.daily_etc_mm)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    if init_dr is None:
        raise HTTPException(
            status_code=422,
            detail=(
                "تعذّر اشتقاق النضوب الابتدائيّ: لا صفّ دفتر حاضر (≤ 72 س) يحمل "
                "depletion_mm/soil_moisture_pct ولا initial_depletion_mm في الطلب ولا قراءةَ "
                "حسّاسٍ طازجةً بوحدةٍ مُعلَنة "
                f"({', '.join(seed_limitations + soil_moisture_join['limitations']) or 'لا حسّاس'}). "
                "سجّل قيد دفتر أوّلاً أو مرّر القيمة صراحةً."
            ),
        )
    if daily_etc is None:
        raise HTTPException(
            status_code=422,
            detail=(
                "تعذّر اشتقاق ETc: لا صفّ دفتر يحمل etc_mm ولا daily_etc_mm في الطلب. "
                "سجّل قيود دفتر أوّلاً أو مرّر القيمة صراحةً."
            ),
        )

    try:
        baseline = [
            DayPlan(daily_etc, req.daily_rain_mm, req.baseline_irrigation_mm, req.wetting_before_et)
            for _ in range(req.horizon_days)
        ]
        if req.scenario_kind == "delay":
            scenario = delay_irrigation(baseline, req.delay_days)
        else:
            scenario = scale_irrigation(baseline, req.scale_factor)
        result = compare_scenarios(taw_mm, raw_mm, init_dr, baseline, scenario)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    result["field_id"] = field_id
    result["season_context"] = {
        "season_id": season_id,
        "crop": crop_name,
        "source": season_context_source,
        "limitations": season_context_limitations,
        "decision_authority": "none",
    }
    result["preview_only"] = True
    result["seed"] = {
        "initial_depletion_mm": round(init_dr, 2),
        "initial_depletion_source": dr_source,
        "daily_etc_mm": round(daily_etc, 2),
        "daily_etc_source": etc_source,
        "ledger_rows_used": len(recent),
        "horizon_days": req.horizon_days,
        "ledger_age_hours": ledger_freshness["age_hours"] if ledger_freshness else None,
        "limitations": seed_limitations,
    }
    result["soil_moisture_join"] = soil_moisture_join
    result["taw_mm"] = round(taw_mm, 2)
    result["raw_mm"] = round(raw_mm, 2)
    result["taw_source"] = taw_meta["taw_source"]
    result["root_depth_m"] = taw_meta["root_depth_m"]
    if taw_meta["notes"]:
        result["taw_notes"] = taw_meta["notes"]
    return result
