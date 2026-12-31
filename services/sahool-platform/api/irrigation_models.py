"""api/irrigation_models.py — نماذج/مساعِدات الريّ التشغيليّ (صمامات + جداول).

شريحة من تفكيك ``api/main.py`` (نمط B1): النماذج (``ValveRequest`` /
``ValveStateRequest`` / ``ScheduleRequest``) والمساعِد ``_parse_time`` نُقِلت
حرفيّاً إلى هنا. self-contained: pydantic فقط للنماذج، و``datetime`` +
``fastapi.HTTPException`` لـ``_parse_time``. يستوردها ``api.routers.irrigation``.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from fastapi import HTTPException
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    field_validator,
    model_validator,
)

# منطق نقيّ (v29.5-op-2/3) مُستخرَج إلى وحدة بلا fastapi كي يُختبَر في طبقة الوحدة؛
# يُعاد تصديره هنا فيبقى api.routers.irrigation يستورده من irrigation_models كما هو.
from api.irrigation_engineering_workspace import AutomaticIrrigationIntent, ManualIrrigationIntent
from api.irrigation_logic import (  # noqa: F401  (re-export)
    plan_run_ledger_action,
    schedules_overlap,
    valve_close_volume_conflict,
)
from api.irrigation_recommendation_policy import validate_irrigation_efficiency
from shared import automatic_irrigation_run as automatic_run
from shared.agronomy.numeric_validation import FiniteInteger, FiniteNumber, FiniteNumericInput
from shared.ai.advice_audit_receipt import KeepsUndeclaredKeys
from shared.weather_input_contract import Et0WeatherInput


class ValveRequest(KeepsUndeclaredKeys):
    name: str = Field(min_length=1, max_length=120)
    field_id: str | None = None
    device_id: str | None = None
    valve_type: str = Field(default="solenoid", pattern="^(solenoid|manual|drip_header|gate)$")
    flow_rate_lpm: float | None = Field(default=None, ge=0)


class ValveStateRequest(KeepsUndeclaredKeys):
    status: str = Field(pattern="^(open|closed)$")
    # اختياريّان (v29.5-op-2): إن حملتهما الحمولة عند الإغلاق يُدوَّن حجم ماء التشغيل
    # في irrigation_runs، وإلّا NULL (لا تلفيق). إضافيّان متوافقان مع القديم.
    volume_l: float | None = Field(default=None, ge=0)
    volume_mm: float | None = Field(default=None, ge=0)


class ScheduleRequest(KeepsUndeclaredKeys):
    name: str = Field(min_length=1, max_length=120)
    field_id: str | None = None
    valve_id: str | None = None
    start_time: str  # HH:MM أو HH:MM:SS
    duration_min: int = Field(ge=1, le=1440)
    days_of_week: list[int] | None = None
    water_target_mm: float | None = Field(default=None, ge=0)
    enabled: bool = True


def _parse_time(value: str):
    """يحوّل HH:MM[:SS] إلى time؛ 400 على قيمة غير صالحة (لا 500)."""
    from datetime import time as _time

    try:
        return _time.fromisoformat(value.strip())
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(
            status_code=400, detail="start_time غير صالح — استخدم HH:MM أو HH:MM:SS"
        ) from None


class IrrigationRecommendationRequest(FiniteNumericInput, Et0WeatherInput):
    crop: str | None = None
    stage: str = "mid"  # initial|development|mid|late
    t_min_c: StrictFloat
    t_max_c: StrictFloat
    # **إلزاميّتان بلا افتراضٍ صفريّ.** عميلٌ يُغفِلهما كان يحصل على توصيةٍ محسوبةٍ على
    # «لا مطر» بلا أن يعلم — وهو الانحياز الذي يُغرِق. الحذفُ الآن ⇒ ٥٠٣ صريحة.
    rain_recent_mm: FiniteNumber | None = None
    forecast_rain_mm: FiniteNumber | None = None
    soil_moisture_pct: FiniteNumber | None = None
    # SOIL-MOISTURE-ELIGIBILITY-01: الوحدة غير المُرسَلة ⇒ ``undeclared`` (استشاريّة، لا ترفع
    # الإلحاح) — لا «ماء متاح» ضمناً. ``available_pct`` + ``accepted`` + رصدٌ حديث وحدها تحكم.
    soil_moisture_unit_kind: str | None = None  # available_pct|vwc_pct|undeclared
    soil_moisture_observed_at: datetime | None = None
    soil_moisture_quality_status: str | None = None  # accepted|uncalibrated|suspect|rejected
    kc_override: FiniteNumber | None = None  # Kc دقيق من الفينولوجيا إن توفّر
    # طقس Penman-Monteith (اختياريّ — يسقط إلى Hargreaves عند الغياب)
    solar_rad_mj_m2: StrictFloat | None = None
    rh_mean_pct: StrictFloat | None = None
    wind_2m_ms: StrictFloat | None = None
    # Absent ⇒ None: elevation goes to the engine as missing (declared degraded), latitude is
    # resolved by ``resolve_latitude`` (a declared, degraded regional assumption), never a
    # silent 2000 m / 15.5°N reported as validated.
    latitude_deg: StrictFloat | None = None
    elevation_m: StrictFloat | None = None
    # G15: لا يوم سنة افتراضيّاً ثابتاً (كان 100 = أوائل أبريل لكلّ طلب). الغياب ⇒ يُشتَقّ
    # من تاريخ الخادم الفعليّ عبر ``resolve_day_of_year`` ويُعلَن مصدره في المخرَج.
    day_of_year: StrictInt | None = None
    # ── مدخلات الملوحة (فحص مخبريّ) ──
    soil_ece: FiniteNumber | None = None  # ECe من soil_lab_tests
    soil_ec_age_days: FiniteInteger | None = None  # عُمر الفحص (للموثوقيّة)
    crop_salt_tolerance_ece: FiniteNumber | None = None  # عتبة المحصول (FAO-56 T23)
    salt_slope_pct: FiniteNumber | None = None
    # ── مدخلات الغسل (مشروطة) ──
    water_ec: FiniteNumber | None = None  # ECw ماء الريّ
    drainage: str | None = None  # fast|medium|slow
    irrigation_efficiency: FiniteNumber | None = None  # كسر (0, 1] — لا نسبة مئويّة
    # ── مدخلات الإجهاد المائيّ (استنزاف منطقة الجذور) — تقود قرار الإطلاق ──
    depletion_mm: FiniteNumber | None = None  # Dr من water_ledger عبر الحالة الكنسيّة
    taw_mm: FiniteNumber | None = None  # TAW من soil_water_params
    raw_fraction: FiniteNumber = 0.5  # p (FAO-56)
    water_stress_class: str | None = None  # normal|watch|critical (canonical)
    policy: str | None = None  # water_saving|yield_max|profit_max|sustainability|risk_averse
    water_price_per_m3: FiniteNumber | None = None  # لـ profit_max
    yield_value_per_ha: FiniteNumber | None = None  # لـ profit_max

    @field_validator("irrigation_efficiency", mode="before")
    @classmethod
    def _efficiency_is_a_fraction(cls, value):
        # 85 بدل 0.85 كانت تُعطي ≈1% من الاحتياج؛ تُرفَض برسالة تسمّي الخلط (422).
        return validate_irrigation_efficiency(value)

    def soil_moisture_inputs(self) -> dict:
        """القراءة مع هويّتها (وحدة/زمن/جودة) — تحكمها السياسة المشتركة في ``recommend_irrigation``."""
        return {
            "soil_moisture_pct": self.soil_moisture_pct,
            "soil_moisture_unit_kind": self.soil_moisture_unit_kind,
            "soil_moisture_observed_at": self.soil_moisture_observed_at,
            "soil_moisture_quality_status": self.soil_moisture_quality_status,
        }


#: The regional latitude (central Yemen) the request models used to assume silently.
ASSUMED_LATITUDE_DEG = 15.5
LATITUDE_ASSUMED = "assumed_regional_default"
LATITUDE_ASSUMED_LIMITATION = (
    "latitude_not_supplied — ET0 used an assumed regional latitude of 15.5°N: the value is "
    "degraded, not validated. Send the field latitude."
)


def resolve_latitude(latitude_deg: float | None) -> tuple[float, str]:
    """(latitude, source): the request's value, or a DECLARED regional assumption.

    ET0 cannot be computed without latitude (extraterrestrial radiation), and existing clients
    omit it, so an absent latitude is not refused; it is named and degrades the ET0 product
    (``declare_assumed_latitude``) instead of passing as a measurement.
    """
    if latitude_deg is not None:
        return float(latitude_deg), "supplied"
    return ASSUMED_LATITUDE_DEG, LATITUDE_ASSUMED


def declare_assumed_latitude(provenance: dict, latitude_source: str) -> dict:
    """ET0 provenance with the latitude source; an assumed latitude degrades its quality."""
    out = {**provenance, "latitude_source": latitude_source}
    if latitude_source == LATITUDE_ASSUMED:
        out["quality_status"] = "degraded"
        out["limitations"] = [*(provenance.get("limitations") or []), LATITUDE_ASSUMED_LIMITATION]
    return out


def resolve_day_of_year(day_of_year: int | None, today: date | None = None) -> tuple[int, str]:
    """(يوم السنة، مصدره): المُرسَل كما هو، وإلّا من التاريخ الفعليّ — لا ثابت 100."""
    if day_of_year is not None:
        return day_of_year, "supplied"
    return (today or date.today()).timetuple().tm_yday, "server_date"


# A rainfed season gets a water-need estimate, never a refill schedule: supplemental
# irrigation needs a confirmed water source and delivery method first.
RAINFED_WATER_ASSESSMENT = {
    "should_irrigate": None,
    "trigger_reason": "rainfed_water_assessment",
    "target_refill_mm": None,
    "advisory_range_mm": None,
    "timing_ar": "متابعة رطوبة التربة والمطر.",
    "rationale_ar": "تقدير احتياج حقل مطري. يتطلب الري التكميلي تأكيد مصدر الماء ووسيلة إيصاله.",
}


class FieldIrrigationRequest(FiniteNumericInput, Et0WeatherInput):
    """المسار الأساسيّ: الطقس يُجلَب آليّاً من محرّك الطقس (WS-D.2c). الحرارة اختياريّة
    كتجاوز يدويّ فقط — لا كمسار أساسيّ. الاستنزاف/TAW/التربة تُقرأ آليّاً من حالة الحقل."""

    # تجاوز يدويّ اختياريّ (ليس المسار الأساسيّ) — None ⇒ جلب تلقائيّ من المحرّك.
    t_min_c: StrictFloat | None = None
    t_max_c: StrictFloat | None = None
    solar_rad_mj_m2: StrictFloat | None = None
    rh_mean_pct: StrictFloat | None = None
    wind_2m_ms: StrictFloat | None = None
    day_of_year: StrictInt | None = None
    root_depth_m: FiniteNumber | None = None  # عمق الجذور (لاشتقاق TAW)؛ None ⇒ افتراضيّ موسوم
    policy: str | None = None  # سياسة الريّ (water_saving افتراضاً)
    water_price_per_m3: FiniteNumber | None = None
    # مطرُ التجاوز اليدويّ — يُقرأ **فقط** مع تجاوز الحرارة. المسارُ الأساسيّ يجلبه من
    # المحرّك، وغيابُه في التجاوز ⇒ ``dependency_unavailable`` لا صفر.
    rain_recent_mm: FiniteNumber | None = None
    forecast_rain_mm: FiniteNumber | None = None
    # WS-D.2d: تقديم صريح للمرشَّح إلى خدمة القرار (لا تلقائيّ — احترام حوكمة الموافقة).
    submit_to_decision: bool = False
    yield_value_per_ha: FiniteNumber | None = None
    manual_execution: ManualIrrigationIntent | None = None
    # ADR-0060: a season and a window; every number of the run comes from records.
    automatic_execution: AutomaticIrrigationIntent | None = None

    def execution_intent(self) -> ManualIrrigationIntent | AutomaticIrrigationIntent | None:
        """The one run this request declares, if any. An automatic one only while its flag is on."""
        if self.automatic_execution is None:
            return self.manual_execution
        if not automatic_run.automatic_runs_enabled():
            raise HTTPException(status_code=409, detail=automatic_run.DISABLED)
        if self.manual_execution is not None:
            raise HTTPException(status_code=422, detail="manual_and_automatic_execution_together")
        return self.automatic_execution

    def has_manual_evidence_overrides(self) -> bool:
        return any(
            getattr(self, key) is not None
            for key in (
                "t_min_c",
                "t_max_c",
                "root_depth_m",
                "rain_recent_mm",
                "forecast_rain_mm",
                "solar_rad_mj_m2",
                "rh_mean_pct",
                "wind_2m_ms",
                "day_of_year",
            )
        )

    def manual_weather_override(self) -> dict | None:
        """لقطة طقس التجاوز اليدويّ بشكل لقطة المحرّك — أو ``None`` (المسار الأساسيّ: جلب آليّ).

        التجاوز يُفعَّل بالحرارتين معاً فقط. ويحمل مطرَه أيضاً: وإلّا كان «تجاوزُ حرارة»
        يُسقِط المطرَ ضمناً إلى صفر — فيصير المسارُ الاحتياطيّ أكثرَ إذناً بالريّ من
        الأساسيّ، وهو عكسُ ما يُنتظَر من تجاوزٍ يدويّ. ``day_of_year`` يبقى كما أُرسِل
        (``None`` ⇒ يُشتقّ لاحقاً عبر ``resolve_day_of_year`` بمصدرٍ مُعلَن، G15).
        """
        if self.t_min_c is None or self.t_max_c is None:
            return None
        return {
            "t_min_c": self.t_min_c,
            "t_max_c": self.t_max_c,
            "solar_rad_mj_m2": self.solar_rad_mj_m2,
            "rh_mean_pct": self.rh_mean_pct,
            "wind_2m_ms": self.wind_2m_ms,
            "day_of_year": self.day_of_year,
            "rain_recent_mm": self.rain_recent_mm,
            "forecast_rain_mm": self.forecast_rain_mm,
            "valid_time": None,
            "source": "manual_override",
        }


class HeldWaterStatement(BaseModel):
    """What a person found out about a dispatched opening nobody could settle (ADR-0058, §12)."""

    model_config = ConfigDict(extra="forbid")

    execution_plan_id: str = Field(min_length=1, max_length=200)
    #: Whoever states it has looked: a valve that may still be open is not settled with a figure.
    valve_checked_closed: StrictBool
    opened: StrictBool
    used_m3: Decimal | None = Field(default=None, ge=0, le=1_000_000, allow_inf_nan=False)
    #: ``meter``: the difference of two readings. ``estimate``: never less than what is held.
    basis: Literal["meter", "estimate"] | None = None
    note: str = Field(min_length=10, max_length=1000)

    @model_validator(mode="after")
    def _the_figure_belongs_to_an_opening(self) -> HeldWaterStatement:
        if self.opened != (self.used_m3 is not None) or self.opened != (self.basis is not None):
            raise ValueError("used_m3 and basis are stated when the valve opened, and only then")
        if not self.valve_checked_closed:
            raise ValueError("the valve must have been checked and be closed")
        if len(self.note.strip()) < 10 or "\x00" in self.note + self.execution_plan_id:
            raise ValueError("note must say what was found")
        return self


class ReconcileIrrigationRunRequest(BaseModel):
    """Reconcile a persisted run from its records, or held water from a person's statement."""

    run_id: str | None = Field(default=None, min_length=36, max_length=36)
    held_water: HeldWaterStatement | None = None
    expected_field_id: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def _one_of_the_two(self) -> ReconcileIrrigationRunRequest:
        if (self.run_id is None) == (self.held_water is None):
            raise ValueError("send run_id or held_water, not both")
        if self.expected_field_id is not None and (
            not self.expected_field_id.strip() or self.held_water is not None
        ):
            raise ValueError("expected_field_id requires a measured run and a non-blank field")
        return self
