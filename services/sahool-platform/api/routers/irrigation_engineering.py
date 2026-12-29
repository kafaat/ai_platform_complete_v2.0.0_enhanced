"""IRR-X1 vendor-neutral irrigation engineering endpoints."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Annotated

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict

from api.command_store import CommandSource, CommandStore
from api.idempotency import _idem_key, _idempotent, model_digest
from api.decision_service_client import get_execution_plan_state
from api.farm_scope import (
    ON_VISIBLE_MANUAL,
    locked_manual_execution,
    refuse_ungranted_field,
)
from api.irrigation_closed_loop_runtime import book_verified_irrigation, unbooked_manual_refusal
from api.irrigation_commissioning_runtime import (
    CURRENT_CERTIFICATE_SQL,
    CommissioningAnswer,
    CommissioningCertificate,
    CommissioningRequest,
    ExecutionAuthorization,
    ExecutionAuthorizationRequest,
    authorize_execution,
    build_commissioning_certificate,
    persist_commissioning_certificate,
    store_commissioning_record,
)
from api.irrigation_engineering_contracts import CapabilityGraphPublicationRequest
from api.irrigation_engineering_workspace import (
    EngineeringCalculationRequest,
    EngineeringResult,
    InteractiveIrrigationCalculationRequest,
    InteractiveIrrigationCalculationResult,
    IrrigationSystemSpecification,  # noqa: F401 - request-schema compatibility
    ReservoirBoosterNetworkRequest,
    ReservoirBoosterNetworkResult,
    WaterDemandInput,  # noqa: F401 - request-schema compatibility
    calculate_interactive_irrigation_engineering,
    calculate_irrigation_engineering,
    calculate_reservoir_booster_network,
)
from api.irrigation_manual_execution import (
    ApprovedPlanRefused,
    DeviationReasonRequired,
    ManualAsAppliedResult,  # noqa: F401 - response-schema compatibility
    ManualConfirmationResult,
    ManualExecutionConfirmation,  # noqa: F401 - request-schema compatibility
    ManualExecutionConfirmRequest,
    ManualExecutionState,
    ManualExecutionTransitionRequest,
    ManualRecommendationInput,
    ManualReservationRefused,
    derive_manual_as_applied,
    live_plan_recheck,
    manual_reservation_fields,
    manual_transition_reservation,
    settle_confirmed_manual_execution,
    transition_manual_execution,
)
from api.irrigation_manual_ledger_bridge import (
    ManualExecutionVerifyRequest,
    ManualVerificationInput,  # noqa: F401 - request-schema compatibility
    ManualVerificationResult,
    build_manual_water_ledger_event,
    verify_manual_as_applied,
)
from api.persisted_canonical_repositories import (
    CapabilityInputsUnavailable,
    publish_irrigation_capability_graph,
)
from api.platform_runtime import get_pool, require_permission, tenant_connection
from api.routers.rbac import require_specialist_approver

router = APIRouter(prefix="/api/v1/irrigation/engineering", tags=["irrigation-engineering"])


@router.post("/calculate", response_model=EngineeringResult)
async def calculate_engineering(
    req: EngineeringCalculationRequest,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_VIEW)),
) -> EngineeringResult:
    # Tenant identity is server-authoritative. Reject cross-tenant payloads before calculation.
    if str(req.specification.tenant_id) != str(user.tenant_id):
        raise HTTPException(status_code=403, detail="tenant mismatch")
    try:
        return calculate_irrigation_engineering(req.specification, req.water_demand)
    except (OverflowError, ZeroDivisionError) as exc:
        raise HTTPException(422, detail="the result exceeds the numeric range") from exc


@router.post("/interactive-calculate", response_model=InteractiveIrrigationCalculationResult)
async def calculate_interactive_engineering(
    req: InteractiveIrrigationCalculationRequest,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_VIEW)),
) -> InteractiveIrrigationCalculationResult:
    if str(req.specification.tenant_id) != str(user.tenant_id):
        raise HTTPException(status_code=403, detail="tenant mismatch")
    try:
        return calculate_interactive_irrigation_engineering(req)
    except (OverflowError, ZeroDivisionError) as exc:
        raise HTTPException(422, detail="the result exceeds the numeric range") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/network-calculate", response_model=ReservoirBoosterNetworkResult)
async def calculate_network_engineering(
    req: ReservoirBoosterNetworkRequest,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_VIEW)),
) -> ReservoirBoosterNetworkResult:
    if str(req.tenant_id) != str(user.tenant_id):
        raise HTTPException(status_code=403, detail="tenant mismatch")
    try:
        return calculate_reservoir_booster_network(req)
    except (OverflowError, ZeroDivisionError) as exc:
        raise HTTPException(422, detail="the result exceeds the numeric range") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/projects/{project_id}/capability-graph")
async def publish_capability_graph(
    project_id: uuid.UUID,
    req: CapabilityGraphPublicationRequest,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
    field_id: str | None = None,
    key: Annotated[str | None, Depends(_idem_key)] = None,
) -> dict:
    from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
    from api.field_integrations import enabled_links

    tenant = str(user.tenant_id)
    async with tenant_connection(user) as conn:
        async def publish():
            try:
                graph = await publish_irrigation_capability_graph(
                    conn, tenant_id=tenant, project_id=project_id, **req.model_dump()
                )
            except CapabilityInputsUnavailable as exc:
                raise HTTPException(status_code=404, detail="CAPABILITY_INPUTS_UNAVAILABLE") from exc
            return graph.to_dict()

        # Preserve unkeyed engineering clients. The browser supplies both field and retry key.
        if field_id is None and not key:
            return await publish()
        if not key or not field_id:
            raise HTTPException(422, "field_and_publication_key_required")
        await require_server_farm_scope(conn, user)
        farm = await conn.fetchval(
            """SELECT f.farm_id FROM irrigation_projects p
                JOIN fields f ON (f.tenant_id,f.field_id)=(p.tenant_id,p.field_id)
                WHERE p.tenant_id=$1::uuid AND p.id=$2 AND f.field_id=$3
                  AND (p.farm_id IS NULL OR p.farm_id=f.farm_id)
                  AND p.lifecycle_state <> 'retired' FOR SHARE OF f,p""",
            tenant, project_id, field_id,
        )
        if not farm or not allowed_on_server_farm(user, Permission.IRRIGATION_MANAGE, farm):
            raise HTTPException(404, "project_unavailable")
        if not (await enabled_links(conn, tenant, field_id, ["graph"]))["graph"]:
            raise HTTPException(403, "publication_disabled")
        return await _idempotent(
            CommandStore(get_pool(), conn=conn), key, publish,
            command_type="irrigation.graph.publish", source=CommandSource.WEB,
            actor_id=str(user.user_id), tenant_id=tenant,
            payload={"project_id": str(project_id), "field_id": field_id},
            request_digest=model_digest(req, [str(project_id), field_id, farm, str(user.user_id)]),
        )

# ── IRR-X1.1 Digital Commissioning Runtime ───────────────────────────────────
@router.post("/commissioning/certificates", response_model=CommissioningAnswer)
async def issue_commissioning_certificate(
    req: CommissioningRequest,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
    idempotency_key: str | None = Header(None),
) -> CommissioningAnswer:
    if hasattr(req, "record"):  # a valve's flow test or a field's soak (ADR-0060)
        return await store_commissioning_record(user, req, idempotency_key)
    if str(req.tenant_id) != str(user.tenant_id):
        raise HTTPException(status_code=403, detail="tenant mismatch")
    certificate = build_commissioning_certificate(req)
    try:
        async with tenant_connection(user) as conn:
            await persist_commissioning_certificate(
                conn, user, certificate, req.specification_version
            )
    except Exception as exc:
        # Preserve conflict semantics for duplicate version/digest; do not claim persistence.
        if not any(word in str(exc).lower() for word in ("duplicate", "unique")):
            raise
        raise HTTPException(409, "commissioning certificate conflict") from exc
    return certificate


@router.get("/commissioning/systems/{system_id}/current", response_model=CommissioningCertificate)
async def get_current_commissioning_certificate(
    system_id: str,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_VIEW)),
) -> CommissioningCertificate:
    async with tenant_connection(user) as conn:
        row = await conn.fetchrow(CURRENT_CERTIFICATE_SQL, str(user.tenant_id), system_id)
    if row is None:
        raise HTTPException(status_code=404, detail="NO_VALID_COMMISSIONING_CERTIFICATE")
    snapshot = row["snapshot"]
    if isinstance(snapshot, str):
        snapshot = json.loads(snapshot)
    return CommissioningCertificate.model_validate(snapshot)


@router.post("/commissioning/authorize", response_model=ExecutionAuthorization)
async def evaluate_execution_authorization(
    req: ExecutionAuthorizationRequest,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
) -> ExecutionAuthorization:
    """Evaluate hypothetical eligibility only. Client flags do not approve a decision.

    This endpoint does not issue or persist dispatch authority, create execution requests,
    or enqueue device work. A positive execution_allowed describes this scenario only.
    """
    if req.certificate and str(req.certificate.tenant_id) != str(user.tenant_id):
        raise HTTPException(status_code=403, detail="tenant mismatch")
    certificate = req.certificate
    if certificate is not None and req.requested_mode in {"supervised", "automated"}:
        # The request is a reference, not authority to execute. Re-read the owner.
        try:
            current = await get_current_commissioning_certificate(certificate.system_id, user)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            current = None
        certificate = current if current == certificate else None
    return authorize_execution(
        requested_mode=req.requested_mode,
        certificate=certificate,
        now=datetime.now(UTC),
        decision_approved=req.decision_approved,
        telemetry_fresh=req.telemetry_fresh,
        blocking_alarm=req.blocking_alarm,
        execution_window_valid=req.execution_window_valid,
        adapter_capable=req.adapter_capable,
    )


# ── IRR-X1.2 Manual Execution Lifecycle ─────────────────────────────────────
class ManualExecutionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    execution_plan_id: str
    mode: str
    idempotency_key: str


@router.get("/manual-executions")
async def list_manual_executions(
    field_id: str,
    season_id: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_VIEW)),
) -> list[dict]:
    """Return tenant-scoped manual executions for operator workflow display.

    The endpoint is read-only and never synthesizes a recommendation. RLS plus the
    explicit tenant predicate keep the response scoped even if the query changes.
    """
    async with tenant_connection(user) as conn:
        rows = await conn.fetch(
            f"""SELECT execution_id, field_id, season_id, system_id, recommendation_id,
                      decision_id, execution_plan_id, plan_digest, water_truth_digest, execution_mode, state, target_depth_mm, target_volume_m3,
                      nominal_flow_m3_h, valid_from, valid_until, approved_at,
                      started_at, stopped_at, confirmed_at, verified_at,
                      reconciled_at, completion_ratio, ledger_eligible, as_applied,
                      as_applied_digest, verification, created_at, updated_at
                 FROM irrigation_manual_executions
                WHERE tenant_id=$1::uuid AND field_id=$2
                  AND ($3::text IS NULL OR season_id=$3) AND {ON_VISIBLE_MANUAL}
                ORDER BY created_at DESC
                LIMIT 100""",
            str(user.tenant_id),
            field_id,
            season_id,
        )
    result: list[dict] = []
    for row in rows:
        item = dict(row)
        for key in ("as_applied", "verification"):
            if isinstance(item.get(key), str):
                item[key] = json.loads(item[key])
        result.append(item)
    return result


@router.post("/manual-executions")
async def create_manual_execution(
    req: ManualExecutionCreateRequest,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
) -> dict:
    if req.mode not in {"manual_estimated", "manual_measured"}:
        raise HTTPException(status_code=409, detail="MANUAL_EXECUTION_MODE_REQUIRED")
    async with tenant_connection(user) as conn:
        async with conn.transaction():
            source = await conn.fetchrow(
                """SELECT * FROM irrigation_manual_execution_sources
                    WHERE tenant_id=$1::uuid AND execution_plan_id=$2 FOR UPDATE""",
                str(user.tenant_id),
                req.execution_plan_id,
            )
            if source is None:
                raise HTTPException(
                    status_code=404, detail="AUTHORITATIVE_MANUAL_IRRIGATION_PLAN_NOT_FOUND"
                )
            await refuse_ungranted_field(
                conn, user, source["field_id"], "AUTHORITATIVE_MANUAL_IRRIGATION_PLAN_NOT_FOUND"
            )
            now = datetime.now(UTC)
            if source["valid_until"] <= now:
                raise HTTPException(status_code=409, detail="EXECUTION_PLAN_EXPIRED")
            if req.mode == "manual_estimated" and source["nominal_flow_m3_h"] is None:
                raise HTTPException(
                    status_code=409, detail="NOMINAL_FLOW_REQUIRED_FOR_ESTIMATED_MODE"
                )
            # v190 permits only one execution per owner plan. The source row lock
            # above serializes attempts for that plan, including different keys.
            if await conn.fetchval(
                """SELECT EXISTS (
                       SELECT 1 FROM irrigation_manual_executions
                       WHERE tenant_id=$1::uuid AND execution_plan_id=$2
                         AND idempotency_key <> $3
                   )""",
                str(user.tenant_id),
                req.execution_plan_id,
                req.idempotency_key,
            ):
                raise HTTPException(status_code=409, detail="MANUAL_EXECUTION_PLAN_ALREADY_USED")
            execution_id = str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"{user.tenant_id}:{req.execution_plan_id}:{req.idempotency_key}",
                )
            )
            row = await conn.fetchrow(
                """INSERT INTO irrigation_manual_executions (
                       execution_id, tenant_id, field_id, season_id, system_id,
                       recommendation_id, recommendation_digest, decision_id, execution_plan_id,
                       plan_digest, water_truth_digest, execution_mode, state,
                       target_depth_mm, target_volume_m3, nominal_flow_m3_h,
                       valid_from, valid_until, idempotency_key, created_by
                   ) VALUES ($1::uuid,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,'recommended',
                             $13,$14,$15,$16,$17,$18,$19)
                   ON CONFLICT (tenant_id,idempotency_key) DO UPDATE
                     SET updated_at=irrigation_manual_executions.updated_at
                   RETURNING *, (xmax <> 0) AS idempotent_replay""",
                execution_id,
                str(user.tenant_id),
                source["field_id"],
                source["season_id"],
                source["system_id"],
                source["execution_plan_id"],
                source["plan_digest"],
                source["decision_id"],
                source["execution_plan_id"],
                source["plan_digest"],
                source["water_truth_digest"],
                req.mode,
                source["target_depth_mm"],
                source["target_volume_m3"],
                source["nominal_flow_m3_h"],
                source["valid_from"],
                source["valid_until"],
                req.idempotency_key,
                str(user.user_id),
            )
            if (
                row["execution_plan_id"] != req.execution_plan_id
                or row["plan_digest"] != source["plan_digest"]
            ):
                raise HTTPException(status_code=409, detail="IDEMPOTENCY_KEY_SOURCE_MISMATCH")
            if row["execution_mode"] != req.mode:
                raise HTTPException(status_code=409, detail="IDEMPOTENCY_KEY_MODE_MISMATCH")
            if not row["idempotent_replay"]:  # a new one, and only while its plan's advice holds
                target = ManualExecutionState.RECOMMENDED
                await _live_plan_recheck(row, str(user.tenant_id), conn=conn, target=target)
    return {
        "execution_id": str(row["execution_id"]),
        "state": row["state"],
        "execution_plan_id": row["execution_plan_id"],
        "decision_id": row["decision_id"],
        "plan_digest": row["plan_digest"],
        "idempotent": bool(row["idempotent_replay"]),
    }


async def _append_execution_event(conn, user, execution_id, from_state, to_state, body) -> None:
    """Append-only lifecycle event with its actor; the digest is over the canonical body."""
    await conn.execute(
        """INSERT INTO irrigation_manual_execution_events
           (tenant_id,execution_id,from_state,to_state,actor_id,payload,event_digest)
           VALUES ($1::uuid,$2::uuid,$3,$4,$5,$6::jsonb,$7) ON CONFLICT DO NOTHING""",
        str(user.tenant_id),
        execution_id,
        from_state,
        to_state,
        str(user.user_id),
        json.dumps(body),
        __import__("hashlib").sha256(json.dumps(body, sort_keys=True).encode()).hexdigest(),
    )


async def _live_plan_recheck(row, tenant_id: str, **window) -> dict:
    """IRRIGATION-MANUAL-EXECUTION-NOT-RECHECKED-AT-ACTION-01 — fail closed as 409 (see
    ``live_plan_recheck``); the plan-state reader is looked up here so tests can replace it."""
    try:
        return await live_plan_recheck(
            row, tenant_id, fetch_state=get_execution_plan_state, **window
        )
    except ApprovedPlanRefused as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post("/manual-executions/{execution_id}/transition")
async def transition_manual_execution_endpoint(
    execution_id: str,
    req: ManualExecutionTransitionRequest,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
) -> dict:
    async with tenant_connection(user) as conn:
        async with conn.transaction():
            row = await locked_manual_execution(conn, user, execution_id)
            current = ManualExecutionState(row["state"])
            if req.target_state in {ManualExecutionState.VERIFIED, ManualExecutionState.RECONCILED}:
                raise HTTPException(
                    status_code=409, detail="USE_GOVERNED_VERIFY_OR_RECONCILE_ENDPOINT"
                )
            try:
                target = transition_manual_execution(current, req.target_state)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if target in {ManualExecutionState.APPROVED, ManualExecutionState.STARTED} and row[
                "valid_until"
            ] <= datetime.now(UTC):
                raise HTTPException(status_code=409, detail="EXECUTION_WINDOW_EXPIRED")
            if target == ManualExecutionState.APPROVED:
                await require_specialist_approver(conn, user, "irrigation", row["created_by"])
            plan_recheck = await _live_plan_recheck(
                row, str(user.tenant_id), conn=conn, target=target
            )
            try:  # DECISION-01: approve reserves, start activates, cancel releases the water
                reservation = await manual_transition_reservation(
                    conn,
                    tenant_id=str(user.tenant_id),
                    row=row,
                    execution_id=execution_id,
                    current=current,
                    target=target,
                    req=req,
                )
            except ManualReservationRefused as exc:
                raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
            column = {
                ManualExecutionState.APPROVED: "approved_at",
                ManualExecutionState.STARTED: "started_at",
                ManualExecutionState.STOPPED: "stopped_at",
                ManualExecutionState.VERIFIED: "verified_at",
                ManualExecutionState.RECONCILED: "reconciled_at",
            }.get(target)
            if column:
                await conn.execute(
                    f"UPDATE irrigation_manual_executions SET state=$2, {column}=now(), updated_at=now() WHERE execution_id=$1::uuid",
                    execution_id,
                    target.value,
                )
            else:
                await conn.execute(
                    "UPDATE irrigation_manual_executions SET state=$2, updated_at=now() WHERE execution_id=$1::uuid",
                    execution_id,
                    target.value,
                )
            event_body = {
                "execution_id": execution_id,
                "from": current.value,
                "to": target.value,
                "actor": str(user.user_id),
            }
            if plan_recheck:
                event_body["plan_recheck"] = plan_recheck
            event_body.update(manual_reservation_fields(reservation, req.emergency_reason))
            await _append_execution_event(
                conn, user, execution_id, current.value, target.value, event_body
            )
    return {
        "execution_id": execution_id,
        "state": target.value,
        **manual_reservation_fields(reservation),
    }


@router.post("/manual-executions/{execution_id}/confirm", response_model=ManualConfirmationResult)
async def confirm_manual_execution(
    execution_id: str,
    req: ManualExecutionConfirmRequest,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
    key: Annotated[str | None, Depends(_idem_key)] = None,
) -> ManualConfirmationResult:
    async with tenant_connection(user) as conn:
        async with conn.transaction():
            row = await locked_manual_execution(conn, user, execution_id)
            if req.recovery_field_id is not None or req.recovery_farm_id is not None:
                from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
                from api.field_integrations import enabled_links

                if not key or req.recovery_field_id != row["field_id"] or not req.recovery_farm_id:
                    raise HTTPException(409, "manual_recovery_scope_missing")
                await require_server_farm_scope(conn, user)
                tenant = str(user.tenant_id)
                farm = await conn.fetchval(
                    "SELECT farm_id FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 FOR SHARE",
                    tenant, row["field_id"],
                )
                if (farm != req.recovery_farm_id
                        or not allowed_on_server_farm(user, Permission.IRRIGATION_MANAGE, farm)
                        or not (await enabled_links(conn, tenant, row["field_id"], ["manual"]))["manual"]):
                    raise HTTPException(403, "manual_recovery_not_authorized")

            async def record():
                result = await _record_confirmation(conn, user, execution_id, req, row)
                return result.model_dump(mode="json")

            if not key:
                return await _record_confirmation(conn, user, execution_id, req, row)
            result = await _idempotent(
                CommandStore(get_pool(), conn=conn), key, record,
                command_type="manual_execution.confirm", actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id), payload={"execution_id": execution_id},
                request_digest=model_digest(req, [execution_id, str(user.user_id)]),
            )
            return ManualConfirmationResult.model_validate(result)


async def _record_confirmation(conn, user, execution_id, req, row):
    if row["state"] != ManualExecutionState.STOPPED.value:
        raise HTTPException(
            status_code=409, detail="EXECUTION_MUST_BE_STOPPED_BEFORE_CONFIRMATION"
        )
    plan_recheck = await _live_plan_recheck(
        row,
        str(user.tenant_id),
        conn=conn,
        target=ManualExecutionState.CONFIRMED,
        executed_from=req.confirmation.started_at,
        executed_until=req.confirmation.stopped_at,
    )
    rec = ManualRecommendationInput(
        execution_id=str(row["execution_id"]),
        tenant_id=str(row["tenant_id"]),
        field_id=row["field_id"],
        season_id=row["season_id"],
        system_id=row["system_id"],
        recommendation_id=row["recommendation_id"],
        recommendation_digest=row["recommendation_digest"],
        mode=row["execution_mode"],
        target_depth_mm=float(row["target_depth_mm"]),
        target_volume_m3=float(row["target_volume_m3"]),
        nominal_flow_m3_h=float(row["nominal_flow_m3_h"])
        if row["nominal_flow_m3_h"] is not None
        else None,
        valid_from=row["valid_from"],
        valid_until=row["valid_until"],
        created_by=str(row["created_by"]),
    )
    try:
        result = derive_manual_as_applied(rec, req.confirmation)
    except DeviationReasonRequired as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    settlement = await settle_confirmed_manual_execution(  # DECISION-01
        conn, tenant_id=str(user.tenant_id), execution_id=execution_id, as_applied=result
    )
    await conn.execute(
        """UPDATE irrigation_manual_executions SET state='confirmed', confirmed_at=now(),
           started_at=$2, stopped_at=$3, completion_ratio=$4, confirmation=$5::jsonb,
           as_applied=$6::jsonb, as_applied_digest=$7, ledger_eligible=$8, updated_at=now()
           WHERE execution_id=$1::uuid""",
        execution_id,
        req.confirmation.started_at,
        req.confirmation.stopped_at,
        req.confirmation.completion_ratio,
        req.confirmation.model_dump_json(),
        result.model_dump_json(),
        result.as_applied_digest,
        result.ledger_eligible,
    )
    # IRRIGATION-MANUAL-CONFIRM-HAS-NO-ACTOR-01: actor, plan re-check and deviation.
    event_body = {
        "execution_id": execution_id,
        "from": ManualExecutionState.STOPPED.value,
        "to": ManualExecutionState.CONFIRMED.value,
        "actor": str(user.user_id),
        "as_applied_digest": result.as_applied_digest,
        "deviation_pct": result.deviation_pct,
        "deviation_reason": result.deviation_reason,
        "plan_recheck": plan_recheck,
        **({"aquifer_settlement": settlement} if settlement is not None else {}),
    }
    await _append_execution_event(
        conn,
        user,
        execution_id,
        ManualExecutionState.STOPPED.value,
        ManualExecutionState.CONFIRMED.value,
        event_body,
    )
    return ManualConfirmationResult(
        **result.model_dump(),
        aquifer_settlement=settlement,
        plan_violations=plan_recheck["violations"],
    )


# ── IRR-X1.3 Verified As-Applied + Water Ledger Bridge ───────────────────────
@router.post(
    "/manual-executions/{execution_id}/verify",
    response_model=ManualVerificationResult,
)
async def verify_manual_execution(
    execution_id: str,
    req: ManualExecutionVerifyRequest,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
) -> ManualVerificationResult:
    rejected: ManualVerificationResult | None = None
    async with tenant_connection(user) as conn:
        async with conn.transaction():
            row = await locked_manual_execution(conn, user, execution_id)
            if row["state"] != ManualExecutionState.CONFIRMED.value:
                raise HTTPException(
                    status_code=409, detail="EXECUTION_MUST_BE_CONFIRMED_BEFORE_VERIFICATION"
                )
            as_applied = row["as_applied"] or {}
            confirmation = row["confirmation"] or {}
            if isinstance(as_applied, str):
                as_applied = json.loads(as_applied)
            if isinstance(confirmation, str):
                confirmation = json.loads(confirmation)
            # IRRIGATION-MANUAL-VERIFICATION-WITHOUT-SEPARATION-01: «independent» verification could be
            # done by the operator who created or confirmed the execution. The confirmer is read from
            # the append-only event the confirm step now writes; an execution with no recorded
            # confirmer (confirmed before that) cannot be independently verified — fail closed.
            confirmer = await conn.fetchval(
                """SELECT actor_id FROM irrigation_manual_execution_events
                    WHERE execution_id=$1::uuid AND from_state='stopped' AND to_state='confirmed'
                    ORDER BY occurred_at DESC LIMIT 1""",
                execution_id,
            )
            if confirmer is None:
                raise HTTPException(status_code=409, detail="CONFIRMER_NOT_RECORDED")
            if str(user.user_id) in {str(row["created_by"]), str(confirmer)}:
                raise HTTPException(status_code=409, detail="VERIFIER_MUST_BE_INDEPENDENT")
            # Reviewer identity is server-authoritative; never trust a client-supplied actor id.
            verification_request = req.verification.model_copy(
                update={"reviewer_id": str(user.user_id)}
            )
            result = verify_manual_as_applied(
                execution_id=execution_id,
                stored_as_applied=as_applied,
                stored_as_applied_digest=str(row["as_applied_digest"]),
                execution_mode=str(row["execution_mode"]),
                confirmation=confirmation,
                request=verification_request,
            )
            if result.status != "verified":
                # A refused verification is a fact, not an absence: record it (append-only, no state
                # change) and COMMIT it before refusing — raising inside the transaction rolled it
                # back, so a rejection left no trace.
                rejection = {
                    "execution_id": execution_id,
                    "from": "confirmed",
                    "to": "confirmed",
                    "actor": str(user.user_id),
                    "verification_rejected": True,
                    "blocking_reasons": result.blocking_reasons,
                    "at": datetime.now(UTC).isoformat(),
                }
                await _append_execution_event(
                    conn, user, execution_id, "confirmed", "confirmed", rejection
                )
                rejected = result
            else:
                await conn.execute(
                    """UPDATE irrigation_manual_executions
                       SET state='verified', verified_at=$2, verified_by=$3,
                           verification=$4::jsonb, verification_digest=$5, updated_at=now()
                       WHERE execution_id=$1::uuid""",
                    execution_id,
                    result.verified_at,
                    result.reviewer_id,
                    json.dumps(
                        {
                            **verification_request.model_dump(mode="json"),
                            **result.model_dump(mode="json"),
                        }
                    ),
                    result.verification_digest,
                )
                event_body = {
                    "execution_id": execution_id,
                    "from": "confirmed",
                    "to": "verified",
                    "actor": str(user.user_id),
                    "verification_digest": result.verification_digest,
                }
                await _append_execution_event(
                    conn, user, execution_id, "confirmed", "verified", event_body
                )
    if rejected is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "MANUAL_AS_APPLIED_VERIFICATION_FAILED",
                "blocking_reasons": rejected.blocking_reasons,
            },
        )
    return result


@router.post("/manual-executions/{execution_id}/reconcile")
async def reconcile_manual_execution_to_water_ledger(
    execution_id: str,
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
) -> dict:
    async with tenant_connection(user) as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))", f"manual-irrigation:{execution_id}"
            )
            existing = await conn.fetchrow(
                "SELECT payload FROM irrigation_manual_ledger_reconciliations WHERE execution_id=$1::uuid",
                execution_id,
            )
            if existing is not None:
                payload = existing["payload"] or {}
                if isinstance(payload, str):
                    payload = json.loads(payload)
                await refuse_ungranted_field(
                    conn, user, payload.get("field_id"), "MANUAL_EXECUTION_NOT_FOUND"
                )
                return {**payload, "idempotent_replay": True}
            row = await locked_manual_execution(conn, user, execution_id)
            execution = dict(row)
            for key in ("as_applied", "confirmation", "verification"):
                if isinstance(execution.get(key), str):
                    execution[key] = json.loads(execution[key])
            try:
                event = build_manual_water_ledger_event(
                    execution=execution,
                    verification_digest=str(row["verification_digest"] or ""),
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            booking = await book_verified_irrigation(
                conn,
                field_id=event.field_id,
                observed_at=event.observed_at,
                gross_depth_mm=event.applied_depth_mm,
                reporter=f"manual_as_applied:{event.ledger_event_digest}",
            )
            if not booking["ledger_booked"]:
                # Not booked ⇒ nothing written: no reconciliation, still 'verified', retryable.
                raise HTTPException(
                    status_code=409,
                    detail=unbooked_manual_refusal(booking, gross_depth_mm=event.applied_depth_mm),
                )
            ledger_date = booking["ledger_date"]
            before = booking["depletion_before_mm"]
            depletion_after = booking["depletion_after_mm"]
            result = {
                "status": "reconciled",
                "execution_id": execution_id,
                "field_id": event.field_id,
                "season_id": event.season_id,
                "ledger_date": ledger_date.isoformat(),
                "applied_depth_mm": event.applied_depth_mm,
                "applied_volume_m3": event.applied_volume_m3,
                "infiltrated_depth_mm": booking["infiltrated_depth_mm"],
                "ledger_booked": booking["ledger_booked"],
                "ledger_limitations": booking["ledger_limitations"],
                "balance_recomputed_by_worker": booking.get("balance_recomputed_by_worker", False),
                "ledger_recomputed_dates": booking.get("ledger_recomputed_dates", []),
                "ledger_chain_stale_from": booking.get("ledger_chain_stale_from"),
                "depletion_before_mm": before,
                "depletion_after_mm": depletion_after,
                "as_applied_digest": event.as_applied_digest,
                "verification_digest": event.verification_digest,
                "ledger_event_digest": event.ledger_event_digest,
                "idempotent_replay": False,
            }
            await conn.execute(
                """INSERT INTO irrigation_manual_ledger_reconciliations (
                       tenant_id,execution_id,field_id,season_id,ledger_date,
                       applied_depth_mm,applied_volume_m3,depletion_before_mm,depletion_after_mm,
                       as_applied_digest,verification_digest,ledger_event_digest,payload,reconciled_by
                   ) VALUES ($1::uuid,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13::jsonb,$14)""",
                str(user.tenant_id),
                execution_id,
                event.field_id,
                event.season_id,
                ledger_date,
                event.applied_depth_mm,
                event.applied_volume_m3,
                before,
                depletion_after,
                event.as_applied_digest,
                event.verification_digest,
                event.ledger_event_digest,
                json.dumps(result),
                str(user.user_id),
            )
            await conn.execute(
                """UPDATE irrigation_manual_executions
                   SET state='reconciled', reconciled_at=now(), ledger_event_digest=$2, updated_at=now()
                   WHERE execution_id=$1::uuid""",
                execution_id,
                event.ledger_event_digest,
            )
            event_body = {
                "execution_id": execution_id,
                "from": "verified",
                "to": "reconciled",
                "actor": str(user.user_id),
                "ledger_event_digest": event.ledger_event_digest,
            }
            await _append_execution_event(
                conn, user, execution_id, "verified", "reconciled", event_body
            )
            # IRRIGATION-EXECUTION-COMPLETED-HAS-NO-PRODUCER-01: the completion event comes from the
            # documented, verified, reconciled state — in the SAME transaction (outbox), so it exists
            # iff the reconciliation does. Duplicates: this branch runs once per execution (the
            # reconciliation row above short-circuits replays) and the consumer is idempotent by
            # outcome digest; a late or out-of-order delivery is retried, not dropped.
            as_applied = execution.get("as_applied") or {}
            completion = {
                "source": "manual",
                "execution_id": execution_id,
                "execution_plan_id": row["execution_plan_id"],
                "decision_id": row["decision_id"],
                "field_id": event.field_id,
                "season_id": event.season_id,
                "planned_depth_mm": float(row["target_depth_mm"]),
                "applied_depth_mm": event.applied_depth_mm,
                "applied_volume_m3": event.applied_volume_m3,
                "deviation_pct": as_applied.get("deviation_pct"),
                "deviation_reason": as_applied.get("deviation_reason"),
                "observed_at": event.observed_at.isoformat(),
                "ledger_event_digest": event.ledger_event_digest,
                "source_digests": {
                    "plan_digest": row["plan_digest"],
                    "as_applied_digest": event.as_applied_digest,
                    "verification_digest": event.verification_digest,
                    "ledger_event_digest": event.ledger_event_digest,
                },
            }
            await conn.execute(
                """SELECT emit_event($1::text,$2::text,$3::text,$4::uuid,$5::jsonb,$6::text,
                                     $7::text,NULL::uuid,now())""",
                "irrigation.execution.completed",
                "irrigation_manual_execution",
                execution_id,
                str(user.tenant_id),
                json.dumps(completion, sort_keys=True),
                "system",
                str(user.user_id),
            )
            return result
