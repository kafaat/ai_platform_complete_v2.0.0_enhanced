"""api/routers/decision_review.py — WX-10.7 reviewer/policy action on a decision candidate.

# DECISION-PATH: reviewer/policy transition of a pending_approval candidate to a terminal
# approved|rejected Decision Record. The AUTHORITATIVE state machine, append-only audit, and
# transaction are OWNED BY decision-service — this platform route is a thin, authenticated BFF
# proxy: it enforces *who* may review (role permission) and forwards to decision-service, then
# fails closed unless the service proves an authoritative transition. It never mutates the
# decision itself, and never dispatches / creates tasks / executes equipment.

Ownership split (continuation of WX-10.6): Crop Intelligence interprets; decision-service owns
the decision, its approval, and the review audit. Reopen/correction is a future increment with
its own audit contract — this route only performs the single terminal transition.
"""

from __future__ import annotations

from core.authorization import (
    AuthorityRefused,
    Permission,
    specialist_approval_problem,
    specialty_enforcement_requested,
    specialty_for_decision,
)
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from api.decision_service_client import list_review_queue as ds_list_review_queue
from api.decision_service_client import require_authoritative_response, validate_review_queue
from api.decision_service_client import review_decision as ds_review_decision
from api.irrigation_engineering_workspace import (
    manual_plan_window_and_quantities,
    manual_source_args,
    missing_manual_plan_constraints,
)
from api.platform_runtime import (
    UserSchema,
    _is_production,
    require_permission,
    tenant_connection,
)
from api.routers.rbac import load_specialties
from shared.security.gateway_deps import VerifiedIdentity, signed_identity, verified_approver
from shared.security.specialty_authority import require_specialty, same_actor

router = APIRouter()

_ENGINE_DOWN_CODES = {502, 503, 504}
_REVIEW_STATES = {"approve": "approved", "reject": "rejected"}


class DecisionReviewRequest(BaseModel):
    """طلب مراجعة مرشّح قرار (approve/reject) بضوابط التزامن والنَّسَب."""

    action: str  # "approve" | "reject"
    reason: str = ""
    expected_state: str = "pending_approval"
    candidate_lineage_id: str
    # IRRIGATION-APPROVAL-NOT-BOUND-TO-DECISION-VERSION-01: لازمةٌ للاعتماد (422) لا للرفض.
    decision_value_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    idempotency_key: str
    policy_version: str | None = None


@router.get("/api/v1/decisions/review-queue")
async def get_decision_review_queue(
    limit: int = 100,
    field_id: str | None = None,
    season_id: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.DECISION_APPROVE)),
):
    """WX-10.8 — authenticated BFF pass-through for the authoritative review queue."""
    if bool(field_id) != bool(season_id):
        raise HTTPException(status_code=422, detail="field_id and season_id required together")
    if limit < 1 or limit > 200:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 200")
    try:
        result = await ds_list_review_queue(
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            limit=limit,
            **({"field_id": field_id, "season_id": season_id} if field_id and season_id else {}),
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service unavailable — review queue not read"
            ) from exc
        raise
    validate_review_queue(result, str(user.tenant_id), field_id, season_id)
    return result


@router.get("/api/v1/decisions/{decision_id}/agronomic-evidence")
async def get_decision_agronomic_evidence_boundary(
    decision_id: str,
    user: UserSchema = Depends(require_permission(Permission.DECISION_APPROVE)),
):
    """Phase E — الدليل الزراعيّ الكامل (سياق/تاريخ/manifest/نباتيّ)؛ decision-service يملك الحقيقة.
    قراءة فقط، mirror/SoR-off ⇒ 503؛ DECISION_APPROVE قبل approve/reject؛ لا تحويل ولا تخليق."""
    from api.decision_service_client import (
        get_decision_agronomic_evidence as ds_get_decision_evidence,
    )

    try:
        result = await ds_get_decision_evidence(
            decision_id, tenant_id=str(user.tenant_id) if user.tenant_id else None
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service unavailable — evidence not read"
            ) from exc
        raise
    proven = (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("read_only") is True
        and user.tenant_id is not None
        and result.get("tenant_id") == str(user.tenant_id)
        and result.get("decision_id") == decision_id
        and isinstance(result.get("decision"), dict)
        and result["decision"].get("decision_id") == decision_id
    )
    if not proven:
        raise HTTPException(status_code=503, detail="non-authoritative evidence rejected")
    return result


async def _require_specialist_approval(
    decision_id: str, user: UserSchema, approver: UserSchema | VerifiedIdentity
) -> None:
    """F180-N04 (ADR-0052), only while SAHOOL_SPECIALTY_ENFORCE is on: before an approval is
    forwarded, read the candidate from its owner; if its decision type needs a specialty, the
    approver must hold it (server-side grant, v317) and must not be the candidate's creator.

    A type that needs no specialty is left to the role permission above and to decision-service's
    own separation of duties (with its single-operator exception). A specialist sign-off has no
    such exception: it is independent or it is not a sign-off. Unknown creator: refused. A decision
    type outside the policy (shared.security.specialty_authority) is refused, never waved through."""
    from api.decision_service_client import (
        get_decision_agronomic_evidence as ds_get_decision_evidence,
    )

    try:
        evidence = await ds_get_decision_evidence(
            decision_id, tenant_id=str(user.tenant_id) if user.tenant_id else None
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service unavailable — approval not applied"
            ) from exc
        raise
    decision = evidence.get("decision") if isinstance(evidence, dict) else None
    if not (
        evidence.get("authoritative") is True
        and user.tenant_id is not None
        and evidence.get("tenant_id") == str(user.tenant_id)
        and evidence.get("decision_id") == decision_id
        and isinstance(decision, dict)
        and decision.get("decision_id") == decision_id
    ):
        raise HTTPException(
            status_code=503, detail="non-authoritative candidate read — approval not applied"
        )
    try:
        required = specialty_for_decision(
            decision.get("decision_type"), decision.get("decision_value")
        )
    except AuthorityRefused as refused:  # a type outside the policy: never "no specialty"
        raise HTTPException(status_code=403, detail=refused.detail()) from None
    if required is None:
        return
    problem = specialist_approval_problem(decision, approver)
    if problem is not None:
        raise HTTPException(status_code=403, detail=problem.detail())
    try:
        held = await _held_specialties(user, approver)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — a failed grant read never reads as "granted"
        raise HTTPException(
            status_code=503, detail="specialty grants unavailable — approval not applied"
        ) from exc
    try:
        require_specialty(held, required)
    except AuthorityRefused as refused:
        raise HTTPException(status_code=403, detail=refused.detail()) from None


async def _held_specialties(
    user: UserSchema, approver: UserSchema | VerifiedIdentity
) -> frozenset[str] | None:
    """The approver's current grants (v317), read on the server under ``user``'s tenant."""
    async with tenant_connection(user) as conn:
        return await load_specialties(conn, approver)


def _approver_identity(request: Request | None, user: UserSchema) -> UserSchema | VerifiedIdentity:
    """The approver of record: the signed identity of this request (owner decision 2026-12-23,
    cryptographically signed approver identity; ADR-0053), bound to the JWT user's tenant.

    Refused when it names another user or tenant than the JWT ``user``. Without a signed identity:
    401 in production; development keeps the authenticated ``user``."""
    if request is None or (signed_identity(request) is None and not _is_production()):
        return user
    approver = verified_approver(request, tenant=str(user.tenant_id))
    if not same_actor(approver.user_id, user.user_id):
        raise HTTPException(status_code=403, detail="approver_identity_mismatch")
    return approver


@router.post("/api/v1/decisions/{decision_id}/review")
async def review_decision_candidate(
    decision_id: str,
    req: DecisionReviewRequest,
    user: UserSchema = Depends(require_permission(Permission.DECISION_APPROVE)),
    request: Request = None,  # FastAPI injects it; None only for a direct in-process call
):
    """WX-10.7 — مراجعة مُصرَّح بها لمرشّح ``pending_approval`` → ``approved|rejected``.

    الملكيّة: decision-service يملك الانتقال الآمِر (state machine + audit + transaction). هذه
    النقطة تفرض *مَن* يراجع (``DECISION_APPROVE``) وتُمرّر فقط؛ tenant من الـJWT، ``reviewed_by``
    من المستخدم. **fail-closed:** نجاحٌ بإثبات الخدمة فقط (آمِر مُدام، المستأجر والقرار والمراجِع
    والنَّسَب والبصمة مطابقة، state حالةُ الإجراء المطلوب)، وإلّا 503. لا تنفيذ."""
    approver = _approver_identity(request, user)
    if req.action == "approve" and specialty_enforcement_requested():
        await _require_specialist_approval(decision_id, user, approver)
    # decision-service verifies the same signed token itself: it does not take our word for who.
    token = request.headers.get("authorization") if request is not None else None
    payload = req.model_dump()  # كلُّ حقول الطلب، ومنها بصمةُ النسخة المعروضة ومفتاحُ عدم التكرار
    try:
        result = await ds_review_decision(
            decision_id,
            payload,
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            reviewed_by=approver.user_id,
            **({"approver_authorization": token} if token else {}),
        )
    except HTTPException as exc:
        # decision-service unavailable → fail closed as 503; 404/409/422 propagate verbatim.
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service unavailable — review not applied"
            ) from exc
        raise

    # fail-closed proof — a review is successful ONLY when the service proves the authoritative
    # transition of the same record with a real audit row. The platform never synthesizes this.
    proven = (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("decision_id") == decision_id
        and result.get("previous_state") == "pending_approval"
        and req.action in _REVIEW_STATES
        and result.get("state") == _REVIEW_STATES[req.action]
        and result.get("tenant_id") == str(user.tenant_id)
        and bool(result.get("review_id"))
        and result.get("reviewed_by") == user.user_id
        and bool(result.get("reviewed_at"))
        and result.get("candidate_lineage_id") == req.candidate_lineage_id
        # النسخةُ المعتمدة هي النسخةُ التي رآها المراجِع — يُثبتها الخادم لا يفترضها الموجِّه.
        and result.get("decision_value_digest") == req.decision_value_digest
    )
    if not proven:
        raise HTTPException(
            status_code=503,
            detail="decision-service did not confirm an authoritative review — fail-closed",
        )
    return {
        "authoritative": True,
        "persisted": True,
        "tenant_id": result["tenant_id"],
        "correlation_id": result.get("correlation_id"),
        "decision_id": decision_id,
        "state": result["state"],
        "previous_state": result["previous_state"],
        "review_id": result["review_id"],
        "reviewed_by": result["reviewed_by"],
        "reviewed_at": result["reviewed_at"],
        "candidate_lineage_id": result["candidate_lineage_id"],
        "decision_value_digest": result["decision_value_digest"],
        "replay": bool(result.get("replay", False)),
    }


class ExecutionPlanRequest(BaseModel):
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


@router.post("/api/v1/decisions/{decision_id}/execution-plan")
async def create_decision_execution_plan(
    decision_id: str,
    req: ExecutionPlanRequest,
    user: UserSchema = Depends(require_permission(Permission.DECISION_APPROVE)),
):
    """WX-10.9 thin BFF. Creates a planned record only; no dispatch/task/equipment effects."""
    from api.decision_service_client import create_execution_plan as ds_create_execution_plan

    try:
        result = await ds_create_execution_plan(
            decision_id,
            req.model_dump(),
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            created_by=user.user_id,
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service execution planning unavailable"
            ) from exc
        raise
    proven = (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("decision_id") == decision_id
        and result.get("review_id") == req.review_id
        and result.get("candidate_lineage_id") == req.candidate_lineage_id
        and result.get("plan_state") == "planned"
        and bool(result.get("execution_plan_id"))
        and bool(result.get("created_by"))
        and bool(result.get("created_at"))
    )
    if not proven:
        raise HTTPException(
            status_code=503, detail="decision-service did not prove an authoritative execution plan"
        )
    plan_digest = str(result.get("plan_digest") or "")
    if len(plan_digest) != 64:
        raise HTTPException(
            status_code=503, detail="decision-service omitted authoritative plan digest"
        )

    # IRR-X1.5: only an authoritative approved irrigation execution plan may become
    # a manual execution source. The free-form browser payload never becomes execution truth.
    if req.operation_type.strip().lower() == "manual_irrigation":
        c = req.constraints
        missing = missing_manual_plan_constraints(c)
        if missing:
            raise HTTPException(
                status_code=422,
                detail={"code": "MANUAL_IRRIGATION_PLAN_FIELDS_REQUIRED", "missing": missing},
            )
        if req.planned_start is None or req.planned_end is None:
            raise HTTPException(
                status_code=422,
                detail="planned_start and planned_end are required for manual irrigation",
            )
        try:
            requested = manual_plan_window_and_quantities(
                req.planned_start, req.planned_end, c, plan_digest
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        try:
            source_args = manual_source_args(result, req, user, decision_id, plan_digest, requested)
        except ValueError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        async with tenant_connection(user) as conn:
            inserted = await conn.execute(
                """INSERT INTO irrigation_manual_execution_sources (
                       tenant_id, execution_plan_id, decision_id, review_id, candidate_lineage_id,
                       field_id, season_id, system_id, target_depth_mm, target_volume_m3,
                       nominal_flow_m3_h, valid_from, valid_until, water_truth_digest,
                       plan_digest, source_payload, created_by
                   ) VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16::jsonb,$17)
                   ON CONFLICT (tenant_id,execution_plan_id) DO NOTHING""",
                *source_args,
            )
            # The source is append-only. A retry may find a row created by an older
            # producer; never report success unless it still matches the owner plan.
            if inserted != "INSERT 0 1":
                matched = await conn.fetchval(
                    """SELECT EXISTS (
                        SELECT 1 FROM irrigation_manual_execution_sources
                        WHERE tenant_id=$1::uuid AND execution_plan_id=$2::text
                          AND (decision_id, review_id, candidate_lineage_id, field_id,
                               season_id, system_id, target_depth_mm, target_volume_m3,
                               nominal_flow_m3_h, valid_from, valid_until, water_truth_digest,
                               plan_digest, source_payload, created_by)
                              IS NOT DISTINCT FROM
                              ($3::text,$4::text,$5::text,$6::text,$7::text,$8::text,
                               $9::numeric,$10::numeric,$11::numeric,$12::timestamptz,
                               $13::timestamptz,$14::char(64),$15::char(64),$16::jsonb,$17::text)
                    )""",
                    *source_args,
                )
                if matched is not True:
                    raise HTTPException(
                        status_code=409, detail="authoritative manual execution source conflict"
                    )

    return {
        "correlation_id": result.get("correlation_id"),
        "execution_plan_id": result["execution_plan_id"],
        "decision_id": decision_id,
        "review_id": result["review_id"],
        "candidate_lineage_id": result["candidate_lineage_id"],
        "plan_digest": plan_digest,
        "state": "planned",
        "replay": bool(result.get("replay", False)),
        "created_at": result["created_at"],
    }


class DispatchAuthorizationRequest(BaseModel):
    decision_id: str
    review_id: str
    candidate_lineage_id: str
    expected_plan_state: str = "planned"
    policy_version: str
    weather_snapshot_id: str
    resource_snapshot_id: str
    authorization_reason: str | None = None
    idempotency_key: str


@router.post("/api/v1/execution-plans/{execution_plan_id}/authorize-dispatch")
async def authorize_execution_plan_dispatch(
    execution_plan_id: str,
    req: DispatchAuthorizationRequest,
    user: UserSchema = Depends(require_permission(Permission.DECISION_DISPATCH_AUTHORIZE)),
):
    """WX-10.10 thin BFF. Persists authorization only; never dispatches or creates tasks."""
    from api.decision_service_client import authorize_dispatch as ds_authorize_dispatch

    try:
        result = await ds_authorize_dispatch(
            execution_plan_id,
            req.model_dump(),
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            authorized_by=user.user_id,
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service dispatch authorization unavailable"
            ) from exc
        raise
    require_authoritative_response(
        # A caller without a tenant has nothing a receipt can be bound to: fail closed.
        result if user.tenant_id else None,
        tenant_id=str(user.tenant_id),
        execution_plan_id=execution_plan_id,
        decision_id=req.decision_id,
        review_id=req.review_id,
        candidate_lineage_id=req.candidate_lineage_id,
        authorization_state="authorized",
        policy_version=req.policy_version,
        weather_snapshot_id=req.weather_snapshot_id,
        resource_snapshot_id=req.resource_snapshot_id,
        required=("dispatch_authorization_id", "authorized_by", "authorized_at"),
        proof_name="dispatch authorization",
    )
    return {
        "correlation_id": result.get("correlation_id"),
        "dispatch_authorization_id": result["dispatch_authorization_id"],
        "execution_plan_id": execution_plan_id,
        "decision_id": result["decision_id"],
        "review_id": result["review_id"],
        "candidate_lineage_id": result["candidate_lineage_id"],
        "state": "authorized",
        "replay": bool(result.get("replay", False)),
        "authorized_at": result["authorized_at"],
    }


class ExecutionRequest(BaseModel):
    dispatch_authorization_id: str
    execution_plan_id: str
    decision_id: str
    target_type: str
    target_id: str
    operation_type: str
    command_payload: dict = {}
    idempotency_key: str


@router.post("/api/v1/dispatch-authorizations/{dispatch_authorization_id}/execute")
async def create_authorized_execution_request(
    dispatch_authorization_id: str,
    req: ExecutionRequest,
    user: UserSchema = Depends(require_permission(Permission.DECISION_EXECUTE)),
):
    """WX-10.11a thin BFF; persists one queued task/equipment execution request."""
    from api.decision_service_client import create_execution_request as ds_create_execution_request

    try:
        result = await ds_create_execution_request(
            dispatch_authorization_id,
            req.model_dump(),
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            requested_by=user.user_id,
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service execution unavailable"
            ) from exc
        raise
    require_authoritative_response(
        result,
        tenant_id=str(user.tenant_id),
        dispatch_authorization_id=dispatch_authorization_id,
        execution_plan_id=req.execution_plan_id,
        decision_id=req.decision_id,
        target_type=req.target_type,
        target_id=req.target_id,
        operation_type=req.operation_type,
        execution_state="queued",
        requested_by=user.user_id,
        required=("execution_request_id", "requested_at"),
        proof_name="execution request",
    )
    return {
        "correlation_id": result.get("correlation_id"),
        "execution_request_id": result["execution_request_id"],
        "dispatch_authorization_id": dispatch_authorization_id,
        "execution_plan_id": result["execution_plan_id"],
        "decision_id": result["decision_id"],
        "target_type": result["target_type"],
        "target_id": result["target_id"],
        "operation_type": result["operation_type"],
        "state": "queued",
        "replay": bool(result.get("replay", False)),
        "requested_at": result["requested_at"],
    }


class ExecutionOutcomeVerificationRequest(BaseModel):
    execution_plan_id: str
    dispatch_authorization_id: str
    decision_id: str
    receipt_id: str
    verification_state: str
    evidence_snapshot_id: str
    actual: dict = {}
    metrics: dict = {}
    idempotency_key: str


@router.post("/api/v1/execution-requests/{execution_request_id}/verify-outcome")
async def verify_execution_outcome_boundary(
    execution_request_id: str,
    req: ExecutionOutcomeVerificationRequest,
    user: UserSchema = Depends(require_permission(Permission.DECISION_EXECUTE)),
):
    """WX-10.12 thin BFF; decision-service persists the immutable canonical outcome."""
    from api.decision_service_client import verify_execution_outcome as ds_verify_execution_outcome

    try:
        result = await ds_verify_execution_outcome(
            execution_request_id,
            req.model_dump(),
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            verified_by=user.user_id,
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service outcome verification unavailable"
            ) from exc
        raise
    require_authoritative_response(
        result if user.tenant_id else None,
        tenant_id=str(user.tenant_id),
        execution_request_id=execution_request_id,
        execution_plan_id=req.execution_plan_id,
        dispatch_authorization_id=req.dispatch_authorization_id,
        decision_id=req.decision_id,
        receipt_id=req.receipt_id,
        verification_state=req.verification_state,
        evidence_snapshot_id=req.evidence_snapshot_id,
        required=("outcome_id", "verified_by", "verified_at"),
        proof_name="outcome",
    )
    return {
        "outcome_id": result["outcome_id"],
        "execution_request_id": execution_request_id,
        "decision_id": result["decision_id"],
        "state": result["verification_state"],
        "success": result["success"],
        "evidence_snapshot_id": result["evidence_snapshot_id"],
        "replay": bool(result.get("replay", False)),
        "verified_at": result["verified_at"],
    }


class LearningAttributionRequest(BaseModel):
    model_id: str
    feature_set_id: str | None = None
    attribution_method: str = "verified_outcome"
    label: str
    weight: float = 1.0
    evidence_snapshot_id: str
    idempotency_key: str
    metadata: dict = {}


@router.post("/api/v1/outcomes/{outcome_id}/learning-attribution")
async def create_learning_attribution_boundary(
    outcome_id: str,
    req: LearningAttributionRequest,
    user: UserSchema = Depends(require_permission(Permission.DECISION_LEARNING_ATTRIBUTE)),
):
    """WX-10.13 thin BFF; attribution only, never a model mutation."""
    from api.decision_service_client import create_learning_attribution as ds_create_attribution

    try:
        result = await ds_create_attribution(
            outcome_id,
            req.model_dump(),
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            attributed_by=user.user_id,
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service learning attribution unavailable"
            ) from exc
        raise
    require_authoritative_response(
        result if user.tenant_id else None,
        tenant_id=str(user.tenant_id),
        outcome_id=outcome_id,
        model_id=req.model_id,
        feature_set_id=req.feature_set_id,
        attribution_method=req.attribution_method,
        label=req.label,
        evidence_snapshot_id=req.evidence_snapshot_id,
        learning_state="attributed",
        required=("learning_attribution_id", "attributed_by", "attributed_at"),
        proof_name="learning attribution",
    )
    return {
        "learning_attribution_id": result["learning_attribution_id"],
        "outcome_id": outcome_id,
        "decision_id": result["decision_id"],
        "execution_request_id": result["execution_request_id"],
        "model_id": result["model_id"],
        "feature_set_id": result["feature_set_id"],
        "label": result["label"],
        "weight": result["weight"],
        "learning_state": "attributed",
        "replay": bool(result.get("replay", False)),
        "attributed_at": result["attributed_at"],
    }


@router.get("/api/v1/learning/calibration-dataset")
async def read_calibration_dataset_boundary(
    model_id: str,
    feature_set_id: str | None = None,
    limit: int = 500,
    user: UserSchema = Depends(require_permission(Permission.DECISION_LEARNING_ATTRIBUTE)),
):
    """WX-11.1 thin BFF; returns immutable calibration evidence only."""
    from api.decision_service_client import get_calibration_dataset

    try:
        result = await get_calibration_dataset(
            model_id=model_id,
            feature_set_id=feature_set_id,
            limit=limit,
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service calibration dataset unavailable"
            ) from exc
        raise
    proven = (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("read_only") is True
        and result.get("model_id") == model_id
        and result.get("feature_set_id") == feature_set_id
        and isinstance(result.get("items"), list)
    )
    if not proven:
        raise HTTPException(
            status_code=503,
            detail="decision-service did not prove an authoritative calibration dataset",
        )
    return result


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


@router.post("/api/v1/learning/evaluation-runs")
async def register_model_evaluation_boundary(
    req: ModelEvaluationRunRequest,
    user: UserSchema = Depends(require_permission(Permission.DECISION_LEARNING_ATTRIBUTE)),
):
    """WX-11.2 BFF: register evaluated candidate metadata; no training or promotion."""
    from api.decision_service_client import create_model_evaluation_run

    try:
        result = await create_model_evaluation_run(
            req.model_dump(),
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            evaluated_by=user.user_id,
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service evaluation registry unavailable"
            ) from exc
        raise
    proven = (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("model_id") == req.model_id
        and result.get("feature_set_id") == req.feature_set_id
        and result.get("dataset_fingerprint") == req.dataset_fingerprint
        and result.get("dataset_count") == req.dataset_count
        and result.get("candidate_artifact_digest") == req.candidate_artifact_digest.lower()
        and result.get("evaluation_state") == "evaluated"
        and bool(result.get("evaluation_run_id"))
        and bool(result.get("evaluated_by"))
    )
    if not proven:
        raise HTTPException(
            status_code=503, detail="decision-service did not prove an authoritative evaluation run"
        )
    return result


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


@router.post("/api/v1/learning/promotion-decisions")
async def register_model_promotion_decision_boundary(
    req: ModelPromotionDecisionRequest,
    user: UserSchema = Depends(require_permission(Permission.DECISION_LEARNING_ATTRIBUTE)),
):
    """WX-11.3 BFF: record policy eligibility/rejection; never activate a model."""
    from api.decision_service_client import create_model_promotion_decision

    try:
        result = await create_model_promotion_decision(
            req.model_dump(),
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            decided_by=user.user_id,
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service promotion decision unavailable"
            ) from exc
        raise
    proven = (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("evaluation_run_id") == req.evaluation_run_id
        and result.get("policy_version") == req.policy_version
        and result.get("decision_state") in {"promotion_eligible", "promotion_rejected"}
        and bool(result.get("promotion_decision_id"))
        and bool(result.get("candidate_artifact_digest"))
        and bool(result.get("decided_by"))
    )
    if not proven:
        raise HTTPException(
            status_code=503,
            detail="decision-service did not prove an authoritative promotion decision",
        )
    return result


class ModelActivationRequest(BaseModel):
    promotion_decision_id: str
    target_environment: str
    idempotency_key: str
    metadata: dict = Field(default_factory=dict)


@router.post("/api/v1/learning/activation-requests")
async def register_model_activation_request_boundary(
    req: ModelActivationRequest,
    user: UserSchema = Depends(require_permission(Permission.DECISION_MODEL_ACTIVATION_REQUEST)),
):
    """WX-11.4 BFF: create a pending activation request; never mutate registry state."""
    from api.decision_service_client import create_model_activation_request

    try:
        result = await create_model_activation_request(
            req.model_dump(),
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            requested_by=user.user_id,
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service activation request unavailable"
            ) from exc
        raise
    proven = (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("promotion_decision_id") == req.promotion_decision_id
        and result.get("target_environment") == req.target_environment
        and result.get("requested_state") == "pending_activation_approval"
        and bool(result.get("activation_request_id"))
        and bool(result.get("candidate_artifact_digest"))
        and bool(result.get("requested_by"))
    )
    if not proven:
        raise HTTPException(
            status_code=503,
            detail="decision-service did not prove an authoritative activation request",
        )
    return result


class ModelActivationReview(BaseModel):
    review_decision: str
    review_reason: str | None = None
    registry_alias: str | None = None
    previous_artifact_uri: str | None = None
    previous_artifact_digest: str | None = None
    idempotency_key: str
    metadata: dict = Field(default_factory=dict)


@router.post("/api/v1/learning/activation-requests/{activation_request_id}/review")
async def review_model_activation_request_boundary(
    activation_request_id: str,
    req: ModelActivationReview,
    user: UserSchema = Depends(require_permission(Permission.DECISION_MODEL_ACTIVATION_APPROVE)),
):
    """WX-11.5 BFF: governed review and queued registry command; never mutates an alias directly."""
    from api.decision_service_client import review_model_activation_request

    try:
        result = await review_model_activation_request(
            activation_request_id,
            req.model_dump(),
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            reviewed_by=user.user_id,
        )
    except HTTPException as exc:
        if exc.status_code in _ENGINE_DOWN_CODES:
            raise HTTPException(
                status_code=503, detail="decision-service activation review unavailable"
            ) from exc
        raise
    proven = (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("activation_request_id") == activation_request_id
        and result.get("review_decision") == req.review_decision
        and bool(result.get("activation_review_id"))
        and bool(result.get("reviewed_by"))
    )
    if req.review_decision == "approved":
        command = result.get("activation_command") or {}
        proven = (
            proven
            and command.get("command_state") == "queued"
            and command.get("registry_alias") == req.registry_alias
            and command.get("previous_artifact_digest") == str(req.previous_artifact_digest).lower()
            and bool(command.get("activation_command_id"))
        )
    else:
        proven = proven and result.get("activation_command") is None
    if not proven:
        raise HTTPException(
            status_code=503,
            detail="decision-service did not prove an authoritative activation review",
        )
    return result


class RegistryActivationClaim(BaseModel):
    adapter_id: str
    delivery_token: str


@router.post("/api/v1/learning/activation-commands/{activation_command_id}/claim")
async def claim_registry_activation_command_bff(
    activation_command_id: str,
    req: RegistryActivationClaim,
    user: UserSchema = Depends(require_permission(Permission.DECISION_MODEL_REGISTRY_EXECUTE)),
):
    from api.decision_service_client import claim_model_registry_activation_command

    result = await claim_model_registry_activation_command(
        activation_command_id,
        req.model_dump(),
        tenant_id=str(user.tenant_id) if user.tenant_id else None,
    )
    require_authoritative_response(
        result,
        tenant_id=str(user.tenant_id),
        activation_command_id=activation_command_id,
        adapter_id=req.adapter_id,
        claim_state="claimed",
        required=("activation_claim_id",),
        proof_name="registry claim",
    )
    return result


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


@router.post("/api/v1/learning/activation-commands/{activation_command_id}/receipt")
async def record_registry_activation_receipt_bff(
    activation_command_id: str,
    req: RegistryActivationReceipt,
    user: UserSchema = Depends(require_permission(Permission.DECISION_MODEL_REGISTRY_EXECUTE)),
):
    from api.decision_service_client import record_model_registry_activation_receipt

    result = await record_model_registry_activation_receipt(
        activation_command_id,
        req.model_dump(),
        tenant_id=str(user.tenant_id) if user.tenant_id else None,
        recorded_by=user.user_id,
    )
    require_authoritative_response(
        result,
        tenant_id=str(user.tenant_id),
        activation_command_id=activation_command_id,
        adapter_id=req.adapter_id,
        recorded_by=user.user_id,
        receipt_state=req.receipt_state,
        active_artifact_digest=req.active_artifact_digest.lower()
        if req.active_artifact_digest
        else None,
        required=("activation_receipt_id",),
        proof_name="registry receipt",
    )
    return result


class RegistryRollbackCommand(BaseModel):
    reason: str
    idempotency_key: str


@router.post("/api/v1/learning/activation-receipts/{activation_receipt_id}/rollback-command")
async def create_registry_rollback_command_bff(
    activation_receipt_id: str,
    req: RegistryRollbackCommand,
    user: UserSchema = Depends(require_permission(Permission.DECISION_MODEL_REGISTRY_EXECUTE)),
):
    from api.decision_service_client import create_model_registry_rollback_command

    result = await create_model_registry_rollback_command(
        activation_receipt_id,
        req.model_dump(),
        tenant_id=str(user.tenant_id) if user.tenant_id else None,
        requested_by=user.user_id,
    )
    require_authoritative_response(
        result,
        tenant_id=str(user.tenant_id),
        activation_receipt_id=activation_receipt_id,
        requested_by=user.user_id,
        command_state="queued",
        required=("rollback_command_id",),
        proof_name="rollback command",
    )
    return result
