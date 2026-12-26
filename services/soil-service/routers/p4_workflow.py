"""P4 soil governance and closed-loop endpoints."""

from __future__ import annotations

import json

import main
import p4_store
import soil_store
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from p4_governance import POLICIES, build_learning, evaluate_action
from pydantic import ValidationError

from shared.ai.advice_audit_receipt import AdviceReceiptRefused, refuse_unbound_advice
from shared.contracts.soil import SoilProfileSnapshot
from shared.contracts.soil.p4 import SoilExecutionRecord, SoilOutcomeRecord, SoilVerificationRecord

router = APIRouter()


def _tenant():
    t = main._REQ_TENANT.get()
    if not t:
        raise HTTPException(400, "X-Tenant-Id required")
    return t


async def _ctx(field_id, token):
    main._require_service_token(token)
    t = _tenant()
    if not main._pool:
        raise HTTPException(503, "database unavailable")
    if await main._require_field_tenant(field_id) != t:
        raise HTTPException(403, "field ownership unverified")
    return t


@router.get("/v1/soil/action-policies")
async def policies(x_agent_token: str = Header(None)):
    main._require_service_token(x_agent_token)
    return {"policies": [p.model_dump(mode="json") for p in POLICIES.values()]}


@router.post("/v1/fields/{field_id}/soil/actions/{action_type}/evaluate")
async def evaluate(
    field_id: str, action_type: str, payload: dict, x_agent_token: str = Header(None)
):
    t = await _ctx(field_id, x_agent_token)
    if action_type not in POLICIES:
        raise HTTPException(422, "unknown soil action")
    stored = await soil_store.get_current_snapshot(main._pool, tenant_id=t, field_id=field_id)
    if stored is None:
        raise HTTPException(404, "current soil profile not found")
    try:
        profile = SoilProfileSnapshot.model_validate(stored)
    except ValidationError as exc:
        raise HTTPException(503, "stored soil profile invalid") from exc
    if profile.tenant_id != t or profile.field_id != field_id:
        raise HTTPException(503, "stored soil profile scope invalid")
    profile_data = profile.model_dump(mode="json")
    if "soil_profile" in payload and payload["soil_profile"] != profile_data:
        raise HTTPException(409, "soil profile differs from current owner snapshot")
    # Water and drainage authority belongs to the respective owner. Caller booleans
    # cannot prove either; until those readbacks are wired these policies stay blocked.
    return evaluate_action(profile_data, action_type).model_dump(mode="json")


async def _save_evidence(**kwargs):
    try:
        return await p4_store.insert_p4_evidence(main._pool, **kwargs)
    except p4_store.P4EvidenceWriteConflict as exc:
        raise HTTPException(409, "P4 evidence identity unavailable") from exc


async def _refuse_unbound_advice(body: dict) -> None:
    """422 for a body that cites advice: an execution row keeps no verified receipt (ADR-0055)."""
    try:
        await refuse_unbound_advice(body)
    except AdviceReceiptRefused as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc


@router.post("/v1/fields/{field_id}/soil/executions", status_code=201)
async def create_execution(
    field_id: str,
    payload: SoilExecutionRecord,
    x_agent_token: str = Header(None),
    request: Request = None,
):
    t = await _ctx(field_id, x_agent_token)
    if payload.tenant_id != t or payload.field_id != field_id:
        raise HTTPException(403, "scope mismatch")
    # FastAPI caches the parsed model's JSON body; use it to inspect undeclared keys
    # without changing the existing request schema. Direct internal calls use the model.
    body = await request.json() if request is not None else payload.model_dump(mode="json")
    await _refuse_unbound_advice(body)
    from execution_authority import require_approval

    approval = await require_approval(payload)
    return await _save_evidence(
        table="soil_execution_records",
        approval=approval,
        id_column="execution_id",
        record_id=payload.execution_id,
        tenant_id=t,
        field_id=field_id,
        extra={
            "decision_id": payload.decision_id,
            "action_type": payload.action_type,
            "profile_hash": payload.profile_hash,
        },
        payload=payload.model_dump(mode="json"),
    )


async def _require_finite_json(request: Request) -> None:
    # Non-finite inputs cannot be echoed in FastAPI's JSON validation response.
    try:
        json.dumps(await request.json(), allow_nan=False)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "verification requires finite JSON values") from exc


@router.post(
    "/v1/fields/{field_id}/soil/verifications",
    status_code=201,
    dependencies=[Depends(_require_finite_json)],
)
async def create_verification(
    field_id: str, payload: SoilVerificationRecord, x_agent_token: str = Header(None)
):
    t = await _ctx(field_id, x_agent_token)
    if payload.tenant_id != t or payload.field_id != field_id:
        raise HTTPException(403, "scope mismatch")
    return await _save_evidence(
        table="soil_verification_records",
        id_column="verification_id",
        record_id=payload.verification_id,
        tenant_id=t,
        field_id=field_id,
        extra={"execution_id": payload.execution_id},
        payload=payload.model_dump(mode="json"),
    )


@router.post("/v1/fields/{field_id}/soil/outcomes", status_code=201)
async def create_outcome(
    field_id: str, payload: SoilOutcomeRecord, x_agent_token: str = Header(None)
):
    t = await _ctx(field_id, x_agent_token)
    if payload.tenant_id != t or payload.field_id != field_id:
        raise HTTPException(403, "scope mismatch")
    return await _save_evidence(
        table="soil_outcome_records",
        id_column="outcome_id",
        record_id=payload.outcome_id,
        tenant_id=t,
        field_id=field_id,
        extra={"execution_id": payload.execution_id, "verification_id": payload.verification_id},
        payload=payload.model_dump(mode="json"),
    )


@router.post("/v1/fields/{field_id}/soil/learning-attributions", status_code=201)
async def create_learning(field_id: str, payload: dict, x_agent_token: str = Header(None)):
    t = await _ctx(field_id, x_agent_token)
    try:
        execution_ref = SoilExecutionRecord.model_validate(payload["execution"])
        outcome_ref = SoilOutcomeRecord.model_validate(payload["outcome"])
    except (KeyError, ValidationError) as exc:
        raise HTTPException(422, "invalid learning references") from exc
    if any(r.tenant_id != t or r.field_id != field_id for r in (execution_ref, outcome_ref)):
        raise HTTPException(403, "scope mismatch")
    if outcome_ref.execution_id != execution_ref.execution_id:
        raise HTTPException(409, "execution and outcome do not match")
    try:
        records = await p4_store.get_p4_learning_inputs(
            main._pool,
            tenant_id=t,
            field_id=field_id,
            execution_id=execution_ref.execution_id,
            outcome_id=outcome_ref.outcome_id,
        )
        if records is None:
            raise HTTPException(404, "learning source not found")
        execution = SoilExecutionRecord.model_validate(records["execution"])
        outcome = SoilOutcomeRecord.model_validate(records["outcome"])
        profile = SoilProfileSnapshot.model_validate(records["profile"])
        verification = (
            SoilVerificationRecord.model_validate(records["verification"])
            if "verification" in records
            else None
        )
    except (p4_store.LearningSourceMismatch, ValidationError) as exc:
        raise HTTPException(503, "stored learning source invalid") from exc
    if execution != execution_ref or outcome != outcome_ref:
        raise HTTPException(409, "learning source changed; read owner records again")
    profile_data = profile.model_dump(mode="json")
    if payload.get("soil_profile") and payload["soil_profile"] != profile_data:
        raise HTTPException(409, "soil profile differs from owner snapshot")
    item = build_learning(
        outcome,
        execution,
        profile_data,
        verification=verification,
        observations=records.get("observations"),
    )
    try:
        return await p4_store.save_learning_attribution(
            main._pool, payload=item.model_dump(mode="json"), outcome_snapshot=records["outcome"]
        )
    except p4_store.P4EvidenceWriteConflict as exc:
        raise HTTPException(
            409, "learning attribution conflicts; review historical evidence"
        ) from exc
    except p4_store.LearningSourceMismatch as exc:
        raise HTTPException(503, "stored learning source changed") from exc


@router.get("/v1/fields/{field_id}/soil/closed-loop")
async def closed_loop(field_id: str, x_agent_token: str = Header(None)):
    t = await _ctx(field_id, x_agent_token)
    return {
        k: await p4_store.list_field(main._pool, table=v, tenant_id=t, field_id=field_id)
        for k, v in {
            "executions": "soil_execution_records",
            "verifications": "soil_verification_records",
            "outcomes": "soil_outcome_records",
            "learning": "soil_learning_attributions",
        }.items()
    }
