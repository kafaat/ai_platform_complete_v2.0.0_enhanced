"""The audit record of an approval decision, and the rule that no handoff goes out without it.

Owner policy: advice that enters a governed decision needs a persisted audit. Approve, deny and
resume each commit in the approval store first and are audited next, so an audit write can fail
after the decision stands. This module makes that repairable, and refuses the handoff until it is
repaired:

- Every record is built from the **stored** approval alone (who decided, when, on what input), so
  whoever repairs it writes what the first attempt would have written.
- Its ``audit_id`` is the step, the approval id and a digest of who decided, when and on what
  input. The store writes one id once, so a repeated approve, deny or resume adds nothing
  (``AuditStore.append``). The approval id alone is not enough: a scouting draft's comes from its
  Idempotency-Key, so the same id returns for another request once the first approval has expired.
- A failed write answers 503, never success, and the same call may be repeated.
- ``require_approved_audit`` runs before a handoff: ``/v1/approvals/resume`` and the scouting
  draft claim write a missing approve audit, or stop with 503 and change nothing.

An approval decided before these ids existed has its audit, if any, under no id. Its next resume or
claim writes the record again with the original decision time; ``recorded_at`` tells the two apart.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from . import approval
from .agent_stores import ApprovalStore
from .approval_authz import STATUS_RESUMED, approved_resume_envelope, read_approval

if TYPE_CHECKING:
    from shared.contracts.remote_sensing.scouting_draft import DraftApprovalRequest

logger = logging.getLogger("ai_agronomist.approval_audit")

DECIDED_AUDIT_UNAVAILABLE = "approval_decided_audit_unavailable"
RESUMED_AUDIT_UNAVAILABLE = "approval_resumed_audit_unavailable"


def _audit_id(step: str, record: dict[str, Any], by: Any, at: Any) -> str:
    """The same for every retry of one stored decision, and different for any other decision."""
    facts = json.dumps([by, at, record.get("input_hash")], default=str)
    return f"{step}:{record.get('id')}:{hashlib.sha256(facts.encode()).hexdigest()[:16]}"


def _write(
    save: approval.AuditSaver,
    record: dict[str, Any],
    *,
    outcome: str,
    by: Any,
    at: Any,
    summary: Any,
    result: dict[str, Any],
) -> None:
    params = record.get("params") if isinstance(record.get("params"), dict) else {}
    step = "resumed" if outcome.startswith("resumed") else outcome
    audit = {
        "audit_id": _audit_id(step, record, by, at),
        "tool": record.get("tool"),
        "params": params,
        "tenant_id": record.get("tenant_id"),
        "session_id": record.get("session_id"),
        "actor": record.get("actor"),
        "user_id": by,  # T11 — من هويّة البوّابة لا من الجسم
        "outcome": outcome,
        "risk": record.get("risk"),
        "capability": record.get("capability"),
        "timestamp": at,
        "field_id": params.get("field_id"),
        "input_hash": record.get("input_hash"),
        "result_summary": summary,
        "result": result,
    }
    try:
        save(audit)
    except Exception as exc:  # noqa: BLE001 — any store failure leaves the audit unconfirmed
        logger.error(
            "approval %s is %s but its audit record was not written: %s",
            record.get("id"),
            step,
            type(exc).__name__,
        )
        detail = RESUMED_AUDIT_UNAVAILABLE if step == "resumed" else DECIDED_AUDIT_UNAVAILABLE
        raise HTTPException(503, detail) from exc


def audit_approved(
    save: approval.AuditSaver,
    record: dict[str, Any],
    envelope: dict[str, Any],
    draft: DraftApprovalRequest | None = None,
) -> None:
    _write(
        save,
        record,
        outcome="approved",
        by=record.get("decided_by"),
        at=record.get("decided_at"),
        summary="scouting_draft_approved_pending_resume"
        if draft is not None
        else "human_approved_pending_domain_execution",
        result=envelope,
    )


def audit_denied(
    save: approval.AuditSaver,
    record: dict[str, Any],
    draft: DraftApprovalRequest | None = None,
) -> None:
    reason = record.get("deny_reason")  # a retry repeats the recorded reason, not a new one
    _write(
        save,
        record,
        outcome="denied",
        by=record.get("decided_by"),
        at=record.get("decided_at"),
        summary=reason,
        result={"reason": reason}
        if draft is None
        else {"reason": reason, "approval_id": draft.approval_id},
    )


def audit_resumed(
    save: approval.AuditSaver,
    record: dict[str, Any],
    envelope: dict[str, Any],
    draft: DraftApprovalRequest | None = None,
) -> None:
    _write(
        save,
        record,
        outcome="resumed_for_domain_execution" if draft is None else "resumed_for_scouting_draft",
        by=record.get("resumed_by"),
        at=record.get("resumed_at"),
        summary="handoff_to_domain_service"
        if draft is None
        else "scouting_draft_pending_owner_persistence",
        result=envelope,
    )


def require_approved_audit(
    save: approval.AuditSaver,
    record: dict[str, Any],
    draft: DraftApprovalRequest | None = None,
    receipt: dict[str, Any] | None = None,
) -> None:
    """The approve audit of a stored approval is persisted when this returns; 503 otherwise.

    ``receipt`` is the owner's stamp this request verified, as in the audit approve writes.
    """
    approved = {**record, "status": approval.STATUS_APPROVED}
    audit_approved(save, approved, approved_resume_envelope(approved, draft, receipt), draft)


def retried_decision(
    store: ApprovalStore, base: dict[str, Any], status: str, user_id: str
) -> dict[str, Any] | None:
    """The stored decision when its own approver repeats it (its audit write may have failed).

    An approval that was resumed meanwhile is still that approver's approval.
    """
    same = {status, STATUS_RESUMED} if status == approval.STATUS_APPROVED else {status}
    if base.get("status") not in same or str(base.get("decided_by") or "") != user_id:
        return None
    stored = read_approval(store, str(base.get("id") or ""))
    return stored and {**stored, "status": status}
