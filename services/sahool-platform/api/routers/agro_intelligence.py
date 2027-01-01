"""api/routers/agro_intelligence.py — نقاط ذكاء النظام الزراعيّ-البيئيّ (agro-ecosystem).

غلافٌ رفيع (نمط P0) يعرض النوى النقيّة المُختبَرة عبر HTTP: تحويل الطلب إلى مدخلات النواة
ثمّ تسلسل المخرَج (dataclass ⇐ dict). `tenant_id` يُؤخَذ من المستخدم المُصادَق (لا من جسم
الطلب) حفظاً لعزل المستأجِر؛ وأمر العمل الكيميائيّ يُفحَص مقابل توصيةٍ مُخزَّنة وسلسلتها.

النقاط (كلّها POST تحت /api/v1):
  • /agro/crop-risk                     ⇐ core.crop_risk
  • /agro/plant-soil-feedback           ⇐ core.soil_feedback_proxy (محرّك PSFI)
  • /agro/plant-soil-feedback/trend     ⇐ core.soil_feedback_trend
  • /agro/crop-rotation                 ⇐ core.crop_rotation_intelligence
  • /agro/season-comparison             ⇐ core.season_comparison
  • /agro/decision-playbook             ⇐ core.decision_playbook (يركّب السلسلة)
      - مع ``field_id``: مربوط بالحقل — إشارات الطقس يشتقّها الخادم من weather-service
        (W1-17)، ولا يقبل إشارات طقس من الطلب.
      - بلا ``field_id``: أداة «ماذا لو» (what-if) موسومة بإشارات يُدخِلها المستدعي.
  • /work-orders/from-recommendation    ⇐ core.work_order_from_recommendation (FOES)
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from core.crop_risk import assess_crop_risk
from core.crop_rotation_intelligence import SeasonCrop, assess_rotation
from core.decision_playbook import PlaybookContext, build_playbook
from core.product_registration import screen_registration
from core.season_comparison import SeasonMetrics, compare_seasons
from core.soil_feedback_proxy import SoilFeedbackInputs, assess_plant_soil_feedback
from core.soil_feedback_trend import SeasonFeedback, analyze_feedback_trend
from core.weather_signals import WeatherSignal
from core.work_order_from_recommendation import (
    CHEMICAL_WO_TYPES,
    classify_recommendation,
    stored_recommendation_authorizes,
)
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from api.api_models import WorkOrderLineageRefs
from api.command_store import CommandStore
from api.idempotency import WriteInProgress, _idem_key, _idempotent, request_digest
from api.platform_runtime import (
    _assert_field_in_tenant,
    _emit_domain_event,
    get_current_user,
    get_pool,
    require_permission,
    tenant_connection,
)

router = APIRouter()
logger = logging.getLogger("sahool.agro_intelligence")


# ════════════════════════════════════════════════════════════
# نماذج الطلب (Pydantic v2)
# ════════════════════════════════════════════════════════════
class CropRiskRequest(BaseModel):
    """مدخلات تقييم خطر المحصول."""

    crop: str
    disease_risk_score: float = 0.0
    heat_stress_hours: int = 0
    frost_risk_hours: int = 0
    humidity_avg_percent: float | None = None


class SoilFeedbackInputsRequest(BaseModel):
    """مؤشّرات إدارة الحقل (proxies) — كلّها اختياريّة (None = إشارة غير معروفة)."""

    rotation_diversity: float | None = None
    legume_ratio: float | None = None
    cover_crop_ratio: float | None = None
    host_repeat_risk: float | None = None
    organic_matter_additions_per_yr: float | None = None
    tillage_intensity: float | None = None
    soil_organic_carbon_pct: float | None = None
    salinity_ds_m: float | None = None
    disease_incidents_recent: int | None = None
    synthetic_fertilizer_intensity: float | None = None

    def to_core(self) -> SoilFeedbackInputs:
        return SoilFeedbackInputs(**self.model_dump())


class SeasonFeedbackInputRequest(BaseModel):
    """موسم واحد لتحليل الاتّجاه: معرّفه + مؤشّرات إدارته."""

    season_id: str
    inputs: SoilFeedbackInputsRequest


class FeedbackTrendRequest(BaseModel):
    """سلسلة مواسم زمنيّة (الأقدم → الأحدث) لتحليل اتّجاه التغذية الراجعة."""

    seasons: list[SeasonFeedbackInputRequest] = Field(default_factory=list)


class SeasonCropRequest(BaseModel):
    """زراعة موسم واحد في تاريخ الدورة الزراعيّة."""

    season_id: str
    crop_id: str
    crop_family: str | None = None
    is_legume: bool = False
    is_cover_crop: bool = False
    intercropped_with: list[str] = Field(default_factory=list)


class CropRotationRequest(BaseModel):
    """تاريخ الدورة الزراعيّة (الأقدم → الأحدث)."""

    history: list[SeasonCropRequest] = Field(default_factory=list)


class SeasonMetricsRequest(BaseModel):
    """مقاييس موسم واحد (كلّها اختياريّة)."""

    season_id: str
    crop_id: str
    kc_mid: float | None = None
    yield_t_ha: float | None = None
    water_used_m3: float | None = None
    ndvi_peak: float | None = None
    et0_total_mm: float | None = None
    water_use_efficiency: float | None = None
    # المساحة المزروعة (هـ): بدونها يُوصَف الماء الكلّيّ (م³) بلا حكم؛ معها يُطبَّع إلى م³/هـ.
    area_ha: float | None = Field(default=None, gt=0)

    def to_core(self) -> SeasonMetrics:
        return SeasonMetrics(**self.model_dump())


class SeasonComparisonRequest(BaseModel):
    """موسمان للمقارنة (الحاليّ مقابل السابق) — لنفس المحصول؛ المختلفان ⇒ comparable=False."""

    current: SeasonMetricsRequest
    previous: SeasonMetricsRequest


class WeatherSignalRequest(BaseModel):
    """إشارة طقس مُولَّدة (نوعها وثقتها وحمولتها)."""

    signal_type: str
    confidence_score: float = 1.0
    payload: dict = Field(default_factory=dict)


class DecisionPlaybookRequest(BaseModel):
    """سياق بناء Playbook القرار — يركّب إشارات الطقس + مخاطر المحصول + التغذية الراجعة.

    ``field_id`` يجعل الدليل مربوطاً بالحقل: الطقس من weather-service لا من الطلب، فيُرفَض
    ``weather_signals`` و``crop_risk_inputs`` (مدخلات طقس من الواجهة) و``crop`` المخالف
    لمحصول الحقل بـ422. بلا ``field_id`` يبقى أداة what-if موسومة (W1-17 / weather-2).
    """

    field_id: str | None = Field(default=None, min_length=1, max_length=128)
    crop: str | None = None
    weather_signals: list[WeatherSignalRequest] = Field(default_factory=list)
    crop_risk_inputs: CropRiskRequest | None = None
    soil_feedback_inputs: SoilFeedbackInputsRequest | None = None
    recommendation_ar: str | None = None


class WorkOrderFromRecommendationRequest(WorkOrderLineageRefs):
    """توصية + الحقل المستهدَف؛ المستأجِر يُؤخَذ من المستخدم المُصادَق."""

    field_id: str
    recommendation: dict = Field(default_factory=dict)
    # G3 (F-D06): خطوة صريحة — مهمّة حقل من أمر العمل، خلف WORK_ORDER_FIELD_TASK_LINK_ENABLED.
    create_field_task: bool = False


# ════════════════════════════════════════════════════════════
# النقاط (thin adapters)
# ════════════════════════════════════════════════════════════
@router.post("/api/v1/agro/crop-risk")
def crop_risk_endpoint(req: CropRiskRequest, user: UserSchema = Depends(get_current_user)):
    """يقيّم مخاطر المحصول (مرض فطريّ/إجهاد حراريّ/ضرر صقيع) من إشارات الطقس."""
    risks = assess_crop_risk(
        req.crop,
        disease_risk_score=req.disease_risk_score,
        heat_stress_hours=req.heat_stress_hours,
        frost_risk_hours=req.frost_risk_hours,
        humidity_avg_percent=req.humidity_avg_percent,
    )
    return {"crop": req.crop, "risks": [asdict(r) for r in risks]}


@router.post("/api/v1/agro/plant-soil-feedback")
def plant_soil_feedback_endpoint(
    req: SoilFeedbackInputsRequest, user: UserSchema = Depends(get_current_user)
):
    """يقدّر التغذية الراجعة نبات-تربة (PSFI) من مؤشّرات الإدارة (بلا مختبر ميكروبيّ)."""
    return asdict(assess_plant_soil_feedback(req.to_core()))


@router.post("/api/v1/agro/plant-soil-feedback/trend")
def plant_soil_feedback_trend_endpoint(
    req: FeedbackTrendRequest, user: UserSchema = Depends(get_current_user)
):
    """يحلّل اتّجاه التغذية الراجعة نبات-تربة عبر المواسم (محسّن/متراجع/ثابت + المحرّكات)."""
    history = [
        SeasonFeedback(
            season_id=s.season_id, feedback=assess_plant_soil_feedback(s.inputs.to_core())
        )
        for s in req.seasons
    ]
    return asdict(analyze_feedback_trend(history))


@router.post("/api/v1/agro/crop-rotation")
def crop_rotation_endpoint(req: CropRotationRequest, user: UserSchema = Depends(get_current_user)):
    """يقيّم جودة الدورة الزراعيّة (تنوّع/بقوليات/تكرار العائل) واتّجاه التغذية الراجعة."""
    history = [
        SeasonCrop(
            season_id=c.season_id,
            crop_id=c.crop_id,
            crop_family=c.crop_family,
            is_legume=c.is_legume,
            is_cover_crop=c.is_cover_crop,
            intercropped_with=tuple(c.intercropped_with),
        )
        for c in req.history
    ]
    return asdict(assess_rotation(history))


@router.post("/api/v1/agro/season-comparison")
def season_comparison_endpoint(
    req: SeasonComparisonRequest, user: UserSchema = Depends(get_current_user)
):
    """يقارن موسمين (الحاليّ مقابل السابق) ويُظهِر اتّجاه الغلّة وكفاءة استخدام الماء."""
    return compare_seasons(req.current.to_core(), req.previous.to_core())


@router.post("/api/v1/agro/decision-playbook")
async def decision_playbook_endpoint(
    req: DecisionPlaybookRequest, user: UserSchema = Depends(get_current_user)
):
    """يبني Playbook قرار قابل للتفسير (ماذا أفعل اليوم/أتجنّب/متى أراجع/متى أُصعّد).

    يركّب السلسلة: إشارات الطقس + مخاطر المحصول (من إدخالاتها) + التغذية الراجعة
    نبات-تربة (من مؤشّراتها) ⇐ حُكم واحد مُهيكَل.

    W1-17: مع ``field_id`` يُبنى الدليل على طقس الحقل من weather-service (خطّة العمليّات،
    الإجهاد الحراريّ، خطر الأمراض) مع ``weather_snapshot_id``، ولا يُقبَل طقس من الطلب.
    بلا ``field_id`` يبقى أداة what-if: ``mode="what_if"`` و``weather_signals_source=
    "caller_supplied"`` — فلا يُقرأ ناتجه كأنّه قرار الحقل.
    """
    if req.field_id is not None:
        return await _field_bound_playbook(req, user)

    signals = tuple(
        WeatherSignal(
            signal_type=s.signal_type, confidence_score=s.confidence_score, payload=s.payload
        )
        for s in req.weather_signals
    )
    crop_risks: tuple = ()
    if req.crop_risk_inputs is not None:
        cri = req.crop_risk_inputs
        crop_risks = tuple(
            assess_crop_risk(
                cri.crop,
                disease_risk_score=cri.disease_risk_score,
                heat_stress_hours=cri.heat_stress_hours,
                frost_risk_hours=cri.frost_risk_hours,
                humidity_avg_percent=cri.humidity_avg_percent,
            )
        )
    soil_feedback = (
        assess_plant_soil_feedback(req.soil_feedback_inputs.to_core())
        if req.soil_feedback_inputs is not None
        else None
    )
    ctx = PlaybookContext(
        crop=req.crop,
        weather_signals=signals,
        crop_risks=crop_risks,
        soil_feedback=soil_feedback,
        recommendation_ar=req.recommendation_ar,
    )
    return {
        **asdict(build_playbook(ctx)),
        "mode": "what_if",
        "weather_signals_source": "caller_supplied",
        "weather_snapshot_id": None,
    }


async def _persist_work_order(
    user: UserSchema, wo: dict, idem: str | None = None, *, needs_field_task: bool = False
) -> str | None:
    """يُثبّت أمر العمل المُشتقّ (INSERT INTO work_orders) ثمّ يُصدِر WORK_ORDER_CREATED.

    persist-first: نُدرِج الصفّ فعليّاً (جدول v75، ضمن سياق RLS عبر tenant_connection
    وWITH CHECK يفرض المستأجِر) ثمّ — **فقط لأنّ صفّاً صار موجوداً** — نُصدِر الحدث عبر
    الـoutbox ضمن نفس المعاملة (مرآة _persist_recommendation). «لا أحداث مُخترَعة»: لا حدث بلا تثبيت.

    يُرجِع work_order_id، أو None إن تعذّر التثبيت (best-effort). ``needs_field_task``: معه مهمّة حقل
    ⇒ حقلٌ لا يكتب عليه المستخدم تحت نطاق المزرعة 403 قبل حفظ أيّ شيء.
    """
    from api.farm_scope import refuse_unwritable_field
    from api.routers.tasks import work_order_field_task_link_enabled

    try:
        async with tenant_connection(user) as conn:
            await _assert_field_in_tenant(conn, wo["field_id"])
            if needs_field_task and work_order_field_task_link_enabled():
                await refuse_unwritable_field(conn, user, wo["field_id"])

            async def create():
                row = await conn.fetchrow(
                    """INSERT INTO work_orders
                           (tenant_id, field_id, wo_type, status, recommendation_id, payload)
                       VALUES ($1::uuid, $2, $3, $4, $5, $6::jsonb)
                       RETURNING work_order_id""",
                    str(user.tenant_id),
                    wo["field_id"],
                    wo["wo_type"],
                    wo["status"],
                    wo.get("recommendation_id"),
                    json.dumps(wo.get("payload") or {}, ensure_ascii=False, default=str),
                )
                work_order_id = str(row["work_order_id"])
                # الحدث يُصدَر فقط بعد نجاح الإدراج (صفّ حقيقيّ موجود). best-effort افتراضاً
                # (WORK_ORDER_CREATED ليس في CRITICAL_EVENT_TYPES) فلا يكسر فشلُ الإصدار الكتابةَ.
                await _emit_domain_event(
                    conn,
                    user,
                    "WORK_ORDER_CREATED",
                    "work_order",
                    work_order_id,
                    {k: wo.get(k) for k in ("field_id", "wo_type", "status", "recommendation_id")},
                )
                return {"work_order_id": work_order_id}

            if isinstance(idem, str):
                import uuid

                command_id = str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL, f"work-order:{user.tenant_id}:{user.user_id}:{idem}"
                    )
                )
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", command_id
                )
                # بصمة أمر العمل المُشتقّ تُخزَّن مع الأمر ويقارنها _idempotent (409 عند
                # الاختلاف) — بدل مقارنة الحمولة كاملةً هنا (T6).
                result = await _idempotent(
                    CommandStore(get_pool(), conn=conn),
                    command_id,
                    create,
                    command_type="work_order.from_recommendation",
                    actor_id=str(user.user_id),
                    tenant_id=str(user.tenant_id),
                    payload=wo,
                    request_digest=request_digest(wo),
                )
            else:
                result = await create()
            return result["work_order_id"]
    except HTTPException as exc:
        if exc.status_code in {403, 404, 409} or isinstance(exc, WriteInProgress):
            raise
        logger.warning("work_order persistence unavailable: %s", exc.status_code)
        return None
    except Exception:  # noqa: BLE001 — تثبيت/تدقيق أفضل-جهد لا يكسر المسار
        logger.warning("work_order persist/audit failed (best-effort)", exc_info=True)
        return None


@router.post("/api/v1/work-orders/from-recommendation")
async def work_order_from_recommendation_endpoint(
    req: WorkOrderFromRecommendationRequest,
    user: UserSchema = Depends(require_permission(Permission.ACTIVITY_PLAN)),
    idem: str | None = Depends(_idem_key),
    request: Request = None,
):
    """يحوّل توصية إلى أمر عمل (FOES) ويُثبّته ثمّ يُصدِر WORK_ORDER_CREATED.

    الصلاحية ``ACTIVITY_PLAN`` (مالك/مدير/مهندس زراعيّ): إنشاءُ أمر عملٍ مُثبَّت تخطيطٌ
    لعملٍ ميدانيّ، لا قراءة. كان المسار بـ``get_current_user`` وحده فكان المشاهِد والعامل
    يُنشئان أوامر عملٍ دائمة (تمرين المشرف ← المفتّش، ٢٠٢٦-١١-١٢).

    `inferred=false` إن تعذّر تحديد نوع أمر العمل (لا نخترع نوعاً) ⇒ لا تثبيت ولا حدث، و
    ``classification`` يقول لماذا (نصٌّ منفيّ، نوعٌ كيميائيّ بلا ``wo_type`` صريح…). الرشّ
    والتسميد يمرّان ببوّابة السلسلة الكيميائيّة (422 ``CHEMICAL_LINEAGE_REQUIRED``). عند
    التحديد: يُدرَج صفّ work_orders فعليّاً (persist-first) ثمّ يُصدَر الحدث عبر outbox."""
    advice = await _verified_advice(req, user)
    wo, classification = _work_order_draft(req, user)
    if wo is not None and wo["wo_type"] in CHEMICAL_WO_TYPES:
        registry = getattr(request.app.state, "product_registrations", None) if request else None
        wo = await _chemical_lineage_gate(user, req, wo, registry)
    if wo is not None and advice:
        wo = {**wo, "payload": {**(wo.get("payload") or {}), **advice}}
    work_order_id = None
    if wo is not None:
        work_order_id = await _persist_work_order(
            user, wo, idem, needs_field_task=req.create_field_task
        )
    field_task = await _field_task_step(user, work_order_id, req.create_field_task)
    return {
        "inferred": wo is not None,
        "classification": classification,
        # persisted=true فقط حين أُدرِج صفّ فعليّاً (وأُصدِر حدثه). الاستنتاج بلا قاعدة
        # مفعّلة أو بفشل إدراج ⇒ inferred=true لكن persisted=false (صدق: لا ادّعاء تثبيت).
        "persisted": work_order_id is not None,
        "work_order_id": work_order_id,
        "work_order": wo,
        # G3 (F-D06): ما جرى لمهمّة الحقل (requested/created/replayed/task_id/reason) وسلسلة
        # المعرّفات توصية ⇐ قرار ⇐ أمر عمل ⇐ مهمّة. لا مهمّة بلا طلب صريح ورايةٍ مفعّلة.
        "field_task": field_task,
        "chain": None
        if wo is None
        else {
            "recommendation_id": wo.get("recommendation_id"),
            "decision_id": (wo.get("payload") or {}).get("decision_id"),
            "work_order_id": work_order_id,
            "task_id": field_task["task_id"],
        },
    }


# ════════════════════════════════════════════════════════════
# W1-17 — دليل القرار المربوط بالحقل (طقسٌ من weather-service لا من الطلب)
# ════════════════════════════════════════════════════════════
def _signal_dict(signal: WeatherSignal) -> dict:
    return {
        "signal_type": signal.signal_type,
        "confidence_score": signal.confidence_score,
        "payload": signal.payload,
    }


async def _field_bound_playbook(req: DecisionPlaybookRequest, user: UserSchema) -> dict:
    """W1-17: دليل قرار مربوط بالحقل — إشارات الطقس من weather-service حصراً.

    في آخر الملفّ كي لا تنزاح مراسي أسطر النقاط في ``platform_extraction_map.json``.
    """
    from core.authorization import has_permission

    if not has_permission(user, Permission.FIELD_VIEW):
        raise HTTPException(
            status_code=403,
            detail=f"الدور '{user.role.value}' لا يملك صلاحية '{Permission.FIELD_VIEW.value}'",
        )
    rejected = [
        name
        for name, present in (
            ("weather_signals", bool(req.weather_signals)),
            ("crop_risk_inputs", req.crop_risk_inputs is not None),
        )
        if present
    ]
    if rejected:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "FIELD_BOUND_WEATHER_IS_SERVER_DERIVED",
                "message_ar": "الدليل المربوط بالحقل يشتقّ الطقس من خدمة الطقس؛ "
                "لا تُرسَل إشارات طقس أو مخاطر محصول من الواجهة. استعمل وضع what-if بلا field_id.",
                "rejected_fields": rejected,
            },
        )

    from api.routers.field_workspace_weather import derive_field_weather_signals

    derived = await derive_field_weather_signals(user, req.field_id)
    field_crop = derived["crop"]
    # المحصول من الموسم النشط للحقل وحده؛ محصولٌ مرسَل لا يطابقه يُرفَض (ولو كان الحقل بلا محصول).
    # المطابقة بالاسم المُطبَّع/crop_id لا بالحروف: «Wheat» و«قمح» و«wheat» محصول واحد.
    if req.crop is not None and not _same_crop(req.crop, field_crop):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "FIELD_BOUND_CROP_MISMATCH",
                "message_ar": "المحصول المرسَل يخالف محصول الموسم النشط للحقل.",
                "field_crop": field_crop,
            },
        )
    signals = tuple(derived["signals"])
    soil_feedback = (
        assess_plant_soil_feedback(req.soil_feedback_inputs.to_core())
        if req.soil_feedback_inputs is not None
        else None
    )
    ctx = PlaybookContext(
        crop=field_crop,
        weather_signals=signals,
        soil_feedback=soil_feedback,
        recommendation_ar=req.recommendation_ar,
    )
    playbook = asdict(build_playbook(ctx))
    limitations = _field_bound_limitations(derived)
    if limitations:
        # الغياب يُقال في الدليل نفسه لا في حقل جانبيّ فقط: دليلٌ بلا محصول ليس دليلاً كاملاً.
        playbook["evidence"] = (
            *playbook["evidence"],
            *(item["message_ar"] for item in limitations),
        )
    return {
        **playbook,
        "limitations": limitations,
        "mode": "field_bound",
        "field_id": req.field_id,
        "crop": ctx.crop,
        "growth_stage": derived["growth_stage"],
        "weather_signals_source": "weather-service",
        "weather_snapshot_id": derived["weather_snapshot_id"],
        "weather_signals": [_signal_dict(s) for s in signals],
        "weather_unavailable": derived["unavailable"],
        "weather_sources": derived["sources"],
        "context_missing": derived["context_missing"],
        "stale_frames": derived["stale_frames"],
        "operation_plan_partial": derived["operation_plan_partial"],
    }


def _same_crop(sent: str, field_crop: str | None) -> bool:
    """Same crop after normalisation: crop_id when both resolve, else the normalised name."""
    from core.season_phenology import normalize_crop_name, resolve_crop_id

    if not field_crop:
        return False
    sent_id, field_id = resolve_crop_id(sent), resolve_crop_id(field_crop)
    if sent_id is not None and field_id is not None:
        return sent_id == field_id
    return normalize_crop_name(sent) == normalize_crop_name(field_crop) != ""


def _field_bound_limitations(derived: dict) -> list[dict]:
    """Named gaps in the field-bound playbook (no active crop/stage, stale spray frames)."""
    out: list[dict] = []
    missing = derived.get("context_missing") or []
    if "crop" in missing:
        out.append(
            {
                "code": "NO_ACTIVE_CROP",
                "message_ar": "لا محصول نشط مسجَّل للحقل: لم يُقيَّم الإجهاد الحراريّ "
                "ولا خطر المرض الخاصّ بالمحصول؛ سجّل الموسم النشط لاكتمال الدليل.",
            }
        )
    elif "growth_stage" in missing:
        out.append(
            {
                "code": "NO_GROWTH_STAGE",
                "message_ar": "مرحلة نموّ المحصول غير معروفة: عتبات الإجهاد الحراريّ "
                "الخاصّة بالمرحلة لم تُطبَّق.",
            }
        )
    if derived.get("stale_frames"):
        out.append(
            {
                "code": "STALE_WEATHER_FRAMES",
                "message_ar": "بعض ساعات خطّة الرشّ قراءات قديمة من الذاكرة المؤقّتة "
                "(تعذّر تحديثها)؛ لا تُعتمد نافذةً للرشّ.",
            }
        )
    return out


# ════════════════════════════════════════════════════════════
# G3 (F-D06) — أمر العمل ⇐ مهمّة حقل: خطوة صريحة خلف راية مُطفأة افتراضاً
# ════════════════════════════════════════════════════════════
# في آخر الملفّ كي لا تنزاح مراسي أسطر النقاط في ``platform_extraction_map.json``.
async def _field_task_step(user: UserSchema, work_order_id: str | None, requested: bool) -> dict:
    """يُنشئ مهمّة الحقل من أمر العمل المُثبَّت حين طُلِبت صراحةً، ويقول ما جرى.

    لا طلب ⇒ ``not_requested``؛ أمر عمل لم يُثبَّت ⇒ ``work_order_not_persisted``؛ وإلّا
    تتولّى ``create_field_task_from_work_order`` الراية والعزل واللاتكرار. 404/409 تُرفَع كما
    هي؛ تعذّر القاعدة لا يكسر جواب أمر العمل المُثبَّت بل يُعلَن ``unavailable``.
    """
    from api.routers.tasks import create_field_task_from_work_order

    answer = {"requested": requested, "created": False, "replayed": False, "task_id": None}
    if not requested:
        return {**answer, "reason": "not_requested"}
    if work_order_id is None:
        return {**answer, "reason": "work_order_not_persisted"}
    try:
        return await create_field_task_from_work_order(user, work_order_id)
    except HTTPException as exc:
        if exc.status_code in {403, 404, 409}:
            raise
        logger.warning("field task from work order unavailable: %s", exc.status_code)
    except Exception:  # noqa: BLE001 — أمر العمل مُثبَّت؛ المهمّة تُعلَن غير منشأة بصدق
        logger.warning("field task from work order failed", exc_info=True)
    return {**answer, "reason": "unavailable"}


# ── أمر العمل من توصية: النوع الصريح وبوّابة السلسلة الكيميائيّة ─────────────────────
#: نقصُ أيٍّ منها يمنع أمر رشّ/تسميد أيّاً كان وضع التدقيق (لا يُطفئه FII_CHEMICAL_LINEAGE_MODE).
_CHEMICAL_REQUIRED_REFS = ("season_id", "diagnosis_ref")


def _work_order_draft(req: WorkOrderFromRecommendationRequest, user: UserSchema):
    """(مسوّدة أمر العمل أو None، سبب التصنيف) — النوع الصريح يتقدّم، والنفي لا يُنتج إجراءً."""
    from core.work_order_from_recommendation import recommendation_to_work_order

    wo_type, classification = classify_recommendation(req.recommendation, req.wo_type)
    if wo_type is None:
        return None, classification
    wo = recommendation_to_work_order(
        req.recommendation, field_id=req.field_id, tenant_id=str(user.tenant_id), wo_type=wo_type
    )
    return wo, classification


def _lineage_ref(req: WorkOrderFromRecommendationRequest, name: str) -> str | None:
    value = getattr(req, name, None) or (req.recommendation or {}).get(name)
    return str(value).strip() or None if value is not None else None


async def _stored_recommendation(user: UserSchema, rec_id: str) -> dict | None:
    """أحدث صفّ ``recommendations`` للمستأجِر بهذا المعرّف (RLS + شرط مستأجِر صريح)."""
    async with tenant_connection(user) as conn:
        return await _read_stored_recommendation(conn, user, rec_id)


async def _read_stored_recommendation(conn, user: UserSchema, rec_id: str) -> dict | None:
    """Read the persisted scope on an already tenant-scoped transaction."""
    row = await conn.fetchrow(
        """SELECT field_id, crop, delivered, recommendation,
              (SELECT f.region FROM fields f WHERE f.tenant_id=recommendations.tenant_id
                AND f.field_id=recommendations.field_id) AS field_region
            FROM recommendations
            WHERE tenant_id = $1::uuid AND rec_id = $2
            ORDER BY created_at DESC NULLS LAST LIMIT 1""",
        str(user.tenant_id),
        rec_id,
    )
    if row is None:
        return None
    stored = dict(row)
    rec = stored.get("recommendation")
    if isinstance(rec, str):
        try:
            rec = json.loads(rec)
        except ValueError:
            rec = None
    stored["recommendation"] = rec if isinstance(rec, dict) else None
    return stored


async def _chemical_lineage_gate(
    user: UserSchema, req: WorkOrderFromRecommendationRequest, wo: dict, registry=None
) -> dict:
    """أمر رشّ/تسميد: توصيةٌ مُخزَّنة مُسلَّمة للمستأجِر نفسه وللحقل نفسه + سلسلة التشخيص.

    مرآة ``/pest-escalation``: ``audit_chemical_lineage`` عند حدّ ``work_order`` يُرفَق تقريره
    بالأمر، وفي وضع ``enforce`` تُرفَض أيّ مخالفة. وفوقه، بلا تعلّقٍ بالوضع: معرّف التوصية
    والموسم والتشخيص والمحصول لازمة، والتوصية يجب أن تكون صفّاً للمستأجِر بالحقل والمحصول
    نفسيهما. أيّ نقص ⇒ 422 ``CHEMICAL_LINEAGE_REQUIRED`` قبل أيّ كتابة."""
    from core.chemical_lineage import ChemicalBoundary, audit_chemical_lineage

    refs = {k: _lineage_ref(req, k) for k in ("season_id", "diagnosis_ref", "evidence_ref")}
    lineage = audit_chemical_lineage(
        field_id=wo["field_id"],
        season_id=refs["season_id"],
        diagnosis_ref=refs["diagnosis_ref"],
        evidence_ref=refs["evidence_ref"],
        tenant_id=str(user.tenant_id),
        boundary=ChemicalBoundary.WORK_ORDER,
    )
    violations = [f"MISSING_{k.upper()}" for k in _CHEMICAL_REQUIRED_REFS if not refs[k]]
    rec_id = wo.get("recommendation_id")
    if not rec_id:
        violations.append("MISSING_RECOMMENDATION_ID")
    if lineage.mode == "enforce" and not lineage.compliant:
        violations += [v for v in lineage.violations if v not in violations]
    crop = _lineage_ref(req, "crop")
    if not violations:
        try:
            stored = await _stored_recommendation(user, str(rec_id))
        except Exception:  # noqa: BLE001 — لا تحقّق ⇒ لا أمر كيميائيّ (فشلٌ مغلق)
            logger.warning("chemical work order: stored recommendation unreadable", exc_info=True)
            raise HTTPException(
                status_code=503, detail={"code": "CHEMICAL_LINEAGE_UNVERIFIABLE"}
            ) from None
        if stored is None:
            violations.append("RECOMMENDATION_NOT_FOUND")
        else:
            if not stored.get("delivered"):
                violations.append("RECOMMENDATION_NOT_DELIVERED")
            if not stored_recommendation_authorizes(stored.get("recommendation"), wo["wo_type"]):
                violations.append("RECOMMENDATION_DOES_NOT_AUTHORIZE_WO_TYPE")
            if not stored.get("field_id"):
                # A field-less row is not a recommendation for THIS field: it cannot
                # authorize a chemical order on whichever field the request names.
                violations.append("RECOMMENDATION_FIELD_UNBOUND")
            elif str(stored["field_id"]) != str(wo["field_id"]):
                violations.append("RECOMMENDATION_FIELD_MISMATCH")
            stored_crop = (stored.get("crop") or "").strip() or None
            if crop and stored_crop and crop.lower() != stored_crop.lower():
                violations.append("RECOMMENDATION_CROP_MISMATCH")
            crop = stored_crop or crop
            if not crop:
                violations.append("MISSING_CROP")
    if violations:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "CHEMICAL_LINEAGE_REQUIRED",
                "violations": violations,
                "chemical_lineage_audit": lineage.to_dict(),
            },
        )
    lineage_payload = {**refs, "crop": crop, "chemical_lineage_audit": lineage.to_dict()}
    if wo["wo_type"] == "spraying":
        # A delivered recommendation establishes intent only. Neither its JSON nor
        # client claims establish current product registration for this crop/region.
        lineage_payload["product_approval"] = {
            "status": "unverified",
            "reason": "product_registry_unavailable",
            "execution_authorized": False,
            "warning_ar": (
                "أمر الرش للتخطيط فقط. تعذّر التحقق من اعتماد المنتج للمحصول والمنطقة "
                "وسريان التسجيل في تاريخ الاستخدام. لا تعتمد هذا الأمر تصريحًا للتنفيذ."
            ),
        }
        if registry is not None:
            try:
                lineage_payload["product_approval"] = screen_registration(
                    registry,
                    stored,
                    str(user.tenant_id),
                    wo.get("payload") or {},
                    datetime.now(UTC).date(),
                )
            except ValueError as exc:
                raise HTTPException(
                    422, {"code": "PRODUCT_REGISTRATION_REQUIRED", "reason": str(exc)}
                ) from exc
    return {**wo, "payload": {**(wo.get("payload") or {}), **lineage_payload}}


async def _verified_advice(req: WorkOrderFromRecommendationRequest, user: UserSchema) -> dict:
    """ADR-0055: توصيةٌ تستشهد بنصيحة المستشار لا تصير أمر عمل إلّا بإيصالٍ يؤكّده المالك.

    يُعيد الإيصال وختمه ليُحفَظا في حمولة الأمر، و``{}`` لتوصيةٍ لا تستشهد بنصيحة، ويرفض
    (422/503) قبل أيّ كتابة ما عدا ذلك."""
    from api.decision_service_client import cited_advice

    advice = await cited_advice(
        req.recommendation,
        user=user,
        field_id=req.field_id,
        beside=req.beside("recommendation"),
    )
    return advice or {}
