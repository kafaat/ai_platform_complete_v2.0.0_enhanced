"""Bind human approvals to owner-supplied scouting scope and issue a private draft grant."""

from __future__ import annotations

import hmac
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import ValidationError

from shared.ai.capabilities import CAN_CREATE_TASKS
from shared.ai.tool_registry import RISK_MEDIUM
from shared.contracts.remote_sensing.scouting_draft import (
    DRAFT_APPROVAL_CLAIM_PATH,
    DRAFT_APPROVAL_REQUEST_PATH,
    DRAFT_REVIEWER_CHECK_PATH,
    DraftApprovalClaim,
    DraftApprovalGrant,
    DraftApprovalIntake,
    DraftApprovalRequest,
    DraftReviewerCheck,
    SignedDraftApproval,
    assert_drafts_enabled,
    draft_digest,
    draft_service_headers,
    draft_service_origin,
    drafts_enabled,
    seal_draft_grant,
    seal_draft_request,
    verified_draft_bearer,
    verify_field_owner,
)

from . import approval
from .agent_stores import (
    SCOUTING_DRAFT_FIELD,
    SCOUTING_DRAFT_FIELDS,
    SCOUTING_DRAFT_ISSUER,
    SCOUTING_DRAFT_SEAL_FIELD,
    ApprovalExistsError,
    ApprovalStore,
    ApprovalWriteUnconfirmedError,
    RedisApprovalStore,
    is_scoped_draft,
)
from .approval_audit import audit_resumed, require_approved_audit
from .approval_authz import STATUS_RESUMED, approved_resume_envelope, read_approval

_SCOUTING_TOOL = "create_scouting_task"
router = APIRouter()


@dataclass(frozen=True)
class ScoutingDraftApprovalState:
    get_store: Callable[[], ApprovalStore]
    utc_timestamp: Callable[[], str]
    save_audit: approval.AuditSaver


def public_approval(
    record: dict[str, Any], draft: DraftApprovalRequest | None = None
) -> dict[str, Any]:
    """The reviewer can see the owner scope. The seal stays in the approval store."""
    public = {key: value for key, value in record.items() if key not in SCOUTING_DRAFT_FIELDS}
    if draft is not None:
        public[SCOUTING_DRAFT_FIELD] = draft.model_dump(mode="json")
    return public


def _verified_request(record: dict[str, Any]) -> DraftApprovalRequest:
    try:
        req = DraftApprovalRequest.model_validate(record.get(SCOUTING_DRAFT_FIELD))
    except ValidationError as exc:
        raise HTTPException(409, "scouting_draft_approval_binding_invalid") from exc
    stored_seal = record.get(SCOUTING_DRAFT_SEAL_FIELD)
    if (
        not is_scoped_draft(record)
        or record.get("tool") != _SCOUTING_TOOL
        or record.get("id") != req.approval_id
        or record.get("tenant_id") != str(req.scope.tenant_id)
        or record.get("requested_by") != req.requested_by
        or record.get("input_hash") != draft_digest(req)
        or not isinstance(stored_seal, str)
        or not stored_seal.isascii()
        or not hmac.compare_digest(stored_seal, seal_draft_request(req))
    ):
        raise HTTPException(409, "scouting_draft_approval_binding_invalid")
    return req


def _require_durable_store(store: ApprovalStore) -> None:
    if not isinstance(store, RedisApprovalStore):
        raise HTTPException(503, "scouting_draft_approval_store_unavailable")


async def _verify_field_reviewer(
    tenant_id: str, field_id: str, reviewer_id: str, role: str
) -> None:
    try:
        body = DraftReviewerCheck.model_validate(
            {"tenant_id": tenant_id, "field_id": field_id, "reviewer_id": reviewer_id, "role": role}
        )
    except ValidationError as exc:
        raise HTTPException(403, "scouting_draft_reviewer_ineligible") from exc

    owner = draft_service_origin(os.getenv("SCOUTING_DRAFT_FIELD_OWNER_URL", ""))
    headers = draft_service_headers(DRAFT_REVIEWER_CHECK_PATH, tenant_id, body)
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            response = await client.post(
                f"{owner}{DRAFT_REVIEWER_CHECK_PATH}",
                json=body.model_dump(mode="json"),
                headers=headers,
                follow_redirects=False,
            )
        if response.status_code == 403:
            raise HTTPException(403, "scouting_draft_reviewer_ineligible")
        if response.status_code == 404:
            raise HTTPException(404, "scouting_draft_field_not_found")
        if response.status_code != 200:
            raise HTTPException(503, "scouting_draft_reviewer_check_unavailable")
        checked = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "scouting_draft_reviewer_check_unavailable") from exc
    if (
        not isinstance(checked, dict)
        or checked.get("eligible") is not True
        or checked.get("tenant_id") != tenant_id
        or checked.get("field_id") != field_id
        or checked.get("reviewer_id") != reviewer_id
    ):
        raise HTTPException(503, "scouting_draft_reviewer_check_unavailable")


async def authorize_review(
    store: ApprovalStore,
    record: dict[str, Any],
    request: Request,
    tenant_id: str,
    user_id: str,
    role: str,
) -> DraftApprovalRequest | None:
    """Verify the human's live identity and the field owner's current access decision."""
    if not is_scoped_draft(record):
        return None
    assert_drafts_enabled()
    _require_durable_store(store)
    bound = _verified_request(record)
    await verified_draft_bearer(request, tenant_id, user_id, role)
    await _verify_field_reviewer(tenant_id, bound.scope.field_id, user_id, role.strip().lower())
    return bound


async def public_pending(
    store: ApprovalStore,
    records: list[dict[str, Any]],
    request: Request,
    tenant_id: str,
    user_id: str,
    role: str,
) -> list[dict[str, Any]]:
    if not drafts_enabled():
        return [public_approval(record) for record in records if not is_scoped_draft(record)]
    if any(is_scoped_draft(record) for record in records):
        _require_durable_store(store)
        await verified_draft_bearer(request, tenant_id, user_id, role)

    eligible_fields: dict[str, bool] = {}
    pending = []
    for record in records:
        if not is_scoped_draft(record):
            pending.append(public_approval(record))
            continue
        draft = _verified_request(record)
        if draft.requested_by != user_id:
            field_id = draft.scope.field_id
            if field_id not in eligible_fields:
                try:
                    await _verify_field_reviewer(tenant_id, field_id, user_id, role.strip().lower())
                except HTTPException as exc:
                    if exc.status_code not in {403, 404}:
                        raise
                    eligible_fields[field_id] = False
                else:
                    eligible_fields[field_id] = True
            if not eligible_fields[field_id]:
                continue
        pending.append(public_approval(record, draft))
    return pending


def _replay_request(store: ApprovalStore, req: DraftApprovalRequest) -> dict[str, Any] | None:
    existing = read_approval(store, req.approval_id)
    if existing is None:
        return None
    if existing.get("tenant_id") != str(req.scope.tenant_id) or not is_scoped_draft(existing):
        raise HTTPException(409, "scouting_draft_approval_conflict")
    bound = _verified_request(existing)
    if bound != req:
        # The submitted field, anomaly and anomaly version stay bound to the key.
        # The owner may resolve the same request against a newer context.
        owner_context = {"season_id", "snapshot_digest", "geometry_version"}
        same_request = bound.requested_by == req.requested_by and bound.scope.model_dump(
            exclude=owner_context
        ) == req.scope.model_dump(exclude=owner_context)
        if same_request:
            raise HTTPException(409, "scouting_draft_scope_changed")
        raise HTTPException(409, "scouting_draft_approval_conflict")
    return {"approval_id": req.approval_id, "status": existing["status"], "replayed": True}


def _create_request(
    store: ApprovalStore,
    req: DraftApprovalRequest,
    requested_at: str,
    audit_saver: approval.AuditSaver,
) -> dict[str, Any]:
    _require_durable_store(store)
    tenant_id = str(req.scope.tenant_id)
    record = approval.build_approval_request(
        tool_call_id=req.approval_id,
        tool_name=_SCOUTING_TOOL,
        params={"field_id": req.scope.field_id},
        tenant_id=tenant_id,
        actor=SCOUTING_DRAFT_ISSUER,
        risk=RISK_MEDIUM,
        capability=CAN_CREATE_TASKS,
        requested_at=requested_at,
        approval_id=req.approval_id,
    )
    record.update(
        {
            "requested_by": req.requested_by,
            "input_hash": draft_digest(req),
            SCOUTING_DRAFT_FIELD: req.model_dump(mode="json"),
            SCOUTING_DRAFT_SEAL_FIELD: seal_draft_request(req),
        }
    )
    try:
        store.create(record)
    except (ApprovalExistsError, ApprovalWriteUnconfirmedError) as exc:
        replayed = _replay_request(store, req)
        if replayed is None:
            raise HTTPException(503, "approval_store_unavailable") from exc
        return replayed
    except Exception as exc:  # noqa: BLE001 — do not advertise a missing approval
        raise HTTPException(503, "approval_store_unavailable") from exc

    approval.emit_audit(
        {
            "tool": _SCOUTING_TOOL,
            "tenant_id": tenant_id,
            "user_id": req.requested_by,
            "actor": SCOUTING_DRAFT_ISSUER,
            "outcome": "pending_approval",
            "risk": RISK_MEDIUM,
            "capability": CAN_CREATE_TASKS,
            "field_id": req.scope.field_id,
            "input_hash": record["input_hash"],
            "timestamp": requested_at,
            "result_summary": "scouting_draft_pending_approval",
            "result": {"approval_id": req.approval_id},
        },
        audit_saver,
    )
    return {"approval_id": req.approval_id, "status": approval.STATUS_PENDING, "replayed": False}


def _claim_approval(
    store: ApprovalStore, req: DraftApprovalClaim, save_audit: approval.AuditSaver
) -> SignedDraftApproval:
    _require_durable_store(store)
    record = read_approval(store, req.approval_id)
    if (
        record is None
        or record.get("tenant_id") != str(req.tenant_id)
        or not is_scoped_draft(record)
    ):
        raise HTTPException(404, "scouting_draft_approval_not_found")
    bound = _verified_request(record)
    if record.get("status") != STATUS_RESUMED:
        raise HTTPException(409, "scouting_draft_approval_not_resumed")
    if record.get("decided_by") != req.reviewer_id or record.get("resumed_by") != req.reviewer_id:
        raise HTTPException(403, "scouting_draft_reviewer_mismatch")
    try:
        grant = DraftApprovalGrant.model_validate(
            {
                "request": bound,
                "input_hash": record["input_hash"],
                "reviewed_by": req.reviewer_id,
                "decided_at": record.get("decided_at"),
                "resumed_at": record.get("resumed_at"),
            }
        )
    except ValidationError as exc:
        raise HTTPException(409, "scouting_draft_approval_binding_invalid") from exc
    # The grant is the handoff: both audits are persisted (or repaired here) before it is signed.
    require_approved_audit(save_audit, record, bound)
    audit_resumed(save_audit, record, approved_resume_envelope(record, bound), bound)
    return SignedDraftApproval(grant=grant, signature=seal_draft_grant(grant))


@router.post("/internal/scouting-drafts/approval-requests", include_in_schema=False)
def request_scouting_draft_approval(
    req: DraftApprovalRequest | DraftApprovalIntake,
    request: Request,
    assertion: str | None = Header(default=None, alias="X-Scouting-Draft-Assertion"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> dict[str, Any]:
    assert_drafts_enabled()
    bound = req.request if isinstance(req, DraftApprovalIntake) else req
    verify_field_owner(
        DRAFT_APPROVAL_REQUEST_PATH, str(bound.scope.tenant_id), req, assertion, request_id
    )
    state: ScoutingDraftApprovalState = request.app.state.scouting_draft_approvals
    store = state.get_store()
    if isinstance(req, DraftApprovalIntake):
        _require_durable_store(store)
        existing = _replay_request(store, bound)
        if existing is not None:
            return existing
        # Only the field owner supplies this exact-scope id. The original signed request
        # remains the binding checked and returned for any surviving legacy approval.
        legacy = bound.model_copy(update={"approval_id": req.legacy_approval_id})
        existing = _replay_request(store, legacy)
        if existing is not None:
            return existing
    return _create_request(store, bound, state.utc_timestamp(), state.save_audit)


@router.post("/internal/scouting-drafts/approval-claims", include_in_schema=False)
def claim_scouting_draft_approval(
    req: DraftApprovalClaim,
    request: Request,
    assertion: str | None = Header(default=None, alias="X-Scouting-Draft-Assertion"),
    request_id: str | None = Header(default=None, alias="X-Request-Id"),
) -> SignedDraftApproval:
    assert_drafts_enabled()
    verify_field_owner(DRAFT_APPROVAL_CLAIM_PATH, str(req.tenant_id), req, assertion, request_id)
    state: ScoutingDraftApprovalState = request.app.state.scouting_draft_approvals
    return _claim_approval(state.get_store(), req, state.save_audit)
