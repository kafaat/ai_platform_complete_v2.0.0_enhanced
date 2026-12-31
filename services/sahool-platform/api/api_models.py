"""api/api_models.py — نماذج request/response المنقولة من main.py (تفكيك — سلوك محفوظ).

نُقِلت تعريفات Pydantic (BaseModel) من main.py حرفيّاً بلا تغيير سلوك،
وتُعاد استيرادها في main.py كي يبقى `main.<Model>` يَحُلّ كما كان.
الترتيب النسبيّ محفوظ (النماذج المتداخلة تسبق مستهلِكيها).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from core.authorization import Permission, has_permission
from core.irrigation_water_analysis import WaterSourceType
from core.variety_suitability import PlantingScenario
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    WrapValidator,
    field_validator,
    model_validator,
)

from shared.agronomy.numeric_validation import FiniteNumber, FiniteNumericInput
from shared.ai import advice_audit_receipt as advice_receipt
from shared.ai.advice_audit_receipt import KeepsUndeclaredKeys
from shared.ai.structured_advisory import MAX_ADVICE_EVIDENCE_IDS
from shared.farm_clock import farm_zone
from shared.refused_request import refused_request  # noqa: F401 -- registered in main
from shared.security.specialty_authority import same_actor


async def refuse_unbound_advice(
    body: KeepsUndeclaredKeys | dict,
    *,
    unless: bool = False,
    room: advice_receipt.ScanRoom | None = None,
) -> None:
    """422 for a body that cites advice, on a write that cannot keep a verified receipt.

    ``unless`` is true for a request that stops, closes, cancels or rejects, which must never
    depend on this check, and for a preview that writes nothing. ``room`` is what is left of a
    batch's bound.
    """
    if unless:
        return
    try:
        await advice_receipt.refuse_unbound_advice(body, room=room)
    except advice_receipt.AdviceReceiptRefused as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc


class LoginRequest(BaseModel):
    user_id: str
    tenant_id: str
    role: str = "agronomist"
    name_ar: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: dict


class RecommendationRequest(BaseModel):
    tenant_id: str
    farm_id: str = ""
    field_id: str
    crop: str
    # Legacy clients may send a certificate. The server always computes its own.
    validation: dict = Field(default_factory=dict)
    current_indicators: dict = Field(default_factory=dict)
    district_id: str | None = None


class ObservationRequest(BaseModel):
    tenant_id: str
    farm_id: str | None = None
    field_id: str | None = None
    observable_id: str
    value: float
    unit: str = ""
    source: str = "manual"  # manual/sensor/lab/satellite
    confidence: str = "medium"
    measured_at: str  # ISO datetime
    method: str | None = None


class SyncBatchRequest(BaseModel):
    """دفعة عمليات من العميل offline-first.

    tenant_id is accepted only as a deprecated legacy echo. The authoritative
    tenant is always derived from the authenticated JWT/session.
    """

    tenant_id: str | None = None
    operations: list[dict]


class ActivityCreateRequest(BaseModel):
    """طلب تسجيل عمليّة زراعيّة لحقل (نوع/عنوان/تفاصيل/تواريخ/موسم اختياريّ)."""

    activity_type: str
    title_ar: str | None = Field(default=None, max_length=200)
    details: dict = Field(default_factory=dict)
    scheduled_for: str | None = None
    performed_on: str | None = None
    season_id: str | None = None


class ActivitySummary(BaseModel):
    activity_id: str
    field_id: str
    season_id: str | None = None
    activity_type: str
    title_ar: str | None = None
    details: dict
    scheduled_for: str | None = None
    performed_on: str | None = None
    status: str
    created_at: str | None = None


class SatelliteSource(BaseModel):
    asset_id: str
    scene_id: str
    acquisition_date: str
    index_name: str
    satellite: str | None = None
    algorithm_version: str | None = None
    geometry_revision: int | None = None


class TerrainSource(BaseModel):
    source_key: str
    kind: Literal["dem_product", "field_record"]
    product_id: str | None = None
    dem_version: str | None = None
    geometry_hash: str | None = None
    generated_at: str | None = None
    cell_size_m: float | None = None
    algorithm_version: str | None = None
    summaries: dict[str, dict[str, float]] = Field(default_factory=dict)
    elevation_m: float | None = None
    slope_pct: float | None = None
    aspect: str | None = None


class TaskSummary(BaseModel):
    terrain_sources: list[TerrainSource] = Field(default_factory=list)
    satellite_sources: list[SatelliteSource] = Field(default_factory=list)
    task_id: str
    field_id: str
    task_type: str
    priority: int = 3
    status: str
    recommended_date: str | None = None
    estimated_duration_min: int | None = None
    estimated_cost_usd: float | None = None
    source_scouting_pin_id: str | None = None
    actual_cost_usd: float | None = None
    assigned_to: str | None = None
    notes: str | None = None
    photo_url: str | None = None
    completed_at: str | None = None
    created_at: str | None = None
    # G3 (F-D09): جواب الإغلاق يقول هل سُجِّلت نتيجة (None خارج الإغلاق). الإغلاق الإداريّ
    # بلا نتيجة صريحة ودليلها ⇒ False مع السبب — لا يُقرأ تحقّقاً زراعيّاً.
    outcome_recorded: bool | None = None
    outcome_reason: str | None = None


class TaskListResponse(BaseModel):
    """غلاف {tasks:[...]} — يطابق عقد الواجهة (useTasks يقرأ data.tasks).

    حقول الترقيم اختياريّة (مغلّف F5-06): تُملأ فقط عند تمرير ``?limit`` وإلّا تبقى None،
    فيبقى العقد متوافقاً للخلف تماماً (المستهلكون القدامى يتجاهلون الحقول الإضافيّة).
    ``next_cursor`` = الإزاحة التالية كنصّ، أو None عند بلوغ النهاية.
    """

    tasks: list[TaskSummary]
    irrigation_observations: list[dict] | None = None
    total: int | None = None
    limit: int | None = None
    next_cursor: str | None = None
    # Counts per status over the whole (field/type-scoped) list; set only when paginated.
    status_counts: dict[str, int] | None = None


# Task status rules live in shared/field_task_rules.py (DATA-01): the platform and the
# table's owner, field-management-service, apply the same table.
from shared.field_task_rules import (  # noqa: E402,F401
    TASK_TRANSITIONS,
    task_allowed_sources,
    task_transition_allowed,
)

#: انحرافُ ساعة الجهاز المقبول لـ``completed_at`` القادم من صندوق الإرسال دون اتّصال.
TASK_COMPLETED_AT_SKEW = timedelta(minutes=5)


_TASK_COST = TypeAdapter(Annotated[Decimal, Field(ge=0, max_digits=10, decimal_places=2)])


class TaskUpdateRequest(KeepsUndeclaredKeys):
    """تحديث مهمّة (جزئيّ): الحالة و/أو صورة و/أو ملاحظة.

    ``completed_at`` (اختياريّ): وقتُ الإنجاز الفعليّ على الجهاز للمزامنة دون اتّصال — لا
    يتجاوز «الآن» إلا بانحراف ساعةٍ صغير، ويُقبَل فقط مع ``status=completed``. بغيابه يُختَم
    بوقت الخادم. ``actual_cost_usd`` (اختياريّ، ≥0): التكلفةُ الفعليّة عند الإنجاز.
    """

    status: str | None = None
    photo_url: str | None = None
    notes: str | None = None
    completed_at: datetime | None = None
    actual_cost_usd: float | None = Field(default=None, ge=0, le=99_999_999.99, allow_inf_nan=False)
    # G3 (F-D09): نتيجةٌ صريحة ومرجعُ دليلها — معاً، ومع status=completed فقط. القيم مرآة
    # core.work_order_from_recommendation.OUTCOME_RESULTS (اختبار وحدة يربطهما).
    outcome_result: (
        Literal["achieved", "partially_achieved", "not_achieved", "inconclusive"] | None
    ) = None
    outcome_evidence_ref: str | None = Field(default=None, min_length=1, max_length=500)

    @field_validator("actual_cost_usd", mode="before")
    @classmethod
    def _validate_cost_precision(cls, value):
        # Validate NUMERIC(10,2) before converting to the legacy JSON number.
        return None if value is None else _TASK_COST.validate_python(value)

    @field_validator("completed_at")
    @classmethod
    def _completed_at_not_future(cls, v: datetime | None) -> datetime | None:
        if v is None:
            return None
        if v.tzinfo is None:  # صندوقُ إرسالٍ بلا منطقة ⇒ UTC
            v = v.replace(tzinfo=UTC)
        if v > datetime.now(UTC) + TASK_COMPLETED_AT_SKEW:
            raise ValueError("completed_at cannot be in the future")
        return v

    @model_validator(mode="after")
    def _completion_fields_need_completed(self):
        if (self.completed_at is not None or self.actual_cost_usd is not None) and (
            self.status != "completed"
        ):
            raise ValueError("completed_at/actual_cost_usd require status=completed")
        has_result = self.outcome_result is not None
        has_evidence = bool((self.outcome_evidence_ref or "").strip())
        if has_result != has_evidence:
            raise ValueError("outcome_result and outcome_evidence_ref go together")
        if has_result and self.status != "completed":
            raise ValueError("outcome_result/outcome_evidence_ref require status=completed")
        return self


class NDVIObservationIn(BaseModel):
    """مشاهدة NDVI زمنيّة واحدة (من سلسلة Sentinel-2)."""

    date: str = Field(min_length=4, max_length=32)
    ndvi: float
    days_after_planting: int | None = Field(default=None, ge=0)


class GrowthNarrativeRequest(BaseModel):
    """سرد نموّ فينولوجي من سلسلة NDVI + مظروف متوقَّع اختياريّ."""

    observations: list[NDVIObservationIn]
    crop: str = Field(min_length=1, max_length=50)
    peak_ndvi_floor: float | None = Field(default=None, ge=-1, le=1)
    expected_peak_dap_min: int | None = Field(default=None, ge=0)


class SoilLabTestCreateRequest(BaseModel):
    """طلب فحص تربة جديد (يبدأ بحالة requested)."""

    lab_name: str | None = Field(default=None, max_length=120)
    sampled_on: str | None = None
    notes_ar: str | None = None
    result: dict | None = None


class SoilLabTestUpdateRequest(BaseModel):
    """تحديث فحص تربة (انتقال حالة محقَّق + بيانات اختياريّة)."""

    status: str | None = None
    lab_name: str | None = Field(default=None, max_length=120)
    sampled_on: str | None = None
    notes_ar: str | None = None
    result: dict | None = None


class SoilLabTestSummary(BaseModel):
    test_id: str
    field_id: str
    status: str
    lab_name: str | None = None
    sampled_on: str | None = None
    result: dict = Field(default_factory=dict)
    notes_ar: str | None = None
    approved_by: str | None = None
    published_at: str | None = None
    created_at: str | None = None


class NotificationPreferences(BaseModel):
    """تفضيلات إشعار المستخدم — القنوات المُفعَّلة + عناوينها + أنواع الأحداث.

    تُستخدم للقراءة والتحديث (PUT يستبدل الصفّ كاملاً — upsert). العناوين/الأرقام
    اختياريّة؛ القناة المُفعَّلة بلا عنوان تُسجَّل كغير قابلة للتسليم (صدق، لا ابتلاع).
    """

    email_enabled: bool = False
    email_address: str | None = Field(default=None, max_length=255)
    sms_enabled: bool = False
    sms_number: str | None = Field(default=None, max_length=32)
    push_enabled: bool = False
    push_token: str | None = None
    whatsapp_enabled: bool = False
    whatsapp_number: str | None = Field(default=None, max_length=32)
    event_types: list[str] = Field(default_factory=list)
    min_severity: str | None = None


class FarmCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    location: str | None = None
    area_ha: float | None = None
    centroid_lat: float | None = None
    centroid_lon: float | None = None
    # تنظيم المزرعة (v34) — حقول اختياريّة لشاشة «إنشاء مزرعة».
    country: str | None = Field(default=None, max_length=60)
    region: str | None = Field(default=None, max_length=80)
    # The farm's own clock (ADR-0063): the hours and days of its automation rules are read on it.
    timezone: str | None = Field(default=None, max_length=40)
    # غير اختياريّ بقيمة افتراضيّة 'metric' — يطابق DEFAULT في الـmigration ويمنع
    # إدراج NULL صريح، ومُقيَّد بالقيم المسموحة (تحقّق ساكن للواجهة أيضاً).
    units: Literal["metric", "imperial"] = "metric"
    currency: str | None = Field(default=None, max_length=10)
    description: str | None = None
    activity_type: str | None = Field(default=None, max_length=40)

    @field_validator("timezone")
    @classmethod
    def _timezone_is_a_place(cls, name: str | None) -> str | None:
        if name and farm_zone(name) is None:
            raise ValueError("المنطقة الزمنيّة باسمها في IANA، مثل Asia/Aden")
        return name or None


class RotationRequest(BaseModel):
    crop: str = Field(min_length=1, max_length=80)
    season_label: str | None = None
    sequence_order: int | None = None
    planted_at: str | None = None
    harvested_at: str | None = None
    notes: str | None = None


class TrueUpRequest(BaseModel):
    field_id: str
    operation_id: str
    crop: str
    actual_weight_kg: float
    actual_moisture_pct: float
    measured_weight_kg: float
    measured_yield_kg_ha: float
    sample_area_ha: float | None = None
    notes_ar: str | None = None


class GeometryValidateRequest(BaseModel):
    geojson: dict
    declared_crs: str | None = None
    country: str | None = Field(default=None, max_length=60, description="Intended field country")


class ZoneInput(BaseModel):
    zone_id: str
    zone_class: str  # "low" | "medium" | "high" | "problem"
    area_ha: float
    ndvi_mean: float | None = None
    soil_ph: float | None = None
    soil_ec: float | None = None
    soil_om: float | None = None
    soil_n_ppm: float | None = None
    soil_texture: str | None = None
    soil_depth_cm: int | None = None
    # A soil test is read by what it measured. ``soil_n_ppm`` is deducted as
    # plant-available N only when declared nitrate-N or mineral (NO3+NH4) N;
    # total (Kjeldahl/combustion) N or an undeclared form is not deducted.
    soil_n_form: Literal["nitrate_n", "mineral_n", "total_n"] | None = None
    # ``soil_ec`` cuts the rate as salinity only when it is a saturated-paste ECe
    # (the extract the 4 dS/m threshold is written for); other extracts, a bulk
    # sensor EC or an undeclared method are reported, not acted on.
    soil_ec_method: (
        Literal[
            "saturated_paste",
            "soil_water_1_1",
            "soil_water_1_2_5",
            "soil_water_1_5",
            "sensor_bulk_ec",
            "unspecified",
        ]
        | None
    ) = None

    def soil_test_declarations(self) -> dict[str, Any]:
        """The soil tests with what they measured, for ``ZoneCharacteristics``."""
        return {
            "soil_ec": self.soil_ec,
            "soil_ec_method": self.soil_ec_method,
            "soil_n_ppm": self.soil_n_ppm,
            "soil_n_form": self.soil_n_form,
        }


class NitrogenRxRequest(BaseModel):
    field_id: str
    season_id: str
    crop: str
    zones: list[ZoneInput]


class YieldEstimateRequest(BaseModel):
    """تجاوزات تقدير العائد المُعلَنة. W0-11: كلّ مدخل اختياريّ و``None`` = مجهول (لا صفر).

    الصفر ملاحظةٌ مُعلَنة («رُصد ولا شيء»)؛ الحقل الغائب لا يُفترَض صفراً. ومدخلات الحالة
    كلّها غائبة ⇒ ``yield_status='unavailable_insufficient_evidence'`` بلا رقم.
    """

    field_id: str | None = None  # المرجع هو معرّف المسار؛ هذا للتوافق مع العملاء القائمين.
    # W1-08: الميزات تُجمَع من الخادم (أحداث + NDVI + طقس)، وكلّ قيمة أدناه **تجاوزٌ مُعلَن**
    # يُسجَّل في ``declared_overrides`` مع قيمة الخادم التي استبدلها. المحصول من موسم الحقل
    # المزروع؛ المُرسَل يُطابَق معه بعد التطبيع، والمخالف ⇒ 409. بلا محصول موسم هو تجاوزٌ مُعلَن.
    crop: str | None = None
    days_in_growing: int | None = Field(default=None, ge=0)
    irrigation_count: int | None = Field(default=None, ge=0)
    moisture_stress_events: int | None = Field(default=None, ge=0)
    pest_alerts: int | None = Field(default=None, ge=0)
    fertilizer_applications: int | None = Field(default=None, ge=0)
    avg_ndvi_growing: float | None = Field(default=None, ge=-1.0, le=1.0)
    drought_streak_days: int | None = Field(default=None, ge=0)
    rain_events: int | None = Field(default=None, ge=0)


class NdviConfidenceRequest(BaseModel):
    ndvi_value: float
    observation_date: str  # ISO
    field_area_ha: float
    cloud_pct: float = 0
    cloud_shadow_pct: float = 0
    cirrus_pct: float = 0
    has_ground_truth: bool = False


class IrrigationConfRequest(BaseModel):
    ndvi_confidence: float | None = None
    et0_confidence: float | None = None
    soil_moisture_confidence: float | None = None
    weather_forecast_confidence: float | None = None


class FailureCheckRequest(BaseModel):
    cloud_pct: float | None = None
    days_since_observation: int | None = None
    weather_hours_since_update: int | None = None
    soil: dict | None = None


class MeasurementInput(BaseModel):
    source: str  # DataSource value
    timestamp: str  # ISO
    value: float | None = None


class TemporalCheckRequest(BaseModel):
    measurements: list[MeasurementInput]
    crop: str | None = None
    stage: str | None = None


class ReportFieldInput(BaseModel):
    field_id: str
    field_name_ar: str
    farm_id: str = ""
    tenant_id: str = ""
    area_ha: float = 0
    crop: str = ""
    season_label: str = ""
    planting_date: str | None = None
    harvest_date: str | None = None
    lifecycle_stage: str = "CREATED"
    irrigation_events: int = 0
    total_water_m3: float = 0
    fertilizer_events: int = 0
    total_nitrogen_kg: float = 0
    avg_ndvi: float | None = None
    estimated_yield_kg_ha: float | None = None


class OperationReportRequest(BaseModel):
    tenant_id: str
    operation_name_ar: str
    period_start: str
    period_end: str
    fields: list[ReportFieldInput]
    lang: str = "ar"


class TransitionCheckRequest(BaseModel):
    from_stage: str
    to_stage: str


class ReplayRequest(BaseModel):
    entity_type: str
    entity_id: str
    events: list[dict]  # [{event_type, occurred_at, payload}, ...]


class TimelineRequest(BaseModel):
    field_id: str
    events: list[dict]
    newest_first: bool = True
    category_filter: list[str] | None = None


class WhatIfRequest(BaseModel):
    """طلب محاكاة what-if.

    ``scenario`` كان ``str`` حرّاً يُعاد صدىً في الاستجابة ولا يُقرأ عند بناء
    المحاكاة (WOFOST-SCENARIO-IS-DECORATIVE-01): ``reduce_irrigation`` و
    ``no_irrigation`` كانا يُنتِجان **الأرقام نفسها بالضبط**. صار مجموعةً مغلقة
    لكلٍّ منها نسبة ريّ مُعلَنة تُمرَّر إلى المحرّك فعلاً — والقيم الثلاث هي كلّ
    ما كان يُرسَل قبلاً (المُوائم يُرسل ``recommended_action``)، فلا مستهلك
    شرعيّ يُرفَض بهذا الإغلاق.
    """

    field_id: str
    crop: str = "قمح"
    lat: float | None = None
    lon: float | None = None
    soil_type: str = "loam"
    planting_date: str | None = None  # ISO؛ افتراض بداية الموسم
    scenario: Literal["reduce_irrigation", "no_irrigation", "recommended_action"] = (
        "reduce_irrigation"
    )


class PinCreateRequest(KeepsUndeclaredKeys):
    pin_id: str
    field_id: str
    lat: float
    lng: float
    issue_category: str
    severity: str = "medium"
    status: str = "new"
    persistence: str = "seasonal"
    crop: str | None = None
    issue_code: str | None = None
    note_ar: str | None = None
    photo_uri: str | None = None
    color: str | None = None
    created_by: str | None = None
    # v257: مصدر الموقع ودقّته. عميل قديم لا يرسلهما ⇒ unknown (لا استنتاج من الإحداثيّات).
    location_source: Literal["gps", "manual", "field_centroid", "unknown"] = "unknown"
    accuracy_m: float | None = Field(default=None, ge=0, le=100_000)


class EquipmentInput(BaseModel):
    terrace_area_m2: float | None = None
    cap_weight_kg: float | None = None
    tank_capacity_l: float | None = None
    tree_spacing_m2: float | None = None
    can_capacity_l: float | None = None
    concentration_kg_l: float | None = None


class ZoneRateInputModel(BaseModel):
    zone_id: str
    rate_kg_ha: float
    area_ha: float
    zone_class: str = "medium"


class WalkPlanRequest(BaseModel):
    field_id: str
    crop: str
    method: str  # broadcast_terrace | backpack_spray | per_tree
    zones: list[ZoneRateInputModel]
    equipment: EquipmentInput
    product_name_ar: str = "السماد"
    minutes_per_ha: float = 60.0


class ShareKeyRequest(BaseModel):
    scope: str = "read"  # read | read_write
    third_party_name: str | None = None
    third_party_type: str | None = None  # advisor | dealer | ministry | researcher | other
    allowed_field_ids: list[str] = []
    expires_in_days: int = 30


class SharingKeyCreateRequest(BaseModel):
    scope: str = "read"
    valid_days: int = 30
    third_party_name: str | None = None
    third_party_type: str | None = None
    allowed_field_ids: list[str] = []


class FertilizerScenarioDistrict(BaseModel):
    model_config = {"extra": "forbid", "str_strip_whitespace": True}

    district_id: str = Field(min_length=1, max_length=100)
    crop: str = Field(min_length=1, max_length=100)
    cultivar: str | None = Field(default=None, min_length=1, max_length=100)


class FertilizerPlanningScenario(BaseModel):
    """Explicit hypothetical commercial fertilizer rate; never a lab result or prescription."""

    model_config = {"extra": "forbid"}

    input_basis: Literal["synthetic", "operator_supplied"]
    source_ref: str = Field(min_length=1, max_length=500, pattern=r"\S")
    nutrient_basis: Literal["N", "P2O5", "K2O"]
    target_yield_t_ha: float = Field(strict=True, ge=0, allow_inf_nan=False)
    uptake_kg_per_t: float = Field(strict=True, ge=0, allow_inf_nan=False)
    soil_supply_kg_ha: float = Field(strict=True, ge=0, allow_inf_nan=False)
    fertilizer_grade_pct: float = Field(strict=True, ge=1, le=100, allow_inf_nan=False)
    use_efficiency: float = Field(strict=True, ge=0.1, le=1, allow_inf_nan=False)
    district: FertilizerScenarioDistrict | None = None


class Soil4RRequest(BaseModel):
    caco3_pct: float | None = None
    ph: float | None = None
    p_ppm: float | None = None
    # The lab method behind ``p_ppm``. The P thresholds here are Olsen-P; a Bray-1,
    # Mehlich-3 or undeclared result is not relabelled Olsen and P stays blocked.
    p_method: str | None = Field(default=None, max_length=64)
    fe_ppm: float | None = None
    zn_ppm: float | None = None
    om_pct: float | None = None
    nutrients: list[str] | None = None
    fertilizer_scenario: FertilizerPlanningScenario | None = None


class ZoneCellInput(BaseModel):
    cell_id: str
    value: float
    confidence: float = 1.0


class ZoningRequest(BaseModel):
    cells: list[ZoneCellInput]
    n_zones: int = 3


class DailyTempInput(BaseModel):
    t_min_c: float
    t_max_c: float


class GDDRequest(BaseModel):
    crop: str
    temps: list[DailyTempInput]


class DiagnoseRequest(BaseModel):
    crop: str
    symptoms: list[str]
    # تغذية آمنة اختياريّة: عند تمرير field_id نُرفِق سياق الحالة القانونيّة
    # الموحّدة بالاستجابة. غيابه (None) ⇒ السلوك الحاليّ تماماً (لا إرفاق).
    field_id: str | None = None


class EngineSignalInput(BaseModel):
    engine: str
    has_recommendation: bool
    confidence: float
    blocking_reason_ar: str | None = None
    data_gaps_ar: list[str] = []


class ConfidenceGateRequest(BaseModel):
    signals: list[EngineSignalInput]


class EscalationAssessRequest(BaseModel):
    """تقييم تصعيد الشكّ لإنسان من ثقة مصدر (محرّك/RAG)."""

    confidence: float | None = Field(default=None, ge=0, le=1)
    source: str = Field(min_length=1, max_length=60)
    has_answer: bool = True
    uncertain_points: list[str] = Field(default_factory=list)


class ExternalPriorBlendRequest(BaseModel):
    """مزج سابقة خارجيّة منشورة (مشروع/ورقة) ببيانات اليمن المتراكمة — وزن تدرّجي."""

    external_prior: float | None = None
    local_estimate: float | None = None
    n_local: int = Field(default=0, ge=0)
    crop_grown_in_yemen: bool
    external_credibility: float = Field(default=0.5, ge=0, le=1)


class ReadinessRequest(BaseModel):
    provided_fields: list[str]


class _CropFieldConditions(FiniteNumericInput):
    # F-SN-03: the scoring compares ``ec_dsm`` with ECe tolerances (policy input
    # ``Quantity.SOIL_ECE``, shared/agronomy/crop_salinity.py). The request says so, and
    # metadata it cannot honour (another EC quantity, extraction, medium, temperature) is
    # refused with 422 instead of being silently dropped. Sending only ``ec_dsm`` (the UI
    # labels it ECe) keeps working.
    model_config = ConfigDict(extra="forbid")

    ph: FiniteNumber = Field(ge=0, le=14)
    ec_dsm: FiniteNumber = Field(
        ge=0, description="Soil ECe (saturated-paste extract, dS/m at 25 °C)"
    )
    ec_quantity: Literal["soil_ece"] = "soil_ece"
    season_rain_mm: FiniteNumber | None = Field(default=None, ge=0)
    temp_mean_c: FiniteNumber | None = None
    irrigated: bool | None = Field(default=None, strict=True)


class PlantingEvidenceScope(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    field_id: str = Field(min_length=1, max_length=50, pattern=r"^[^\x00-\x1f]+$")
    season_id: str = Field(min_length=1, max_length=50, pattern=r"^[^\x00-\x1f]+$")


class CropSuitabilityRequest(_CropFieldConditions):
    owner_scope: PlantingEvidenceScope | None = None
    scenario: PlantingScenario | None = None
    crops: list[str] | None = None


class VarietySalinityQuery(BaseModel):
    """Reject alternate EC quantities and unsupported measurement metadata."""

    model_config = ConfigDict(extra="forbid")
    ece: float = Field(
        ge=0,
        allow_inf_nan=False,
        description="ملوحة مستخلص عجينة التربة المشبعة ECe (dS/m عند 25°م)",
    )
    ec_quantity: Literal["soil_ece"] = "soil_ece"


class WhatIfTempRequest(BaseModel):
    crop: str
    stage: str = "mid"
    t_min_c: float
    t_max_c: float
    temp_shift_c: float
    rain_mm: float = 0.0
    latitude_deg: float | None = None  # None ⇒ declared assumption (resolve_latitude)
    elevation_m: float | None = None  # None ⇒ missing for the engine, not 2000 m
    day_of_year: int | None = None  # None ⇒ من التاريخ الفعليّ (resolve_day_of_year)، لا 100


class WhatIfPlantingRequest(BaseModel):
    crop: str
    temps_baseline: list[dict]  # [{t_min_c, t_max_c}, ...]
    temps_scenario: list[dict]


class WhatIfRainRequest(BaseModel):
    crop: str
    stage: str = "mid"
    t_min_c: float
    t_max_c: float
    rain_baseline_mm: float
    rain_scenario_mm: float
    latitude_deg: float | None = None  # None ⇒ declared assumption (resolve_latitude)
    elevation_m: float | None = None  # None ⇒ missing for the engine, not 2000 m
    day_of_year: int | None = None  # None ⇒ من التاريخ الفعليّ (resolve_day_of_year)، لا 100


class EvidenceInput(BaseModel):
    etype: str  # lab_field|regional_prior|remote_sensing|field_obs|historical
    agrees: bool
    note_ar: str = ""


class CorroborationRequest(BaseModel):
    evidences: list[EvidenceInput]
    recommendation_key: str = "general"
    test_type_ar: str = "تربة"


class OutcomeRecordRequest(KeepsUndeclaredKeys):
    """تسجيل نتيجة توصية — يغذّي معايرة التنبّؤ وبوّابة تفعيل التعلّم (مسار الكتابة).

    crop + field_id إلزاميّان (سياق التوصية) — يمنعان صفوفاً فارغة تشوّه العدّادات.
    """

    crop: str = Field(min_length=1, max_length=50)
    field_id: str = Field(min_length=1, max_length=50)
    farm_id: str | None = Field(default=None, max_length=50)
    season_id: str | None = Field(default=None, max_length=50)
    recommendation_id: str | None = Field(default=None, max_length=64)
    predicted_yield_t_ha: float | None = Field(default=None, ge=0)
    actual_yield_t_ha: float | None = Field(default=None, ge=0)
    accepted: bool = False
    matured_within_lag: bool = False


class TemporalCoherenceRequest(BaseModel):
    current_date: str  # YYYY-MM-DD
    planting_date: str | None = None
    gdd_days_counted: int | None = None


class AstronomicalCrossCheckRequest(BaseModel):
    current_date: str  # YYYY-MM-DD
    gdd_stage: str | None = None
    anchor: str = "suhail_rising"


class ChemicalCheckRequest(BaseModel):
    chemical: str
    dose_kg_ha: float | None = None


class RegisterCameraRequest(BaseModel):
    camera_id: str
    field_id: str
    name_ar: str
    camera_type: str = "fixed"  # fixed|mobile|timelapse
    lat: float | None = None
    lon: float | None = None
    capture_interval_min: int | None = None
    note_ar: str = ""
    persist: bool = Field(default=False, strict=True)

    @model_validator(mode="before")
    @classmethod
    def _stored_request(cls, data):
        if isinstance(data, dict) and data.get("persist") is True:
            if set(data).difference(cls.model_fields):
                raise ValueError("حقول إضافية غير معتمدة لتسجيل الكاميرا")
            interval = data.get("capture_interval_min")
            if interval is not None and (type(interval) is not int or interval < 1):
                raise ValueError("فترة الالتقاط عدد صحيح موجب")
        return data

    @model_validator(mode="after")
    def _stored_camera(self):
        if self.persist:
            for value, limit in ((self.camera_id, 64), (self.field_id, 50), (self.name_ar, 120)):
                if (
                    not value
                    or value != value.strip()
                    or not value.isprintable()
                    or len(value) > limit
                ):
                    raise ValueError("معرّف الكاميرا أو الحقل أو الاسم غير صالح")
            if self.lat is not None and not -90 <= self.lat <= 90:
                raise ValueError("خط العرض غير صالح")
            if self.lon is not None and not -180 <= self.lon <= 180:
                raise ValueError("خط الطول غير صالح")
            if "\x00" in self.note_ar:
                raise ValueError("ملاحظة غير صالحة")
        return self


class SnapshotEvidenceRequest(BaseModel):
    snapshot_id: str
    camera_id: str
    field_id: str
    media_uri: str
    captured_at: str
    linked_pin_id: str | None = None
    note_ar: str = ""


class StressRiskRequest(BaseModel):
    crop: str = "wheat"
    stage_key: str
    depletion_pct: float


class IntegratedAdviceRequest(BaseModel):
    crop: str = "wheat"
    stage_key: str
    depletion_pct: float
    net_irrigation_mm: float | None = None


class SalinityRequest(BaseModel):
    ece_dsm: float | None = None  # ملوحة التربة
    ecw_dsm: float | None = None  # ملوحة ماء الريّ
    sar: float | None = None  # نسبة امتصاص الصوديوم
    crop_threshold_ece: float | None = None  # عتبة تحمّل المحصول


class SeedSourceRequest(FiniteNumericInput):
    certified: bool
    purity_pct: FiniteNumber | None = Field(default=None, ge=0, le=100)
    germination_pct: FiniteNumber | None = Field(default=None, ge=0, le=100)


class FieldFitRequest(_CropFieldConditions):
    crop: str


class InternalAIAdviceEventRequest(BaseModel):
    tenant_id: str = Field(min_length=1)
    field_id: str | None = None
    question: str = Field(min_length=1, max_length=4000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=MAX_ADVICE_EVIDENCE_IDS)
    # None: evidence quality not measured (no canonical product declared one). Never coerced
    # to 0, which would record a measured zero (AI-EVIDENCE-QUALITY-STRUCTURAL-ZERO-01).
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    selected_imagery_date: str | None = None
    endpoint_mode: str = "chat"
    model_output: str | None = Field(default=None, max_length=32768)
    # sha256 of the answer the advisor returned, never its text. Two answers are two receipts.
    answer_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    # The field as the advisor read it (``/internal/fields/{id}/state``), handed back. Without it
    # the platform takes the field as it is when the advice is recorded.
    field_material_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    # Soil-sampling plans the planner tool produced in this turn. The platform hands them to
    # soil-service, which owns the stored copies a lab sample's plan point is resolved from.
    soil_sampling_plans: list[dict] = Field(default_factory=list, max_length=10)


class ImageryFieldRegister(BaseModel):
    field_id: str
    bbox: list[float]  # [west, south, east, north]


class OnboardingSubmitRequest(BaseModel):
    field_id: str | None = None
    answers: dict = {}


class WaterAnalysisRequest(BaseModel):
    sample_id: str
    # نوع مصدر الماء: مفردات v168 (WaterSourceType في core، WATER_SOURCE_OPTIONS في الواجهة)
    # — لا نصّ حرّ: «field:<اسم>» ليس مصدر ماء، والربط بحقل مسار المختبر لا هذا الحساب.
    source: WaterSourceType = "well"
    # حسابٌ لا يُخزَّن: لا ربط بحقل هنا. كان field_id يُسقَط صامتاً فيُظَنّ الربط قائماً؛
    # الآن يُرفض صراحةً (422) ويُوجَّه إلى مسار المختبر المُخزَّن المرتبط بحقل المستأجِر.
    field_id: None = Field(
        default=None,
        description=(
            "Not accepted: water-analysis is a calculation and is not stored or bound to a"
            " field. Record a field-bound result via /api/v1/lab/samples and"
            " /api/v1/lab/water-results."
        ),
    )

    @field_validator("field_id", mode="before")
    @classmethod
    def _field_binding_not_supported(cls, value):
        if value is not None:
            raise ValueError(
                "water-analysis is a calculation and is not saved to a field; record a"
                " field-bound lab water result via /api/v1/lab/water-results"
            )
        return value

    na: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    ca: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    mg: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    hco3: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    co3: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cl: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    ec_dsm: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    ph: float | None = Field(default=None, ge=0, le=14, allow_inf_nan=False)
    sampled_at: str | None = None


class PestEscalationRequest(KeepsUndeclaredKeys):
    workflow_id: str
    field_id: str | None = None
    season_id: str | None = None
    diagnosis_ref: str | None = None
    evidence_ref: str | None = None
    pest_type: str | None = None
    severity: float = 0.0
    # للاستئناف بعد التعليق: موافقة الخبير (approved) أو رفضه (rejected)
    approval_status: str | None = None


class DecisionRecordRequest(KeepsUndeclaredKeys):
    """مدخلات إدامة رأس قرار: نوعه + قيمته الكاملة (الناتج النقيّ) + سياق اختياريّ.

    `decision_id` يُمرَّر لإعادة استخدام السلسلة (قرار سبق سَكّه عبر المسار النقيّ)
    أو يُسَكّ جديداً. `decision_value` هو ناتج القرار كما عُرِض (يُدام كما هو، JSONB).
    """

    decision_type: str  # crop_twin | irrigation_plan | profit_aware …
    decision_value: dict
    field_id: str | None = None
    region: str | None = None
    confidence: float | None = None
    decision_id: str | None = None


class WorkOrderLineageRefs(KeepsUndeclaredKeys):
    """حقول أمر العمل من توصية الإضافيّة (اختياريّة؛ الطلبات القائمة تبقى صالحة).

    ``wo_type`` نوعٌ صريح من ``core.work_order.WO_TYPES`` بدل الاستنتاج من النصّ. الرشّ والتسميد
    لا يُنشآن إلّا بتوصيةٍ مُخزَّنة للمستأجِر وبسلسلة تشخيصها (diagnosis_ref/season_id/crop) —
    كما يفرض ``/pest-escalation`` — وإلّا 422 ``CHEMICAL_LINEAGE_REQUIRED``. هنا لا في الراوتر
    كي يبقى ``agro_intelligence.py`` بمراسي أسطره."""

    wo_type: Literal["irrigation", "fertilization", "spraying", "scouting", "harvest"] | None = None
    season_id: str | None = None
    diagnosis_ref: str | None = None
    evidence_ref: str | None = None
    crop: str | None = None


# ── Farm operations ledger record requests (water, energy, equipment, labour, inputs) ──
# Kept here, not in api/routers/farm_operations_ledger.py, so that router stays within its
# frozen size (tests/architecture/test_router_size_ratchet.py); the router re-exports them.


def _non_negative_or_none(v: float | None, name: str) -> float | None:
    if v is None:
        return None
    if v < 0:
        raise ValueError(f"{name} must be >= 0")
    return v


class WaterRecordIn(BaseModel):
    well_id: str | None = None
    pump_id: str | None = None
    pivot_id: str | None = None
    hours_operated: float | None = None
    water_volume_m3: float | None = None
    measurement_method: str | None = Field(None, description="meter|estimate|calculated")
    notes: str | None = None

    @field_validator("hours_operated", "water_volume_m3")
    @classmethod
    def _positive(cls, v, info):
        return _non_negative_or_none(v, info.field_name)


class EnergyRecordIn(BaseModel):
    energy_source: str = "unknown"
    kwh: float | None = None
    diesel_liters: float | None = None
    hours_operated: float | None = None
    equipment_id: str | None = None
    well_id: str | None = None
    pivot_id: str | None = None
    notes: str | None = None

    @field_validator("kwh", "diesel_liters", "hours_operated")
    @classmethod
    def _positive(cls, v, info):
        return _non_negative_or_none(v, info.field_name)


class EquipmentRecordIn(BaseModel):
    equipment_id: str
    operator_id: str | None = None
    hours_worked: float | None = None
    fuel_liters: float | None = None
    maintenance_cost: float | None = None
    notes: str | None = None

    @field_validator("hours_worked", "fuel_liters", "maintenance_cost")
    @classmethod
    def _positive(cls, v, info):
        return _non_negative_or_none(v, info.field_name)


class LaborRecordIn(BaseModel):
    worker_id: str | None = None
    workers_count: int | None = None
    hours: float | None = None
    wage_amount: float | None = None
    notes: str | None = None

    @field_validator("workers_count")
    @classmethod
    def _workers_positive(cls, v):
        if v is not None and v < 0:
            raise ValueError("workers_count must be >= 0")
        return v

    @field_validator("hours", "wage_amount")
    @classmethod
    def _positive(cls, v, info):
        return _non_negative_or_none(v, info.field_name)


class InputRecordIn(BaseModel):
    input_type: str
    inventory_item_id: str | None = None
    # F-D11: names the stock batch this input came from; deducted only behind
    # FEATURE_LEDGER_INVENTORY_DEDUCTION (OFF by default), never stored on the input row.
    inventory_batch_id: str | None = None
    quantity: float
    unit: str
    estimated_cost: float | None = None
    notes: str | None = None

    @field_validator("quantity", "estimated_cost")
    @classmethod
    def _positive(cls, v, info):
        return _non_negative_or_none(v, info.field_name)


class ResourceUseIn(BaseModel):
    resource_type: str
    quantity: float
    unit: str
    estimated_cost: float | None = None
    inventory_item_id: str | None = None

    @field_validator("quantity", "estimated_cost")
    @classmethod
    def _positive(cls, v, info):
        return _non_negative_or_none(v, info.field_name)


class OperationEventIn(BaseModel):
    event_id: str | None = None
    occurred_on: date
    operation_type: str
    season_id: str | None = None
    farm_id: str | None = None
    field_id: str | None = None
    production_unit_id: str | None = None
    execution_mode: str = "self"
    cost_category: str | None = None
    cost_amount: float | None = None
    water_m3: float | None = None
    energy_kwh: float | None = None
    diesel_liters: float | None = None
    equipment_hours: float | None = None
    labor_hours: float | None = None
    inputs: list[ResourceUseIn] = Field(default_factory=list)

    @field_validator(
        "cost_amount", "water_m3", "energy_kwh", "diesel_liters", "equipment_hours", "labor_hours"
    )
    @classmethod
    def _positive(cls, v, info):
        return _non_negative_or_none(v, info.field_name)


# ── طلبات المعايرة الإقليميّة (نُقلت من api/routers/calibration.py لحدّ حجم الراوتر) ──

EvidenceRef = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class EvidenceReviewRequest(BaseModel):
    observation_refs: dict[str, EvidenceRef] = Field(min_length=1, max_length=250)
    independent_observations_confirmed: bool
    valid_until: datetime


class OutcomeRecord(BaseModel):
    n_evaluated: int = 0
    n_success: int = 0
    success_flags: list[str] = Field(default_factory=list)
    evaluated_at: str | None = None


class EvidenceRecord(BaseModel):
    region: str
    evidence_level: str = "none"
    sample_count: int = 0
    success_rate: float | None = None
    success_flag_counts: dict[str, int] = Field(default_factory=dict)
    samples_to_verified: int = 0


class FeedbackRequest(BaseModel):
    evidence_records: list[EvidenceRecord] = Field(default_factory=list)


def _refuse_client_stress_delta(value: float | None) -> float | None:
    # The direction is the reviewed cohort's mean (observed − predicted), derived on the
    # server from review_id. A client value used to be accepted and silently dropped.
    if value is not None:
        raise ValueError("mean_stress_delta is derived from the reviewed cohort; send review_id")
    return value


class AdaptFromEvidenceRequest(BaseModel):
    review_id: UUID | None = None
    mean_stress_delta: float | None = None  # مرفوض إن أُرسل: يُشتقّ من دفعة المراجعة
    decision_id: str | None = None  # نَسَب: يربط التكيّف بسلسلة القرار/الدليل

    _no_client_delta = field_validator("mean_stress_delta")(_refuse_client_stress_delta)


class AdaptApplyRequest(BaseModel):
    review_id: UUID | None = None
    mean_stress_delta: float | None = None  # مرفوض إن أُرسل: يُشتقّ من دفعة المراجعة
    decision_id: str | None = None  # نَسَب: يربط التطبيق بسلسلة القرار
    confirm: bool = False  # تأكيد صريح إلزاميّ (لا تطبيق عَرَضيّ — مبدأ الصدق)
    source_ar: str | None = None  # provenance؛ يُولَّد من الدليل إن غاب

    _no_client_delta = field_validator("mean_stress_delta")(_refuse_client_stress_delta)


class ProposeValuesRequest(FiniteNumericInput):
    raw_fraction: FiniteNumber | None = None
    root_depth_m: FiniteNumber | None = None
    kc_dyn_min: FiniteNumber | None = None
    kc_dyn_max: FiniteNumber | None = None
    forecast_infiltration: FiniteNumber | None = None
    yield_uncertainty: FiniteNumber | None = None
    price_uncertainty: FiniteNumber | None = None
    uptake_fractions: dict[str, FiniteNumber] | None = None
    source_ar: str | None = None


class ManagementZonesGenerateRequest(BaseModel):
    samples: list[dict[str, Any]]
    n_zones: int = Field(default=3, ge=2, le=7)
    feature_keys: list[str] | None = None
    weights: dict[str, float] | None = None


class SowingDepthZoneAssessment(BaseModel):
    model_config = {"extra": "forbid"}
    zone_id: str = Field(min_length=1, max_length=96)
    zone_version: int = Field(strict=True, ge=1)
    moisture_from_mm: float = Field(strict=True, ge=0, le=1000, allow_inf_nan=False)
    moisture_to_mm: float = Field(strict=True, ge=0, le=1000, allow_inf_nan=False)
    soil_texture: Literal["sand", "loam", "silt", "clay", "unknown"] = "unknown"
    seedbed_risk: Literal["unknown", "clear", "adverse"] = "unknown"


class SowingDepthZonesRequest(BaseModel):
    model_config = {"extra": "forbid"}
    mode: Literal["sowing-depth-advisory"]
    field_id: str = Field(min_length=1, max_length=96)
    season_id: str | None = Field(default=None, min_length=1, max_length=96)
    assessments: list[SowingDepthZoneAssessment] = Field(default_factory=list, max_length=250)


def _zones_or_sowing_depth(value, handler):
    """One route, two requests, told apart by ``mode`` before anything is judged: a zones request
    is read, and refused, exactly as if the sowing-depth mode did not exist. A union would try both,
    name both in each refusal and send the whole body back."""
    if not (isinstance(value, dict) and value.get("mode") == "sowing-depth-advisory"):
        return handler(value)
    try:
        return SowingDepthZonesRequest.model_validate(value)
    except ValidationError as exc:
        # Without the values sent: a NaN among them cannot be written into an answer.
        errors = exc.errors(include_input=False, include_url=False, include_context=False)
        raise RequestValidationError(
            [{**error, "loc": ("body", *error["loc"])} for error in errors]
        ) from exc


ZonesRouteRequest = Annotated[ManagementZonesGenerateRequest, WrapValidator(_zones_or_sowing_depth)]


# Decision service model governance requests.
class ModelEvaluationRunRequest(BaseModel):
    model_id: str
    feature_set_id: str | None = None
    dataset_fingerprint: str
    dataset_count: int = Field(gt=0)
    evaluator_version: str
    baseline_metrics: dict
    candidate_metrics: dict
    candidate_artifact_uri: str
    candidate_artifact_digest: str
    artifact_format: str
    idempotency_key: str
    metadata: dict = Field(default_factory=dict)


class ModelPromotionDecisionRequest(BaseModel):
    evaluation_run_id: str
    policy_version: str
    primary_metric: str
    min_improvement: float = 0.0
    lower_is_better: bool = False
    max_regression: float = Field(default=0.0, ge=0.0)
    guardrail_metrics: list[str] = Field(default_factory=list)
    idempotency_key: str
    metadata: dict = Field(default_factory=dict)


class ModelActivationRequest(BaseModel):
    promotion_decision_id: str
    target_environment: str
    idempotency_key: str
    metadata: dict = Field(default_factory=dict)


class ModelActivationReview(BaseModel):
    review_decision: str
    review_reason: str | None = None
    registry_alias: str | None = None
    previous_artifact_uri: str | None = None
    previous_artifact_digest: str | None = None
    idempotency_key: str
    metadata: dict = Field(default_factory=dict)


class RegistryActivationClaim(BaseModel):
    adapter_id: str
    delivery_token: str


class RegistryActivationReceipt(BaseModel):
    adapter_id: str
    delivery_token: str
    receipt_state: str
    active_artifact_uri: str | None = None
    active_artifact_digest: str | None = None
    registry_version: str | None = None
    failure_reason: str | None = None
    receipt_payload: dict = Field(default_factory=dict)
    idempotency_key: str


class RegistryRollbackCommand(BaseModel):
    reason: str
    idempotency_key: str


# Cloud-native GIS workspace requests.
class Phase6BoundaryExtractRequest(BaseModel):
    field_id: str
    seed_geometry: dict[str, Any] | None = None
    imagery_id: str | None = None
    imagery_bbox: list[float] | None = None
    model: str = "sam2-geosam"
    simplify_tolerance_m: float = Field(default=2.0, ge=0, le=50)
    human_review_required: bool = True


class PrescriptionGenerateRequest(BaseModel):
    zone_features: list[dict[str, Any]]
    crop: str
    prescription_type: str
    target_yield_t_ha: float | None = Field(default=None, ge=0)


class YieldStabilityRequest(BaseModel):
    history: dict[str, list[float]] | list[dict[str, Any]]


class ProfitabilityMapRequest(BaseModel):
    zones: list[dict[str, Any]]
    market_price_per_t: float = Field(gt=0)
    variable_costs_per_ha: dict[str, float] = Field(default_factory=dict)


class DigitalTwinSnapshotRequest(BaseModel):
    farm: dict[str, Any]
    fields: list[dict[str, Any]] = Field(default_factory=list)
    weather: dict[str, Any] = Field(default_factory=dict)
    soil: dict[str, Any] = Field(default_factory=dict)
    irrigation: dict[str, Any] = Field(default_factory=dict)
    equipment: list[dict[str, Any]] = Field(default_factory=list)
    economics: dict[str, Any] = Field(default_factory=dict)
    ai: dict[str, Any] = Field(default_factory=dict)


class CogRegistryRequest(BaseModel):
    field_id: str | None = None
    scene_id: str | None = None
    product_date: str
    index_type: str = Field(min_length=1)
    cog_url: str = Field(min_length=1)
    # غياب القيمة = مجهول، لا 0% (G11). / Absent = unknown cover, not a clear sky.
    cloud_pct: float | None = Field(default=None, ge=0, le=100)
    shadow_pct: float = 0
    nodata_pct: float = 0
    haze_pct: float = 0
    resolution_m: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    bbox: list[float] | dict[str, Any] | None = None
    bands: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class EditingSessionRequest(BaseModel):
    field_id: str
    viewport: dict[str, Any] = Field(default_factory=dict)
    enabled_layers: list[str] = Field(default_factory=list)
    active_tool: str | None = None
    undo_stack: list[dict[str, Any]] = Field(default_factory=list)
    redo_stack: list[dict[str, Any]] = Field(default_factory=list)


class LockRequest(BaseModel):
    field_id: str
    ttl_seconds: int = Field(default=900, ge=60, le=7200)
    reason: str | None = None


class StacSearchRequest(BaseModel):
    field_id: str | None = None
    index_type: str | None = None
    min_quality: int | None = Field(default=None, ge=0, le=100)
    max_cloud: float | None = Field(default=None, ge=0, le=100)
    bbox: list[float] | None = None
    limit: int = Field(default=100, ge=1, le=1000)


class UndoRedoRequest(BaseModel):
    field_id: str
    action: str = Field(pattern="^(push|undo|redo)$")
    event: dict[str, Any] | None = None


class BoundaryPlanRequest(BaseModel):
    field_id: str
    input_type: str = "sentinel2"
    bbox: list[float] | None = None
    model: str = "sam2-geosam"


class ManagementZoneRequest(BaseModel):
    values: list[float]
    n_zones: int = Field(default=3, ge=2, le=7)


# ────────────────────────────────────────────────────────────────────────────
# Wire contracts for the platform's non-executing plan, authorization and evidence steps.
# ────────────────────────────────────────────────────────────────────────────


class ExecutionPlanRequest(KeepsUndeclaredKeys):
    review_id: str
    candidate_lineage_id: str
    operation_type: str
    planned_start: str | None = None
    planned_end: str | None = None
    target_zone_ids: list[str] = Field(default_factory=list)
    required_resources: list[dict] = Field(default_factory=list)
    constraints: dict = Field(default_factory=dict)
    safety_conditions: dict = Field(default_factory=dict)
    weather_window_reference: dict | None = None
    idempotency_key: str


class DispatchAuthorizationRequest(KeepsUndeclaredKeys):
    decision_id: str
    review_id: str
    candidate_lineage_id: str
    expected_plan_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    expected_plan_state: str = "planned"
    policy_version: str
    weather_snapshot_id: str
    resource_snapshot_id: str
    authorization_reason: str | None = None
    idempotency_key: str


class ExecutionOutcomeVerificationRequest(KeepsUndeclaredKeys):
    execution_plan_id: str
    dispatch_authorization_id: str
    decision_id: str
    receipt_id: str
    verification_state: str
    evidence_snapshot_id: str
    actual: dict = Field(default_factory=dict)
    metrics: dict = Field(default_factory=dict)
    idempotency_key: str


class LearningAttributionRequest(KeepsUndeclaredKeys):
    model_id: str
    feature_set_id: str | None = None
    attribution_method: str = "verified_outcome"
    label: str
    weight: float = 1.0
    evidence_snapshot_id: str
    idempotency_key: str
    metadata: dict = Field(default_factory=dict)


def project_execution_reviews(result: dict, workflow: str | None, user) -> dict:
    """A queue may grant a review action without exposing the other user's identity."""
    if result.get("workflow") != workflow:
        raise HTTPException(503, "review queue workflow mismatch")
    if not workflow:
        return result
    authorize = workflow == "authorization"
    permission = (
        Permission.DECISION_DISPATCH_AUTHORIZE if authorize else Permission.DECISION_EXECUTE
    )
    if not user.tenant_id or not user.user_id or not has_permission(user, permission):
        raise HTTPException(403, "execution review denied")
    items = []
    for row in result["items"]:
        if not isinstance(row, dict) or not row.get("field_id"):
            raise HTTPException(503, "unscoped execution review rejected")
        item = dict(row)
        reviewer = item.pop("reviewed_by", None)
        requester = item.pop("requested_by", None)
        actor = reviewer if authorize else requester
        item["independent"] = bool(actor) and not same_actor(actor, user.user_id)
        items.append(item)
    return {**result, "items": items, "read_only": True}
