"""api/routers/irrigation_mpc.py — نقطة متحكّم الريّ الهرميّ المعجميّ (Lexicographic MPC).

المساران `/plan` و`/simulate` يقبلان حقائق العميل، ولذلك يعيدان محاكاة فقط ولا
يُصدران مرشّحاً محكوماً، حتى عند قراءة استنزاف البداية من `water_ledger`.
مصدر Dr الخادمي لا يغيّر مصدر TAW والطقس وبقيّة حقائق العميل.

`tenant_id` من المستخدم المُصادَق (لا من الجسم) — عزل المستأجِر. الحساب نقيّ فيُختبَر
باستدعاء المعالِج.

غياب `initial_depletion_mm` في `/plan` يسمح بقراءة Dr كبداية للمحاكاة فقط؛
وغياب صفّ الدفتر ⇒ **blocked** (لا اختلاق Dr=0).
حدود صارمة على العقد (422 على القيم السالبة/خارج المدى).

**P1.1c-b (مصدرة الحقائق الخادميّة + فصل المسارات):** مساران منفصلان —
`POST /api/v1/irrigation/mpc/simulate` (حقائق يدويّة، scenario، لا يُصدِر أبداً) و
`POST /api/v1/fields/{field_id}/irrigation/mpc/recommendation` (توصية عمليّة: **لا حقائق
عميل** — كلُّها من `resolve_canonical_water_state`؛ نقص أيّ دليل ⇒ blocked بسببٍ مُسمّى؛
تحقّق ملكيّة الحقل؛ بصماتُ لقطة المُنتِج نفسِه). المسار القديم `/plan` يبقى للتوافق.

**والوصلُ تمّ:** كان مصدرا التربة والطقس هنا `return None` بلا شرط، فتُرجِع هذه النقطةُ
`insufficient_ground_truth` **دائماً** ولا تُختبَر إلّا بحقن — أي أنّ البابَ المُحكَم كان
مقفلاً بنيويّاً والمفتوحَ الوحيدَ هو `/plan` الذي لا يفحص شيئاً. المُنتِجُ القانونيّ كان
قائماً ويستهلكه المسارُ الساعيُّ فعلاً، فوُصِل بالمستهلِك المُعطَّل.
**ويبقى غيرَ مقيس:** شهادةُ PostgreSQL للسلسلة حتّى outcome.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from core.authorization import Permission, has_permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.canonical_water_state import CanonicalWaterState, resolve_canonical_water_state
from api.canonical_well_capability import (
    AQUIFER_ALLOCATION_UNVERIFIED,
    evaluate_water_salinity_gate,
)
from api.connection_lease import TenantConnectionLease
from api.farm_scope import refuse_ungranted_write
from api.irrigation_models import ReconcileIrrigationRunRequest
from api.irrigation_mpc import ForecastDay
from api.irrigation_runtime_orchestrator import orchestrate_irrigation_recommendation
from api.irrigation_source_binding import (
    AquiferPlanBudget,
    approved_aquifer_plan_budget,
    aquifer_allocation_blocker,
    aquifer_depth_cap_mm,
    resolve_active_bindings,
    summarize_blend_water_quality,
)
from api.lexicographic_irrigation_mpc import solve_lexicographic_irrigation
from api.lexicographic_mpc_bridge import bridge_enabled, emit_mpc_candidate
from api.platform_runtime import get_current_user, require_permission, tenant_connection
from api.water_ledger_compute import last_entry_day
from shared.agronomy.numeric_validation import FiniteNumber, FiniteNumericInput

router = APIRouter()
logger = logging.getLogger("sahool.irrigation_mpc")


class ForecastDayIn(BaseModel):
    # حدود صارمة على العقد (422 مبكّراً بدل تمرير قيم فيزيائيّة غير قانونيّة للنواة).
    et0_mm: FiniteNumber = Field(ge=0)
    kc: FiniteNumber = Field(ge=0)
    rain_mm: FiniteNumber = Field(default=0.0, ge=0)
    runoff_mm: FiniteNumber = Field(default=0.0, ge=0)


class MpcPlanRequest(FiniteNumericInput):
    """مدخلات خطّة الريّ المعجميّة.

    جميع هذه المدخلات للمحاكاة فقط. عند غياب `initial_depletion_mm` يُقرأ Dr من
    `water_ledger` كبداية للمحاكاة، ويُحجب الحساب إن غاب صفّ الدفتر. مدخلات TAW والطقس
    تبقى حقائق عميل، ولا يُسمح بإصدار مرشّح منها. الحدود أدناه تُفرَض بـ422.
    """

    field_id: str = Field(min_length=1)
    forecast: list[ForecastDayIn] = Field(min_length=1)
    taw_mm: FiniteNumber = Field(gt=0)
    raw_fraction: FiniteNumber = Field(default=0.5, gt=0, le=1)
    initial_depletion_mm: FiniteNumber | None = Field(default=None, ge=0)  # مُمرَّراً ⇒ محاكاة
    season_id: str | None = None
    crop: str | None = None
    growth_stage: str | None = None
    yield_floor_ratio: FiniteNumber | None = Field(default=None, ge=0, le=1)
    max_application_mm: FiniteNumber | None = Field(default=None, ge=0)
    season_budget_mm: FiniteNumber | None = Field(default=None, ge=0)
    water_price_per_m3: FiniteNumber | None = Field(default=None, ge=0)
    depletion_confidence: FiniteNumber | None = Field(default=None, ge=0, le=1)
    submit: bool = False  # Legacy compatibility: simulation submissions are rejected.


async def _latest_ledger_depletion(user: UserSchema, field_id: str) -> float | None:
    """أحدث استنزاف Dr من water_ledger بعد التحقّق من رؤية الحقل تحت RLS/farm_scope."""
    try:
        async with tenant_connection(user) as conn:
            row = await conn.fetchrow(
                "SELECT wl.depletion_mm FROM water_ledger wl INNER JOIN fields f "
                "ON f.field_id = wl.field_id AND f.tenant_id = wl.tenant_id WHERE wl.field_id=$1 "
                "AND wl.ledger_date<=$2 AND (wl.ledger_date<$2 OR COALESCE(wl.depletion_mm, NULLIF(wl.irrigation_mm, 0), NULLIF(wl.rain_mm, 0)) IS NOT NULL) "
                "ORDER BY wl.ledger_date DESC LIMIT 1",
                field_id,
                last_entry_day(),
            )
        return None if row is None or row["depletion_mm"] is None else float(row["depletion_mm"])
    except Exception:  # قراءة دفاعيّة — لا نفشل النقطة على غياب/عطل الدفتر
        logger.warning("water_ledger read failed for field=%s", field_id, exc_info=True)
        return None


async def _applied_water(user: UserSchema, field_id: str) -> dict:
    """Whether the stored balance holds the field's water: said beside every amount built on it."""
    from api.water_ledger_auto import applied_water_facts

    try:
        async with tenant_connection(user) as conn:
            return await applied_water_facts(conn, field_id)
    except Exception:
        logger.warning("applied water read failed for field=%s", field_id, exc_info=True)
        return {"applied_water_status": "unreadable", "applied_water_hold": None}


@router.post("/api/v1/irrigation/mpc/plan")
async def irrigation_mpc_plan(
    req: MpcPlanRequest, user: UserSchema = Depends(get_current_user)
) -> dict:
    tenant_id = user.tenant_id
    # The entire request remains a simulation, including when only Dr is server-owned.
    manual_depletion = req.initial_depletion_mm is not None
    if manual_depletion:
        depletion = float(req.initial_depletion_mm)  # حقيقة عميل ⇒ محاكاة
        depletion_source = "request_simulation"
    else:
        ledger_dr = await _latest_ledger_depletion(user, req.field_id)
        if ledger_dr is None:
            # fail-closed: لا استنزاف مرجعيّ ⇒ لا صفر مُختلَق ولا قرار قابل للإرسال.
            return {
                "status": "blocked",
                "reason": "no_ground_truth_depletion",
                "field_id": req.field_id,
                "detail": (
                    "لا استنزاف Dr مرجعيّ من water_ledger لهذا الحقل؛ لا يُختلَق صفر لقرار "
                    "قابل للإرسال. شغّل عامل ميزان الماء، أو مرّر initial_depletion_mm صراحةً "
                    "كمحاكاة (لا تُصدَر مرشّحاً محكوماً)."
                ),
            }
        depletion = ledger_dr
        depletion_source = "water_ledger"

    decision = solve_lexicographic_irrigation(
        forecast=[
            ForecastDay(et0_mm=d.et0_mm, kc=d.kc, rain_mm=d.rain_mm, runoff_mm=d.runoff_mm)
            for d in req.forecast
        ],
        taw_mm=req.taw_mm,
        raw_fraction=req.raw_fraction,
        initial_depletion_mm=depletion,
        tenant_id=tenant_id,
        field_id=req.field_id,
        season_id=req.season_id,
        crop=req.crop,
        growth_stage=req.growth_stage,
        yield_floor_ratio=req.yield_floor_ratio,
        max_application_mm=req.max_application_mm,
        season_budget_mm=req.season_budget_mm,
        water_price_per_m3=req.water_price_per_m3,
        depletion_confidence=req.depletion_confidence,
        data_degraded=False,
    )

    out: dict = {
        "decision": decision.to_dict(),
        "depletion_source": depletion_source,
        "mode": "simulation",
        "execution_allowed": False,
        "recommendation_only": True,
        **({} if manual_depletion else await _applied_water(user, req.field_id)),
    }

    if req.submit:
        out["emit"] = {
            "status": "rejected_simulation",
            "detail": (
                "لا يُصدَر مرشّح محكوم من محاكاة. استخدم مسار التوصية الخادمي الذي "
                "يتحقق من جميع الحقائق؛ قراءة Dr من water_ledger وحدها لا تكفي."
            ),
        }
    return out


@router.get("/api/v1/irrigation/mpc/capabilities")
async def irrigation_mpc_capabilities(user: UserSchema = Depends(get_current_user)) -> dict:
    """شفافيّة القدرات المُنمذَجة/المُؤجَّلة — لا حساب."""
    from api.lexicographic_irrigation_mpc import (
        MODELED_CAPABILITIES,
        NOT_MODELED,
        SOLVER_VERSION,
    )

    return {
        "solver_version": SOLVER_VERSION,
        "modeled_capabilities": list(MODELED_CAPABILITIES),
        "not_modeled": list(NOT_MODELED),
        "execution_allowed": False,
        "recommendation_only": True,
    }


# ═══════════════════ P1.1c-b: مصدرة الحقائق الخادميّة + فصل المسارات ═══════════════════
# التوصية العمليّة تُبنى **فقط** من حقائق SoR خادميّاً (لا حقائق عميل)، ومن **لقطةٍ
# واحدة متّسقة**: `resolve_canonical_water_state` يُصدِر الاستنزافَ والمرحلة وTAW/RAW
# والتنبّؤ معاً ببصماتها. نقصُ أيّ دليل ⇒ **blocked** بسببٍ يُسمّي الناقص (لا تلفيق)،
# و`operational_eligible=False` ⇒ blocked أيضاً: حكمُ المُنتِج على صلاحيّة لقطتِه
# للتشغيل، وتجاهلُه يُعيد ما أُزيل من `/plan` — سلطةً أقوى من دليلها.


async def _field_belongs_to_tenant(user: UserSchema, field_id: str) -> bool:
    """تحقّق ملكيّة الحقل للمستأجِر (RLS يحصر النطاق). fail-closed عند تعذّر القراءة."""
    try:
        async with tenant_connection(user) as conn:
            row = await conn.fetchrow("SELECT 1 FROM fields WHERE field_id=$1", field_id)
        return row is not None
    except Exception:
        logger.warning("fields ownership read failed for field=%s", field_id, exc_info=True)
        return False  # fail-closed: لا نؤكّد الملكيّة ⇒ نمنع


@dataclass(frozen=True)
class BudgetedCanonicalWater:
    """حالةُ ماءٍ قانونيّة لحقلٍ على بئر، ومعها ميزانيّةُ الخزّان المعتمدة التي تسقف خطّته.

    لا تُعاد إلّا لحقلٍ كان سيُحجَب بـ``AQUIFER_ALLOCATION_UNVERIFIED`` ووُجِدت له حصّةٌ
    معتمدة تغطّي نافذة الخطّة كاملةً؛ وكلُّ حقلٍ آخر يتلقّى الحالةَ نفسَها كما كان.
    """

    state: CanonicalWaterState
    aquifer_budget: AquiferPlanBudget
    area_ha: float


async def _approved_aquifer_budget(
    conn, user: UserSchema, field_id: str, start: datetime, end: datetime
) -> AquiferPlanBudget | None:
    """الحصّةُ المعتمدة لنافذة الخطّة، أو None. fail-closed: تعذُّرُ القراءة = لا حصّة."""
    try:
        return await approved_aquifer_plan_budget(
            conn, tenant_id=user.tenant_id, field_id=field_id, start=start, end=end
        )
    except Exception:
        logger.warning("aquifer budget read failed for field=%s", field_id, exc_info=True)
        return None


async def _well_gate(
    conn,
    user: UserSchema,
    field_id: str,
    *,
    start: datetime,
    end: datetime,
    season_id: str | None = None,
) -> tuple[dict | None, AquiferPlanBudget | None]:
    """بوّابةُ الخزّان المشترك: ``(حمولةُ حجب، حصّةٌ معتمدة)``.

    حقلُ البئر لا يُحجَب إذا غطّت حصّةٌ **معتمدة** نافذتَه كلَّها — وتلك الحصّةُ تسقف خطّته
    عندئذٍ. ودونها (لا ميزانيّة · ميزانيّةٌ مُعلَنةٌ اصطناعيّة · فجوة · حقلٌ ملتبس) يبقى
    ``AQUIFER_ALLOCATION_UNVERIFIED`` كما كان.
    """
    blocker = await aquifer_allocation_blocker(
        conn, field_id, tenant_id=user.tenant_id, start=start, end=end, season_id=season_id
    )
    if blocker == AQUIFER_ALLOCATION_UNVERIFIED:
        budget = await _approved_aquifer_budget(conn, user, field_id, start, end)
        if budget is not None:
            return None, budget
    if blocker:
        return {"status": "blocked", "reason": blocker, "field_id": field_id}, None
    return None, None


async def _source_canonical_water(
    user: UserSchema, field_id: str, horizon_days: int
) -> CanonicalWaterState | BudgetedCanonicalWater | dict | None:
    """حالةُ الماء القانونيّة: مصدرُ TAW/RAW والتنبّؤ والاستنزاف معاً.

    حلّت محلّ `_source_soil_capacity` و`_source_forecast_horizon` اللتين كانتا
    `return None` **بلا شرط**، فكانت هذه النقطةُ المُحكَمة تُرجِع
    `insufficient_ground_truth` دائماً ولا تُختبَر إلّا بحقنٍ في الاختبارات — أي أنّ
    البابَ المُحكَم كان مقفلاً بنيويّاً والبابُ الوحيدُ المفتوح هو الذي لا يفحص شيئاً.

    والمُنتِجُ لم يُبنَ هنا: `resolve_canonical_water_state` قائمٌ ويستهلكه المسارُ
    الساعيُّ فعلاً عبر `irrigation_runtime_orchestrator`. المطلوبُ كان وصلَ المُنتِج
    القائم بالمستهلِك المُعطَّل لا مصدراً جديداً.

    ومصدرٌ **واحد** لا ثلاثة: TAW والتنبّؤ والاستنزاف تُشتقّ من لقطةٍ واحدة متّسقة
    ببصماتها، فلا يُركَّب قرارٌ من مصادر التقطت لحظاتٍ مختلفة.

    حقلُ بئرٍ له حصّةٌ معتمدة تغطّي نافذة الخطّة يُعاد ``BudgetedCanonicalWater`` (الحالة +
    الحصّة + مساحة الحقل)، فيُسقَف حجمُ الخطّة بالمتبقّي منها.
    """
    # PERF-09: read-only block; the connection is returned during the upstream weather calls
    # and the well gate below reads its rows after them.
    async with TenantConnectionLease(lambda: tenant_connection(user)) as conn:
        now = datetime.now(UTC)
        try:
            canonical = await resolve_canonical_water_state(
                conn,
                tenant_id=user.tenant_id,
                field_id=field_id,
                horizon_days=horizon_days,
            )
        except HTTPException:
            # The shared-aquifer gate still comes first: a field whose water state cannot be
            # resolved (no location, no weather) is reported as blocked by its well over the
            # wider window, and only an unblocked field surfaces the resolution error.
            blocked, _ = await _well_gate(
                conn, user, field_id, start=now, end=now + timedelta(days=horizon_days)
            )
            if blocked:
                return blocked
            raise
        state = canonical if isinstance(canonical, CanonicalWaterState) else None
        blocked, budget = await _well_gate(
            conn,
            user,
            field_id,
            start=now,
            end=daily_well_window_end(state, now, horizon_days),
            season_id=state.season_id if state else None,
        )
        if blocked:
            return blocked
        if budget is None or state is None:
            return canonical
        # The share is m³ and the plan is mm: the field's stored area converts one into the
        # other, as the hourly path does. Without it the cap cannot be applied, so no plan.
        area = await conn.fetchval("SELECT area_ha FROM fields WHERE field_id=$1", field_id)
        if area is None or not math.isfinite(float(area)) or float(area) <= 0:
            return {
                "status": "blocked",
                "reason": "valid_field_area_required",
                "field_id": field_id,
            }
        return BudgetedCanonicalWater(state=state, aquifer_budget=budget, area_ha=float(area))


def daily_well_window_end(
    state: CanonicalWaterState | None, now: datetime, horizon_days: int
) -> datetime:
    """The end of the period a daily plan covers, for the shared-aquifer check.

    The plan covers the forecast's local calendar days, which end at local midnight after the
    last day — not ``now + horizon_days``, which reaches into the next morning and let a well
    assigned tomorrow block today's plan. Without a resolved state, or with a bound that is not
    later than ``now``, the wider ``now + horizon_days`` stays: a gap in evidence never narrows
    the check.
    """
    fallback = now + timedelta(days=horizon_days)
    raw = state.forecast_window_end_utc if state else None
    if not raw:
        return fallback
    try:
        end = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return fallback
    if end.tzinfo is None or end <= now:
        return fallback
    return min(end, fallback)


class SimulateRequest(MpcPlanRequest):
    """محاكاة صريحة: نفس مدخلات الخطّة (حقائق يدويّة). لا تُصدَر مرشّحاً محكوماً أبداً."""


class RecommendationRequest(BaseModel):
    """توصية عمليّة: **لا حقائق فيزيائيّة من العميل** — تُصدَر كلّها من SoR خادميّاً."""

    season_id: str | None = None
    horizon_days: int = Field(default=7, ge=1, le=14)
    raw_fraction: float = Field(default=0.5, gt=0, le=1)  # نسبة RAW (خاصّيّة تربة)
    yield_floor_ratio: float | None = Field(default=None, ge=0, le=1)
    max_application_mm: float | None = Field(default=None, ge=0)
    season_budget_mm: float | None = Field(default=None, ge=0)
    water_price_per_m3: float | None = Field(default=None, ge=0)
    # H5.1: مصدر الماء **مُشتَقّ من الخادم** من جدول الوصل field_irrigation_source_assignments،
    # لا من العميل. هذا الحقل اختياريّ وإرشاديّ فقط: إن مُرِّر ولم يطابق ربط الحقل النشِط ⇒ block
    # (منع توجيه)؛ لا يمكن استخدامه لتجاوز البوّابة ولا لتوجيهها لمصدر أنظف.
    water_source_id: str | None = None
    submit: bool = False


async def _active_field_source_bindings(user: UserSchema, field_id: str) -> list[dict] | None:
    """ربط الحقل بمصادر الماء النشِطة خادميّاً (H5.1) — يُشتَقّ المصدر من SoR لا من العميل.

    يفتح اتّصالاً مقيَّداً بالمستأجِر (RLS عبر app.current_tenant) ويستدعي المُحلِّل النقيّ
    `resolve_active_bindings` (الذي يملك SQL جدول الوصل `field_irrigation_source_assignments`
    + سياسة انتقاء عيّنة قرار-درجة من `irrigation_water_quality_samples`، مربوطة بحدّ
    `irrigation_water_sources.maximum_allowed_ec_ds_m`). يُعيد None عند تعذّر القراءة (⇒
    fail-closed: لا نؤكّد حدّ الملوحة فلا نوصي)؛ قائمة فارغة = لا ربط نشِط لهذا الحقل.
    """
    try:
        async with tenant_connection(user) as conn:
            return await resolve_active_bindings(conn, field_id, now=datetime.now(UTC))
    except Exception:
        logger.warning(
            "active water-source bindings read failed for field=%s", field_id, exc_info=True
        )
        return None  # fail-closed: تعذّر التحقّق ⇒ لا توصية


@router.post("/api/v1/irrigation/mpc/simulate")
async def irrigation_mpc_simulate(
    req: SimulateRequest, user: UserSchema = Depends(get_current_user)
) -> dict:
    """محاكاة صريحة بحقائق يدويّة — **لا تُصدَر مرشّحاً محكوماً** (scenario فقط)."""
    tenant_id = user.tenant_id
    decision = solve_lexicographic_irrigation(
        forecast=[
            ForecastDay(et0_mm=d.et0_mm, kc=d.kc, rain_mm=d.rain_mm, runoff_mm=d.runoff_mm)
            for d in req.forecast
        ],
        taw_mm=req.taw_mm,
        raw_fraction=req.raw_fraction,
        initial_depletion_mm=float(req.initial_depletion_mm or 0.0),
        tenant_id=tenant_id,
        field_id=req.field_id,
        season_id=req.season_id,
        crop=req.crop,
        growth_stage=req.growth_stage,
        yield_floor_ratio=req.yield_floor_ratio,
        max_application_mm=req.max_application_mm,
        season_budget_mm=req.season_budget_mm,
        water_price_per_m3=req.water_price_per_m3,
        depletion_confidence=req.depletion_confidence,
        data_degraded=req.initial_depletion_mm is None,  # بلا Dr صريح ⇒ تدهور مُعلَن
    )
    return {
        "decision": decision.to_dict(),
        "mode": "simulation",
        "emit": {"status": "not_applicable_simulation"},
    }


@router.post("/api/v1/fields/{field_id}/irrigation/mpc/recommendation")
async def irrigation_mpc_recommendation(
    field_id: str, req: RecommendationRequest, user: UserSchema = Depends(get_current_user)
) -> dict:
    """توصية عمليّة قابلة للإصدار — كلّ الحقائق من SoR خادميّاً، fail-closed على النقص.

    يتحقّق من ملكيّة الحقل؛ يُصدِر Dr+المرحلة من water_ledger، TAW من التربة، التنبّؤ من
    الطقس؛ أيّ نقص ⇒ blocked (لا تلفيق). بصمات لقطات لكلّ مصدر (نَسَب). submit خلف عَلَم الجسر.
    """
    tenant_id = user.tenant_id
    if not await _field_belongs_to_tenant(user, field_id):
        return {"status": "blocked", "reason": "field_not_owned", "field_id": field_id}

    # H5.1: بوّابة ملوحة fail-closed مبكّرة، **مصدرها مُشتَقّ من الخادم** — قبل أيّ حساب.
    # يُحلّ المصدر (المصادر) النشِط للحقل من جدول الوصل الخادميّ لا من قيمة العميل، فلا يستطيع
    # العميل التوجيه لمصدر أنظف (mismatch ⇒ block) ولا تجاوز البوّابة بحذف water_source_id.
    # لكلّ مصدر نشِط تُقيَّم البوّابة على عيّنة **قرار-درجة** (estimated/measured مرفوضة)؛ ECw>الحدّ
    # أو لا عيّنة قرار-درجة أو عيّنة قديمة ⇒ blocked. الخلط: تُحجب التوصية إن حُجِب أيّ مصدر.
    salinity_provenance: dict | None = None
    # Recorders under review, by source, only for a caller who may approve samples (the review is
    # theirs, ADR-0045 item 20). The verdicts, which enter the stored decision, carry the count.
    stop_review: dict = {}
    bindings = await _active_field_source_bindings(user, field_id)
    if bindings is None:
        return {
            "status": "blocked",
            "reason": "water_source_binding_unresolved",
            "field_id": field_id,
            "requires_expert_review": True,
            "detail": "تعذّرت قراءة ربط مصدر الماء الخادميّ للتحقّق من حدّ الملوحة — fail-closed.",
        }
    bound_source_ids = {b["water_source_id"] for b in bindings}
    if req.water_source_id and req.water_source_id not in bound_source_ids:
        # منع التوجيه: العميل لا يستطيع توجيه البوّابة لمصدر ليس ربطَ الحقل النشِط الخادميّ.
        return {
            "status": "blocked",
            "reason": "water_source_binding_mismatch",
            "field_id": field_id,
            "water_source_id": req.water_source_id,
            "active_source_ids": sorted(bound_source_ids),
            "requires_expert_review": True,
            "detail": "مصدر الماء المُمرَّر لا يطابق ربط الحقل النشِط الخادميّ — لا تجاوز للعميل.",
        }
    if bindings:
        source_verdicts: list[dict] = []
        any_blocked = False
        for b in bindings:
            gate = evaluate_water_salinity_gate(
                maximum_allowed_ec_ds_m=b["maximum_allowed_ec_ds_m"],
                water_quality=b["water_quality"],
                require_decision_grade=True,
                non_decision_grade_sample_present=b["non_decision_grade_sample_present"],
                pending_hazard_present=b.get("pending_hazard_present", False),
                unvalidated_hazard_present=b.get("unvalidated_hazard_present", False),
                late_hazard_present=b.get("late_hazard_present", False),
                stop_review_recorders=b.get("stop_review_recorders"),
            )
            recorders = gate["stop_review_recorders"]
            if recorders and has_permission(user, Permission.DECISION_APPROVE):
                stop_review.setdefault("stop_review_recorders", {})[b["water_source_id"]] = (
                    recorders
                )
            source_verdicts.append(
                {
                    "water_source_id": b["water_source_id"],
                    "water_quality_sample_id": b.get("water_quality_sample_id"),
                    "sampled_at": (b["water_quality"] or {}).get("sampled_at"),
                    "priority": b["priority"],
                    "mixing_ratio": b["mixing_ratio"],
                    "status": gate["status"],
                    "blocking_reasons": gate["blocking_reasons"],
                    "water_ec_ds_m": gate["water_ec_ds_m"],
                    "maximum_allowed_ec_ds_m": gate["maximum_allowed_ec_ds_m"],
                    "water_quality_tier": gate["water_quality_tier"],
                    "stop_review_count": len(recorders),
                }
            )
            if gate["status"] == "blocked":
                any_blocked = True
        # جودةُ الخليط المطبَّق فعلاً (EC مرجَّح بالحجم · SAR من الأيونات المخلوطة) — نَسَبٌ
        # إرشاديّ لا يُرخي بوّابة أسوأ مصدر أعلاه.
        blend_water_quality = summarize_blend_water_quality(bindings)
        if any_blocked:
            return {
                "status": "blocked",
                "reason": "water_salinity_gate_blocked",
                "field_id": field_id,
                "source_verdicts": source_verdicts,
                "blend_water_quality": blend_water_quality,
                "requires_expert_review": True,
                "detail": (
                    "تعذّر إثبات أن ملوحة ماء الريّ ضمن الحدّ المسموح لمصدر "
                    "مرتبط بالحقل. راجع سبب الحجب لكل مصدر قبل إصدار التوصية."
                ),
                **stop_review,
            }
        salinity_provenance = {
            "mode": "server_bound_sources",
            "enforced": True,
            "source_verdicts": source_verdicts,
            "blend_water_quality": blend_water_quality,
        }
    else:
        # لا ربط نشِط: الحقل بلا مصدر ماء مُنمذَج ⇒ لا حدّ ملوحة يُفرَض. يُسجَّل بصدق — وليس تجاوزاً
        # قابلاً للتزوير من العميل: الروابط تُدار خادميّاً، فلا يفبركها العميل ولا يتجنّب موجوداً.
        salinity_provenance = {
            "mode": "unbound_no_active_source_assignment",
            "enforced": False,
        }

    canonical = await _source_canonical_water(user, field_id, req.horizon_days)
    aquifer: BudgetedCanonicalWater | None = None
    if isinstance(canonical, BudgetedCanonicalWater):
        aquifer, canonical = canonical, canonical.state
    if canonical is None or isinstance(canonical, dict):
        # المُنتِجُ القانونيّ يُرجِع حمولةَ حجبٍ **مُسمّاة** عند نقص أيّ دليل. تُمرَّر
        # كما هي: سببُه أدقُّ من `insufficient_ground_truth` عامّاً — يقول أيُّ دليلٍ
        # نقص (`canonical_rain_incomplete` · `canonical_field_elevation_missing` …).
        blocked = dict(canonical or {})
        blocked.update({"status": "blocked", "field_id": field_id})
        blocked.setdefault("reason", "insufficient_ground_truth")
        blocked.setdefault(
            "detail",
            "لا تُبنى توصية عمليّة إلّا من حقائق SoR كاملة (لا حقائق عميل). استعمل "
            "/simulate للمحاكاة اليدويّة، أو شغّل مصادر الحقائق الناقصة.",
        )
        return blocked

    if not canonical.operational_eligible:
        # حالةٌ متدهورة (دفترٌ بائت مثلاً) تُبنى منها **محاكاة** لا مرشّحٌ محكوم:
        # `operational_eligible` هو حكمُ المُنتِج على صلاحيّة لقطتِه للتشغيل، وتجاهلُه
        # يُعيد بالضبط ما أُزيل من `/plan` — سلطةً أقوى من دليلها.
        return {
            "status": "blocked",
            "reason": "canonical_water_state_not_operational",
            "field_id": field_id,
            "season_id": canonical.season_id,
            "quality_status": canonical.quality_status,
            "limitations": canonical.limitations,
        }

    # W2-02: the season is the canonical snapshot's, never the client's. A request that names
    # another season would bind one season's cultivar to another season's lineage.
    if req.season_id and req.season_id != canonical.season_id:
        return {
            "status": "blocked",
            "reason": "season_mismatch",
            "field_id": field_id,
            "season_id": canonical.season_id,
            "requested_season_id": req.season_id,
        }

    state = {
        "depletion_mm": canonical.depletion_mm,
        "stage": canonical.growth_stage,
        "as_of": canonical.ledger_date,
    }
    soil = {
        "taw_mm": canonical.taw_mm,
        "raw_fraction": canonical.raw_fraction,
        "crop": canonical.crop,
    }
    forecast = canonical.forecast

    # بصماتُ المُنتِج نفسِه لا بصماتٌ تُحسَب هنا: النَّسَبُ يشير إلى اللقطة التي بُني
    # عليها القرارُ فعلاً، فيُطابَق لاحقاً بما خزّنه المُنتِج.
    ledger_snapshot_hash = canonical.water_state_digest
    weather_snapshot_hash = canonical.weather_snapshot_digest
    soil_snapshot_hash = canonical.soil_profile_digest

    # IRRIGATION-AQUIFER-ALLOCATION-UNVERIFIED-01: a well field's whole horizon is capped by
    # the approved share's smallest remaining period (m³ → mm on the field's area). The
    # solver's horizon budget already stops irrigating when it runs out (hold, never over).
    # Read only: this route never reserves or consumes the share.
    season_budget_mm = req.season_budget_mm
    water_allocation: dict | None = None
    if aquifer is not None:
        plan_budget = aquifer.aquifer_budget
        cap_mm = aquifer_depth_cap_mm(plan_budget.remaining_m3, aquifer.area_ha)
        season_budget_mm = cap_mm if season_budget_mm is None else min(season_budget_mm, cap_mm)
        water_allocation = {
            "digest": plan_budget.digest,
            "remaining_m3": str(plan_budget.remaining_m3),
            "area_ha": aquifer.area_ha,
            "cap_mm": cap_mm,
            "periods": [
                {
                    "budget_id": view.budget_id,
                    "budget_version": view.budget_version,
                    "budget_digest": view.budget_digest,
                    "authority_ref": view.authority_ref,
                }
                for view in plan_budget.periods
            ],
        }

    decision = solve_lexicographic_irrigation(
        forecast=[
            ForecastDay(
                et0_mm=float(d["et0_mm"]),
                kc=float(d["kc"]),
                rain_mm=float(d.get("rain_mm", 0.0)),
                runoff_mm=float(d.get("runoff_mm", 0.0)),
            )
            for d in forecast
        ],
        taw_mm=float(soil["taw_mm"]),
        raw_fraction=float(soil.get("raw_fraction", req.raw_fraction)),
        initial_depletion_mm=float(state["depletion_mm"]),
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=canonical.season_id,
        crop=soil.get("crop"),
        growth_stage=state.get("stage"),
        yield_floor_ratio=req.yield_floor_ratio,
        max_application_mm=req.max_application_mm,
        season_budget_mm=season_budget_mm,
        water_price_per_m3=req.water_price_per_m3,
        water_allocation=water_allocation,
        water_salinity=salinity_provenance,
        # MPC-OPERATIONAL-ROUTE-DROPS-CONFIDENCE-AND-DEGRADATION-01: كانت قيمتان ثابتتان (None/False)، فقيدُ
        # دفترٍ بثقة 0.4 أو لقطةٌ متدهورةُ ET0 تُنتِج NORMAL_OPTIMIZATION بثقة 0.7. السياسةُ قائمةٌ في
        # المُحلِّل (ثقة < 0.5 أو تدهور ⇒ DATA_DEGRADED وسقفُ ثقة 0.4) — ينقصها أن يصلها حكمُ المُنتِج.
        depletion_confidence=canonical.depletion_confidence,
        data_degraded=canonical.quality_status != "verified",
    )

    out: dict = {
        "decision": decision.to_dict(),
        "mode": "operational",
        "facts_provenance": {
            "depletion_source": "canonical_water_state",
            "stage_source": "canonical_water_state",
            "taw_source": "canonical_root_zone_profile",
            "forecast_source": "canonical_water_state",
            "as_of": state.get("as_of"),
            "ledger_snapshot_hash": ledger_snapshot_hash,
            "weather_snapshot_hash": weather_snapshot_hash,
            "soil_snapshot_hash": soil_snapshot_hash,
            "water_salinity": salinity_provenance,
            "canonical_quality_status": canonical.quality_status,
            # طريقةُ ET0 لكلّ يوم (PM أو احتياط) — شرطُ إغلاق CANONICAL-WATER-STATE-ET0-INPUT-KEYS-01
            # يُقرأ من استجابة المسار نفسه؛ المُحلِّل لا يحملها فتُؤخذ من اللقطة القانونيّة.
            "et0_methods": [d.get("et0_method") for d in canonical.forecast],
            "depletion_confidence": canonical.depletion_confidence,
            "canonical_limitations": list(canonical.limitations),
        },
        **stop_review,
        **await _applied_water(user, field_id),
    }
    if aquifer is not None:
        out["facts_provenance"]["aquifer_allocation"] = {
            **aquifer.aquifer_budget.to_dict(),
            "area_ha": aquifer.area_ha,
            "cap_mm": water_allocation["cap_mm"] if water_allocation else None,
            "planned_groundwater_m3": decision.horizon_total_irrigation_mm * aquifer.area_ha * 10,
        }
    if req.submit and not bridge_enabled():
        out["emit"] = {"status": "disabled"}
    elif req.submit:
        cultivar = await _season_cultivar(user, canonical.season_id)  # W2-02: AC-1 identity
        await refuse_ungranted_write(user, field_id=field_id)
        out["emit"] = await emit_mpc_candidate(decision, tenant_id=tenant_id, cultivar_id=cultivar)
    return out


# ═══════════════ WX-I1 wiring: hourly energy-aware MPC (server-owned) ═══════════════
# مسار أعلى دقّةً من `/recommendation` اليوميّ: يستهلك ETc الساعيّ الأصليّ من محرّك الطقس
# (WX-I1، لا تفكيك زمنيّ) + نوافذ الطاقة الساعيّة + بيان القدرة/التكليف، ويحلّ جدول M3
# الساعيّ الواعي بالطاقة. **توصية-فقط بنيويّاً** (`execution_allowed=False`): لا أمر مضخّة.
# كلّ الحقائق خادميّة (المنسّق يقرأ SoR: ميزان الماء، بيان القدرة، بوّابة التكليف، الطقس)؛
# `tenant_id` من JWT لا من الجسم؛ تحقّق ملكيّة الحقل؛ نقص أيّ حقيقة ⇒ blocked (لا تلفيق).


class HourlyRecommendationRequest(BaseModel):
    """توصية ساعيّة واعية بالطاقة — لا حقائق فيزيائيّة من العميل (كلّها SoR خادميّاً)."""

    horizon_hours: int = Field(default=48, ge=1, le=72)
    persist: bool = True  # المنسّق يحفظ جدولاً توصويّاً فقط (لا أمر تنفيذ)
    # Optional identity precondition, not a client-owned agronomic input.
    expected_season_id: str | None = Field(default=None, min_length=1)


@router.post("/api/v1/fields/{field_id}/irrigation/mpc/hourly-recommendation")
async def irrigation_mpc_hourly_recommendation(
    field_id: str,
    req: HourlyRecommendationRequest,
    user: UserSchema = Depends(get_current_user),
) -> dict:
    """توصية ريّ ساعيّة واعية بالطاقة قابلة للجدولة — كلّ الحقائق من SoR خادميّاً.

    يتحقّق من ملكيّة الحقل، ثمّ يفوّض المنسّق الخادميّ الذي يركّب: حالة الماء القانونيّة +
    أحدث بيان قدرة ريّ + بوّابة تكليف/تنفيذيّة + ETc الساعيّ الأصليّ (WX-I1) في جدول M3
    توصويّ-فقط. أيّ حقيقة ناقصة ⇒ blocked (لا اختلاق). `execution_allowed=False` دائماً.
    """
    tenant_id = user.tenant_id
    if not await _field_belongs_to_tenant(user, field_id):
        return {"status": "blocked", "reason": "field_not_owned", "field_id": field_id}
    # PERF-09: the orchestrator awaits four upstream products (soil profile, daily forecast,
    # ET0 series, hourly ETc). The lease returns the pooled connection during each of them.
    async with TenantConnectionLease(lambda: tenant_connection(user)) as conn:
        result = await orchestrate_irrigation_recommendation(
            conn,
            tenant_id=tenant_id,
            field_id=field_id,
            horizon_hours=req.horizon_hours,
            persist=req.persist,
            expected_season_id=req.expected_season_id,
        )
    # ثبات العقد: توصية-فقط صراحةً حتى لو أعاد المنسّق حمولة blocked مبكّرة.
    result.setdefault("recommendation_only", True)
    result.setdefault("execution_allowed", False)
    return {**result, **await _applied_water(user, field_id)}


# ═══════════ المسار الراجع القابل للقياس (Closed-loop reconciliation) ═══════════
# يشتقّ الحقيقة المُطبَّقة فعليّاً (as-applied) من إيصالات المتحكّم والقياسات الخادميّة،
# ثمّ يوفّق الماء المقيس المُتحقَّق منه **فقط** في دفتر الماء اليوميّ بشكل idempotent
# (v184 + irrigation_closed_loop_runtime). `tenant_id` من JWT؛ لا أمر تنفيذ — قياس بحت.


@router.post("/api/v1/irrigation/executions/reconcile")
async def reconcile_irrigation_execution(
    req: ReconcileIrrigationRunRequest,
    user: UserSchema = Depends(
        require_permission(Permission.IRRIGATION_MANAGE, strict_revocation=True)
    ),
) -> dict:
    """Derive measured as-applied truth and update the water ledger idempotently, or settle held
    water with what a person states (``held_water``)."""
    from api.irrigation_automatic_reservation import settle_by_statement
    from api.irrigation_closed_loop_runtime import reconcile_irrigation_run_for_user

    if req.held_water is not None:
        return await settle_by_statement(user, req.held_water)
    async with tenant_connection(user) as conn:
        async with conn.transaction():
            return await reconcile_irrigation_run_for_user(
                conn, run_id=req.run_id, expected_field_id=req.expected_field_id
            )


async def _season_cultivar(user: UserSchema, season_id: str | None) -> str | None:
    """W2-02: the season's cultivar (its owner, ``seasons.cultivar``) for the AC-1 lineage.
    None when absent or unreadable — the binding then names it missing, never fills it."""
    if not season_id:
        return None
    from api.persisted_canonical_repositories import load_season_cultivar

    try:
        async with tenant_connection(user) as conn:
            return await load_season_cultivar(conn, season_id=season_id)
    except Exception:
        logger.warning("season cultivar read failed for season=%s", season_id, exc_info=True)
        return None
