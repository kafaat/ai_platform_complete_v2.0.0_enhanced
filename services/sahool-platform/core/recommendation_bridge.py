"""
sahool_core.recommendation_bridge
===================================
جسر التكامل — يربط النواة الجديدة (cross_reference + authorization +
provenance) مع recommendation_engine الموجود **بدون تعديله**.

نمط Non-invasive Integration: لا نُعدّل recommendation_engine (الذي
عمل بدقّة عبر جلسات). بدلاً من ذلك، نلفّ مخرجاته بطبقة جديدة:

  recommendation_engine.make_recommendation(field_context)
              ↓
  enrich_with_context(rec) — يُضيف:
    • cross_reference_summary (حالات تاريخية مشابهة)
    • model_versions_snapshot (لـreplay drift detection)
    • provenance كامل
              ↓
  authorize_and_deliver(user, enriched_rec) — يحرس:
    • tenant isolation
    • role permissions
    • farm access
              ↓
  توصية مُسلَّمة، مُتتبَّعة، مُحرَّسة

المبادئ:
  • Non-invasive: المايسترو القديم لا يتغيّر (التوافق الخلفي)
  • Composition over modification: نضيف، لا نُعدّل
  • Single Responsibility: كل وحدة تفعل شيئاً واحداً
  • Fail closed: شكّ في الصلاحية = رفض

التكامل (الحلقة الكاملة):
  user request → authorize → recommendation_engine → enrich →
  recommendation_log (مع provenance) → returned to user
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime

from core.authorization import (
    FARM_SCOPE_NOT_FROM_SERVER_AR,
    Permission,
    authorize,
    is_safety_critical_permission,
)
from core.canonical_schemas import UserSchema
from core.cross_reference_finder import (
    SearchContext,
    cross_reference_summary,
    find_similar_recommendations,
)
from core.skills_registry import model_versions_snapshot


@dataclass
class EnrichedRecommendation:
    """توصية مُغنّاة بـcontext تاريخي + provenance + auth decision."""

    rec_id: str
    base_recommendation: dict  # ما أنتجه recommendation_engine
    cross_reference: dict  # حالات تاريخية مشابهة
    provenance: dict  # model_versions + weather + snapshot
    auth_decision: dict  # قرار الصلاحية
    delivered: bool  # هل وصلت للمستخدم؟
    reason_ar: str
    timestamp: str = ""


def build_provenance(
    engines_used: list[str],
    weather_source: str,
    weather_data_date: str,
    input_snapshot: dict,
    calibration_set_id: str | None = None,
    knowledge_snippets_ids: list | None = None,
) -> dict:
    """يبني provenance قياسي. يدمج model_versions تلقائياً من registry.

    هذه نقطة التوحيد: كل توصية تمرّ هنا تحصل على provenance كامل."""
    return {
        "model_versions": model_versions_snapshot(),
        "weather_source": weather_source,
        "weather_data_date": weather_data_date,
        "input_snapshot": input_snapshot,
        "engines_used": engines_used,
        "calibration_set_id": calibration_set_id,
        "knowledge_snippets_ids": knowledge_snippets_ids or [],
        "snapshot_taken_at": datetime.now().isoformat(),
    }


def enrich_with_context(
    base_rec: dict,
    *,
    tenant_id: str,
    field_id: str,
    crop: str,
    recommendation_history: list,
    current_indicators: dict | None = None,
    growth_stage: str | None = None,
    issue_type: str | None = None,
    engines_used: list[str] | None = None,
    weather_source: str = "open-meteo",
    district_id: str | None = None,
) -> dict:
    """يُغني توصية أساسية بحالات تاريخية + provenance.

    لا يُعدّل التوصية، يُضيف context. recommendation_engine يبقى كما هو."""
    # ١. البحث عن حالات مشابهة (Karpathy Connection Finder)
    search_ctx = SearchContext(
        tenant_id=tenant_id,
        field_id=field_id,
        crop=crop,
        growth_stage=growth_stage,
        issue_type=issue_type,
        current_indicators=current_indicators,
        district_id=district_id,  # ← يُمرّر للـsame_district الصريح
    )
    similar = find_similar_recommendations(search_ctx, recommendation_history, min_similarity=0.3)
    cross_ref = cross_reference_summary(similar)

    # ٢. بناء provenance
    prov = build_provenance(
        engines_used=engines_used or [],
        weather_source=weather_source,
        weather_data_date=datetime.now().date().isoformat(),
        input_snapshot=current_indicators or {},
    )

    # ٣. الإغناء (لا تعديل، إضافة)
    return {
        **base_rec,
        "cross_reference": cross_ref,
        "provenance": prov,
        "has_historical_context": cross_ref.get("count", 0) > 0,
    }


def deny_unloaded_farm_scope(decision, user: UserSchema, farm_id: str | None):
    """F180-N06 (ADR-0053): a farm is decided only on a scope the server loaded
    (``api.farm_scope.require_server_farm_scope``); an absent scope refuses, never "every farm".
    ``farm_id`` empty or None is not farm-scoped."""
    if farm_id and not user.farm_scope_loaded and decision.allowed:
        decision.allowed = False
        decision.reason_ar = FARM_SCOPE_NOT_FROM_SERVER_AR
    return decision


def authorize_and_deliver(
    user: UserSchema,
    enriched_rec: dict,
    *,
    tenant_id: str,
    farm_id: str | None = None,
    is_pesticide: bool = False,
) -> EnrichedRecommendation:
    """يحرس التوصية بصلاحيات RBAC قبل تسليمها.

    Fail closed: شكّ = رفض. كل قرار يحمل سبباً."""
    # تحديد الصلاحية المطلوبة
    perm = Permission.PESTICIDE_APPROVE if is_pesticide else Permission.RECOMMENDATION_REQUEST

    decision = deny_unloaded_farm_scope(
        # An empty farm_id is a request without a farm, like None (ADR-0053, section 4).
        authorize(user, perm, resource_tenant_id=tenant_id, farm_id=farm_id or None),
        user,
        farm_id,
    )

    # توليد rec_id قابل للتتبّع
    rec_id = (
        enriched_rec.get("rec_id") or f"rec_{tenant_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    )

    result = EnrichedRecommendation(
        rec_id=rec_id,
        base_recommendation=enriched_rec.get("base", enriched_rec),
        cross_reference=enriched_rec.get("cross_reference", {}),
        provenance=enriched_rec.get("provenance", {}),
        auth_decision=asdict(decision),
        delivered=decision.allowed,
        reason_ar=decision.reason_ar,
        timestamp=datetime.now().isoformat(),
    )

    # تحذير إضافي للصلاحيات الحرجة (مبدأ السلامة لا تُتخطّى)
    if decision.allowed and is_safety_critical_permission(perm):
        # نُسلّمها، لكن نُعلِم بالحساسية (للتسجيل)
        result.reason_ar += " [صلاحية حرجة — مُسجَّلة في audit]"

    return result


def full_delivery_pipeline(
    *,
    user: UserSchema,
    tenant_id: str,
    field_id: str,
    farm_id: str,
    crop: str,
    base_recommendation: dict,  # من recommendation_engine
    recommendation_history: list,
    current_indicators: dict | None = None,
    growth_stage: str | None = None,
    issue_type: str | None = None,
    engines_used: list[str] | None = None,
    is_pesticide: bool = False,
    district_id: str | None = None,
) -> EnrichedRecommendation:
    """الخطّ الكامل: توصية أساسية → إغناء → حراسة → تسليم.

    هذه نقطة الدخول الموصى بها للطبقات الخارجية (API، Workers).
    لا تستدعي recommendation_engine نفسها — تأخذ مخرجها."""

    # 1. الإغناء بالسياق
    enriched = enrich_with_context(
        base_recommendation,
        tenant_id=tenant_id,
        field_id=field_id,
        crop=crop,
        recommendation_history=recommendation_history,
        current_indicators=current_indicators,
        growth_stage=growth_stage,
        issue_type=issue_type,
        engines_used=engines_used,
        district_id=district_id,
    )

    # 2. الحراسة والتسليم
    return authorize_and_deliver(
        user,
        {**enriched, "rec_id": base_recommendation.get("rec_id")},
        tenant_id=tenant_id,
        farm_id=farm_id,
        is_pesticide=is_pesticide,
    )


def delivery_summary(delivery: EnrichedRecommendation) -> str:
    """ملخّص قابل للقراءة. للتسجيل والتشخيص."""
    if not delivery.delivered:
        return f"⛔ رفض: {delivery.reason_ar}"
    cross = delivery.cross_reference
    historical = cross.get("count", 0)
    snap = delivery.provenance.get("model_versions", {})
    return (
        f"✅ مُسلَّمة (id={delivery.rec_id}). "
        f"حالات تاريخية: {historical}. "
        f"نسخ نماذج: {len(snap)}. "
        f"{delivery.reason_ar}"
    )


# ─── Contract Enforcement: المايسترو الذي يفرض الخطوات ───────────


class ContextPipelineError(Exception):
    """يُرفع عند محاولة تخطّي خطوة إلزامية في خطّ القرار.

    معالج "memory layer خارج مسار القرار": الـpipeline يجعل
    cross_reference + provenance + authorization إلزامية صراحةً،
    لا يعتمد على نيّة المستدعي."""


@dataclass
class PipelineRequirements:
    """ما يجب توفّره قبل أيّ توصية. Fail closed إن نقص شيء."""

    has_tenant_context: bool
    has_field_context: bool
    has_cross_reference: bool
    has_provenance: bool
    has_authorization: bool
    missing_ar: list[str] = field(default_factory=list)

    @property
    def is_complete(self) -> bool:
        return (
            self.has_tenant_context
            and self.has_field_context
            and self.has_cross_reference
            and self.has_provenance
            and self.has_authorization
        )


def validate_pipeline(delivery: EnrichedRecommendation) -> PipelineRequirements:
    """يفحص أنّ كل المراحل الإلزامية اكتملت.

    هذا هو "contract gate": لا توصية تخرج بدون اجتياز.
    يحرس ضدّ المراجعة الأهمّ: 'memory layer outside decision core'."""
    req = PipelineRequirements(
        has_tenant_context=False,
        has_field_context=False,
        has_cross_reference=False,
        has_provenance=False,
        has_authorization=False,
    )

    # ١. tenant context
    auth = delivery.auth_decision or {}
    if auth.get("tenant_id"):
        req.has_tenant_context = True
    else:
        req.missing_ar.append("tenant_id في auth_decision")

    # ٢. field context (إن وُجد resource_tenant_id متطابق)
    if auth.get("resource_tenant_id") == auth.get("tenant_id"):
        req.has_field_context = True
    else:
        req.missing_ar.append("resource_tenant_id يطابق tenant_id")

    # ٣. cross_reference موجود (حتى لو 0 matches — العزم على البحث)
    if delivery.cross_reference and "count" in delivery.cross_reference:
        req.has_cross_reference = True
    else:
        req.missing_ar.append("cross_reference (count مفقود)")

    # ٤. provenance كامل
    prov = delivery.provenance or {}
    if prov.get("model_versions") and prov.get("input_snapshot") is not None:
        req.has_provenance = True
    else:
        req.missing_ar.append("provenance ناقص (model_versions أو input_snapshot)")

    # ٥. قرار صلاحية صريح (سواء مسموح أو مرفوض)
    if auth.get("permission") and auth.get("reason_ar") is not None:
        req.has_authorization = True
    else:
        req.missing_ar.append("auth_decision غير مكتمل")

    return req


def enforce_pipeline(delivery: EnrichedRecommendation) -> EnrichedRecommendation:
    """يرفع ContextPipelineError إن نقص شيء من الـcontract.

    استدعِ هذه قبل إرسال التوصية للمزارع/التسجيل في DB.
    Fail closed: شكّ في اكتمال السياق = منع التسليم."""
    req = validate_pipeline(delivery)
    if not req.is_complete:
        # نُحوّل من delivered=True إلى delivered=False مع سبب
        if delivery.delivered:
            delivery.delivered = False
            delivery.reason_ar = (
                f"خطّ السياق غير مكتمل — ناقص: {'، '.join(req.missing_ar)}. "
                "هذا يحرس ضدّ توصية بدون cross_reference أو provenance."
            )
        raise ContextPipelineError(f"Pipeline incomplete: {req.missing_ar}")
    return delivery


def safe_delivery(
    *,
    user: UserSchema,
    tenant_id: str,
    field_id: str,
    farm_id: str,
    crop: str,
    base_recommendation: dict,
    recommendation_history: list,
    current_indicators: dict | None = None,
    growth_stage: str | None = None,
    district_id: str | None = None,
    engines_used: list[str] | None = None,
    is_pesticide: bool = False,
) -> EnrichedRecommendation:
    """نقطة الدخول الوحيدة الموصى بها للطبقات الخارجية.

    تفرض الـcontract: cross_reference + provenance + auth إلزامية.
    تُرجع EnrichedRecommendation مع validate_pipeline مُطبَّق.

    على عكس full_delivery_pipeline (يسمح بـskip محتمل)، هذه:
    - تستدعي pipeline كاملاً
    - تفرض enforce_pipeline (يرفع exception إن نقص شيء)
    - تعكس delivered=False بسبب صريح إن فشل التحقّق

    استخدمها في:
    - API endpoints
    - background workers
    - scheduled jobs
    - أيّ مكان خارج النواة"""
    delivery = full_delivery_pipeline(
        user=user,
        tenant_id=tenant_id,
        field_id=field_id,
        farm_id=farm_id,
        crop=crop,
        base_recommendation=base_recommendation,
        recommendation_history=recommendation_history,
        current_indicators=current_indicators,
        growth_stage=growth_stage,
        engines_used=engines_used,
        is_pesticide=is_pesticide,
        district_id=district_id,
    )

    # حرس الـcontract — لا توصية بدون اكتمال السياق
    try:
        enforce_pipeline(delivery)
    except ContextPipelineError:
        # delivery قد عُدِّل داخل enforce_pipeline بـreason_ar صريح
        pass
    return delivery


# ── F7: outcome of the guarded recommendation runtime path ───────────────────────────
# Kept here, not in the router, so api/routers/recommendations.py stays within its size
# ceiling (tests/architecture/test_router_size_ratchet.py); the router re-exports these
# names. The path refuses rather than computing without the canonical field state it
# read, and its answer never reports process-local events or reviews as published or
# saved.

#: Status the guarded path answers with while the engine cannot take the canonical state.
RUNTIME_REFUSAL_STATUS = "refused_canonical_state_not_passed_to_engine"


class CanonicalStateNotPassedToEngine(RuntimeError):
    """This request has no complete supported owner assessment."""


def _runtime_engine(req, api_req, *, assessment=None):
    """Only a projection derived from the prepared server state can enter the engine."""

    def _engine(prepared: dict) -> dict:
        from dataclasses import replace

        from core.api_adapter import handle_recommendation_request

        state = prepared.get("canonical_field_state")
        if (
            assessment is None
            or not isinstance(state, dict)
            or _runtime_state_block(state, tenant_id=api_req.user.tenant_id, field_id=req.field_id)
            or state.get("state_digest") != assessment.state_digest
            or state.get("season_id") != assessment.season
            or "validation" not in api_req.payload
        ):
            raise CanonicalStateNotPassedToEngine("unsupported_canonical_water_state")
        response = handle_recommendation_request(replace(api_req, canonical_field_state=assessment))
        if response.status_code != 200:
            return {
                "status_code": response.status_code,
                "body": {"persisted": False, "delivered": False, "detail": "preview_refused"},
            }
        recommendation = response.body.get("recommendation") or {}
        summary = recommendation.get("water_assessment")
        if not summary:
            raise CanonicalStateNotPassedToEngine("missing_water_assessment")
        return {
            "status_code": 200,
            "body": {
                "persisted": False,
                "requires_review": True,
                "delivered": False,
                "season_id": assessment.season,
                "operational_allowed": False,
                "recommendation": {
                    "status": recommendation.get("status"),
                    "quality_grade": recommendation.get("quality_grade"),
                    "water_assessment": summary,
                    "requires_review": True,
                },
            },
        }

    return _engine


def _runtime_blocked_outcome(
    status_code: int, status: str, detail: str, *, reasons: list[str] | None = None
) -> tuple[int, dict]:
    """A pre-engine block: no decision, review or event could have been produced."""
    runtime = {
        "status": status,
        "canonical_field_state_passed_to_engine": False,
        "review_id": None,
        "review_persistence": None,
        "events_published": 0,
        "event_delivery": "not_published",
    }
    if reasons is not None:
        runtime["reasons"] = reasons
    return status_code, {"runtime_pipeline": runtime, "detail": detail}


def _runtime_state_block(state, *, tenant_id: str, field_id: str) -> tuple[int, dict] | None:
    """Honor the canonical composer's proposal verdict, not mere product presence.

    This is a scope and shape check on a server-composed product, not a second
    freshness policy, digest authenticator, recommendation engine or approval.
    Any unrecognized contract is refused. No raw owner payload is exposed.
    """
    from core.canonical_field_state import SCHEMA_VERSION
    from shared.ai.recommendation_runtime.multi_tenant_runtime_validator import (
        TenantIsolationViolation,
        validate_tenant_payload,
    )

    missing = (422, "blocked_missing_field_state", "No canonical field state is available.")
    invalid = (503, "blocked_invalid_field_state", "The canonical field state contract is invalid.")
    mismatch = (
        503,
        "blocked_field_state_scope_mismatch",
        "The canonical field state does not match the authorized field scope.",
    )
    if state is None or state == {}:
        return _runtime_blocked_outcome(*missing)
    if not isinstance(state, dict) or state.get("schema_version") != SCHEMA_VERSION:
        return _runtime_blocked_outcome(*invalid)
    if state.get("field_id") != field_id:
        return _runtime_blocked_outcome(*mismatch)
    try:
        validate_tenant_payload(tenant_id, state)
    except TenantIsolationViolation:
        return _runtime_blocked_outcome(*mismatch)
    for key in ("weather", "water", "soil", "spectral"):
        product = state.get(key)
        if product is None:
            continue
        if not isinstance(product, dict):
            return _runtime_blocked_outcome(*invalid)
        if product.get("field_id") not in (None, field_id) or product.get("season_id") not in (
            None,
            state.get("season_id"),
        ):
            return _runtime_blocked_outcome(*mismatch)
    eligibility = state.get("eligibility")
    proposal = eligibility.get("propose") if isinstance(eligibility, dict) else None
    if not isinstance(proposal, dict) or not isinstance(proposal.get("allowed"), bool):
        return _runtime_blocked_outcome(*invalid)
    reasons = proposal.get("reasons")
    if not isinstance(reasons, list) or not all(isinstance(reason, str) for reason in reasons):
        return _runtime_blocked_outcome(*invalid)
    if not proposal["allowed"]:
        return _runtime_blocked_outcome(
            422,
            "blocked_ineligible_field_state",
            "The canonical owners do not currently qualify this field state for recommendations.",
            reasons=[reason[:200] for reason in reasons[:16]],
        )
    # The proposal verdict cannot authorize a recommendation from absent required products.
    availability = state.get("availability")
    if (
        reasons
        or state.get("operational_eligible") is not True
        or not isinstance(availability, dict)
        or any(availability.get(key) is not True for key in ("weather", "water", "soil"))
        or any(not isinstance(state.get(key), dict) for key in ("weather", "water", "soil"))
    ):
        return _runtime_blocked_outcome(*invalid)
    return None


def _runtime_failure_outcome(reading: Exception | None = None) -> tuple[int, dict]:
    """Failure during owner I/O or runtime: do not infer delivery or durability.

    ``reading``: what stopped the read of the field's state, before any engine. A refusal that
    names what is wrong with the request or the field is told as it is.
    """
    code, detail = getattr(reading, "status_code", 500), getattr(reading, "detail", None)
    if 400 <= code < 500 and isinstance(detail, str):
        return _runtime_blocked_outcome(code, "blocked_field_state_refused", detail)
    return 503, {
        "runtime_pipeline": {
            "status": "guarded_runtime_failed",
            "canonical_field_state_passed_to_engine": None,
            "review_id": None,
            "review_persistence": "unknown",
            "events_published": None,
            "event_delivery": "unknown",
        },
        "detail": "The guarded recommendation path failed; no legacy recommendation was issued.",
    }


def _runtime_refusal_outcome() -> tuple[int, dict]:
    """The explicit answer when the engine could not be given the state that was read."""
    return 501, {
        "runtime_pipeline": {
            "status": RUNTIME_REFUSAL_STATUS,
            "canonical_field_state_passed_to_engine": False,
            "review_id": None,
            "review_persistence": None,
            "events_published": 0,
            "event_delivery": "not_published",
        },
        "detail": (
            "The guarded recommendation path read the canonical field state, but the "
            "water assessment is unsupported or incomplete. No recommendation was issued."
        ),
    }


def _runtime_pipeline_outcome(result) -> tuple[int, dict]:
    """Map a pipeline result to the HTTP status and body this path returns.

    Events count as published only when the publisher handed them to a broker, and a
    review id is reported only when the review store is durable. With the process-local
    defaults the body says ``not_published`` / ``not_persisted`` instead of claiming
    ``events_published=2`` and a ``review_id`` that no other process can find.
    """
    recommendation = result.recommendation or {}
    published = result.event_delivery == "published"
    persisted = result.review_persistence == "persisted"
    payload = {
        "runtime_pipeline": {
            "status": result.status,
            "review_id": result.review_id if persisted else None,
            "review_persistence": result.review_persistence,
            "events_published": result.events_published if published else 0,
            "event_delivery": result.event_delivery,
        },
        **(recommendation.get("body") or {}),
    }
    if result.status == "preview":
        payload["runtime_pipeline"]["canonical_field_state_passed_to_engine"] = True
    status_code = int(recommendation.get("status_code") or 200)
    if result.status == "blocked_missing_field_state":
        status_code = 422
    return status_code, payload
