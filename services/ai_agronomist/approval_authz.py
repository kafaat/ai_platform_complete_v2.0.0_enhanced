"""Who may decide or resume an advisor tool approval.

Before this module the three human-governance endpoints (approve / deny / resume) only
required *some* authenticated user of the tenant, so a viewer or a farmer could approve a
mutating tool call, the person who asked for the action could approve it themselves, and an
approved record could be resumed any number of times (one human approval, many handoffs).

- Role: ``X-User-Role`` is injected by the gateway from the verified JWT ``role`` claim
  (``frontend/nginx.conf`` and ``nginx/nginx.v9.conf`` both set it after ``auth_request``,
  overwriting any client value). The approver roles are the identity-service names that the
  platform maps to a role holding ``Permission.DECISION_APPROVE``
  (``services/sahool-platform/api/main.py`` role map + ``core/authorization.py``).
- Self-approval: the chat request that produced the approval is stamped server-side with the
  gateway user id (``requested_by``); that user cannot approve it. Service-token callers have
  no human requester, so their records carry ``requested_by=None``.
- Single use: ``resume`` moves the record approved -> resumed atomically in the store, so a
  second resume of the same approval loses the transition and gets 409.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import Depends, HTTPException, Request

from shared.security.gateway_deps import (
    AssertionChannel,
    VerifiedIdentity,
    require_internal_tenant,
    verified_approver,
    verified_user_id,
)

from . import approval
from .agent_stores import (
    APPROVAL_RECEIPT_FIELD,
    SCOUTING_DRAFT_FIELDS,
    ApprovalStore,
    is_scoped_draft,
)

if TYPE_CHECKING:
    from shared.contracts.remote_sensing.scouting_draft import DraftApprovalRequest

# Identity-service role names whose platform role holds DECISION_APPROVE:
# admin/owner -> OWNER, manager -> MANAGER, agronomist/expert -> AGRONOMIST.
# farmer/worker/viewer/platform_admin and anything unknown are refused (fail-closed).
APPROVER_ROLES = frozenset({"owner", "admin", "manager", "agronomist", "expert"})

STATUS_RESUMED = "resumed"

# These fields are kept from the stored approval. Legacy callers can still attach comments.
_SERVER_OWNED_APPROVAL_FIELDS = frozenset(
    {
        "id",
        "tool_call_id",
        "tenant_id",
        "tool",
        "params",
        "input_hash",
        "capability",
        "risk",
        "actor",
        "status",
        "approver",
        "decided_at",
        "created_at",
        "user_id",
        "session_id",
        "requested_by",
        "decided_by",
        "resumed_by",
        "resumed_at",
        "deny_reason",
        "requested_at",
        "result_summary",
        APPROVAL_RECEIPT_FIELD,
        "advice_audit_receipt",  # the owner's stamp, read from the platform, never from a body
        *SCOUTING_DRAFT_FIELDS,
    }
)


def is_approver_role(x_user_role: str | None) -> bool:
    return (x_user_role or "").strip().lower() in APPROVER_ROLES


def require_approver_role(role: str | None) -> str:
    """The approver's role, from the signed identity (``gateway_deps.verified_approver``), never
    from an ``X-User-Role`` header the caller can write (F180 B3)."""
    if not is_approver_role(role):
        raise HTTPException(status_code=403, detail="approver_role_required")
    return (role or "").strip().lower()


# F180-N06 (ADR-0053): the advisor and approval routes no longer take the tenant from a bare
# X-Tenant-Id. Users come through the gateway, which forwards their access token (verified
# here); a service must sign the W0-05 tenant assertion with this hop's key. No service caller
# exists today, so the allowlist starts empty.
ADVISOR_TENANT = AssertionChannel(
    name="ai-agronomist",
    key_env="AI_AGRONOMIST_TENANT_ASSERTION_KEY",
    allowed_env="AI_AGRONOMIST_ALLOWED_CALLERS",
    default_allowed=(),
)
require_advisor_tenant = require_internal_tenant(ADVISOR_TENANT)


# F180 B3 (owner decision 2026-12-23): the approver's id and role come from the signed access
# token (gateway_deps.verified_approver), bound to the route's tenant; X-User-Id / X-User-Role
# are ignored when it exists, and production without it is 401.
def require_approver(
    request: Request, tenant: str = Depends(require_advisor_tenant)
) -> VerifiedIdentity:
    return verified_approver(request, tenant=tenant)


def require_approver_user(approver: VerifiedIdentity = Depends(require_approver)) -> str:
    return approver.user_id


def require_signed_approver_role(approver: VerifiedIdentity = Depends(require_approver)) -> str:
    return require_approver_role(approver.role)


def require_requester(request: Request) -> str | None:
    """The requester stamped on approvals this request creates: the signed user, never a
    forgeable header in production (self-approval compares it with the signed approver)."""
    return verified_user_id(request)


def visible_pending(
    records: list[dict[str, Any]], user_id: str, x_user_role: str | None
) -> list[dict[str, Any]]:
    """Owner decision (9 Dec 2026, hybrid): who reads the pending approvals of their tenant.

    An approver role sees every pending record of the tenant: it has to, to decide them. Any
    other authenticated user sees only the records it requested (``requested_by`` equals its
    gateway user id). Service-token records carry ``requested_by=None`` and so reach approvers
    only. The caller filters by tenant first; this narrows within the tenant and never widens.
    """
    if is_approver_role(x_user_role):
        return list(records)
    me = str(user_id or "").strip()
    if not me:
        return []
    return [rec for rec in records if str(rec.get("requested_by") or "") == me]


def refuse_self_approval(record: dict[str, Any], user_id: str) -> None:
    requester = str(record.get("requested_by") or "")
    if requester and requester == str(user_id):
        raise HTTPException(status_code=403, detail="self_approval_forbidden")


def stamp_requester(
    saver: Callable[[dict[str, Any]], None], user_id: str | None
) -> Callable[[dict[str, Any]], None]:
    """Wrap the approval saver so every record created in this request names its requester."""
    requester = (user_id or "").strip() or None

    def _save(request: dict[str, Any]) -> None:
        saver({**request, "requested_by": requester})

    return _save


def read_approval(store: ApprovalStore, approval_id: str) -> dict[str, Any] | None:
    try:
        record = store.get(approval_id)
    except Exception as exc:  # noqa: BLE001 — unconfirmed storage must fail closed
        raise HTTPException(503, "approval_store_unavailable") from exc
    if record is not None and not isinstance(record, dict):
        raise HTTPException(503, "approval_store_unavailable")
    return record


def approval_for_decision(
    store: ApprovalStore, incoming: dict[str, Any], *, tenant: str
) -> dict[str, Any]:
    """Use stored authority and give missing and cross-tenant approvals the same reply."""
    approval_id = str(incoming.get("id") or "")
    if not approval_id:
        raise HTTPException(422, "approval.id مطلوب — لا يُقرَّر في سجلٍّ بلا هويّة")
    saved = read_approval(store, approval_id)
    if not saved or str(saved.get("tenant_id") or "") != str(tenant):
        raise HTTPException(404, "لا سجلَّ موافقةٍ بهذه الهويّة لهذا المستأجِر")
    decided = dict(saved)
    if is_scoped_draft(saved):
        return decided
    decided.update(
        {
            key: value
            for key, value in incoming.items()
            if value is not None and key not in _SERVER_OWNED_APPROVAL_FIELDS
        }
    )
    return decided


def commit_decision(store: ApprovalStore, decided: dict[str, Any], *, tenant: str) -> None:
    """Atomically decide a pending record before writing the success audit."""
    try:
        won = store.transition(
            str(decided.get("id") or ""), tenant, approval.STATUS_PENDING, decided
        )
    except Exception as exc:  # noqa: BLE001 — any store error leaves the decision unconfirmed
        raise HTTPException(503, "approval_store_unavailable") from exc
    if not won:
        raise HTTPException(409, "approval_state_changed")


def approved_resume_envelope(
    decided: dict[str, Any],
    draft: DraftApprovalRequest | None = None,
    receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "status": "approved_ready_for_domain_execution",
        "tool": decided.get("tool"),
        "approval_id": decided.get("id"),
        "tenant_id": decided.get("tenant_id"),
        "field_id": (decided.get("params") or {}).get("field_id")
        if isinstance(decided.get("params"), dict)
        else None,
        "input_hash": decided.get("input_hash"),
        "requires_domain_service": True,
        "executes_in_chat_runtime": False,
    }
    if receipt is not None:
        # The owner's stamp, verified in this request (approval_receipts.py).
        envelope["advice_audit_receipt"] = receipt
    if draft is not None:
        envelope.update(
            status="scouting_draft_pending_resume",
            field_id=draft.scope.field_id,
            scouting_draft=draft.scope.model_dump(mode="json"),
            draft_only=True,
        )
        if decided.get("status") == STATUS_RESUMED:
            envelope["status"] = "scouting_draft_ready_for_owner_persistence"
            envelope["owner_request"] = {
                "method": "POST",
                "path": f"/api/v1/field-tasks/scouting-drafts/{draft.approval_id}/persist",
                "body": {"input_hash": decided["input_hash"]},
            }
    return envelope
