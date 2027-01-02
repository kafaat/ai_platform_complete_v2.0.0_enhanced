"""An advisor approval exists only with the persisted receipt of the advice it came from.

Owner policy (ADR-0055): approval is part of the governed path. The tool loop runs before the
advice event is recorded, so this request keeps the approvals it produced until the owner
(``sahool-platform``) answers with a persisted receipt. Then they are stored carrying it;
otherwise none is stored, the tool call says why, and the chat answer still goes out.

Approving and resuming ask the owner again. A record stored before this rule has no receipt and
is refused; denying one is always possible, since a denial lets nothing through.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import quote
from uuid import UUID

import httpx
from fastapi import HTTPException, Request

from shared.ai import advice_audit_receipt as contract

from . import tool_governance
from .agent_stores import APPROVAL_RECEIPT_FIELD, ApprovalWriteUnconfirmedError, is_scoped_draft
from .tool_executor import OUTCOME_FAILED, OUTCOME_PENDING_APPROVAL
from .tool_loop import (
    APPROVAL_NOT_PERSISTED,
    APPROVAL_WRITE_UNCONFIRMED,
    TOOL_AUDIT_UNCONFIRMED,
)

logger = logging.getLogger("ai_agronomist.approval_receipts")

RECEIPT_NOT_PERSISTED = "advice_receipt_not_persisted"
RECEIPT_UNCONFIRMED = "advice_receipt_unconfirmed"
RECEIPT_FIELD_MISMATCH = "advice_receipt_field_mismatch"
RECEIPT_FIELD_REQUIRED = "advice_receipt_field_required"
ADVICE_NOT_VERIFIED = "advice_not_verified"
STORED_WITHOUT_RECEIPT = "approval_stored_without_receipt"

# The owner's own record was at fault, not the request: asking again can succeed.
_RETRYABLE = frozenset(
    {
        RECEIPT_NOT_PERSISTED,
        RECEIPT_UNCONFIRMED,
        APPROVAL_NOT_PERSISTED,
        APPROVAL_WRITE_UNCONFIRMED,
    }
)

Saver = Callable[[dict[str, Any]], None]


def owner_receipt_id(event: dict[str, Any]) -> UUID | None:
    """Only nonzero UUIDs supplied as text can identify a stored owner event."""
    raw = event.get("receipt_id")
    if not isinstance(raw, str) or len(raw) not in (32, 36, 38, 45):
        return None
    try:
        receipt = UUID(raw)
    except ValueError:
        return None
    # UUID() alone also accepts signs, separators and non-ASCII digits.
    if raw.lower() not in (receipt.hex, str(receipt), "{" + str(receipt) + "}", receipt.urn):
        return None
    return receipt if receipt.int else None


def _receipt_refusal(event: dict[str, Any], field_id: str | None) -> str | None:
    """Why this advice event cannot carry an approval, or None when it can."""
    if event.get("status") == "unconfirmed":
        return RECEIPT_UNCONFIRMED
    if event.get("status") != "recorded":
        return RECEIPT_NOT_PERSISTED
    if owner_receipt_id(event) is None:
        return RECEIPT_NOT_PERSISTED  # an owner that returns no receipt id cannot verify one
    if not field_id:
        return RECEIPT_FIELD_REQUIRED
    validation = event.get("advisory_validation")
    if isinstance(validation, dict) and validation.get("status") != contract.VALIDATED:
        return ADVICE_NOT_VERIFIED
    return None


class HeldApprovals:
    """The savers the tool loop uses, holding every approval until its advice has a receipt."""

    def __init__(self, *, save_audit: Saver, save_approval: Saver) -> None:
        self._save_audit = save_audit
        self._save_approval = save_approval
        self._requests: dict[str, dict[str, Any]] = {}
        self._audits: dict[str, dict[str, Any]] = {}

    def approval(self, request: dict[str, Any]) -> None:
        self._requests[str(request["id"])] = request

    def audit(self, record: dict[str, Any]) -> None:
        """A "pending approval" record waits too: it is true only once the approval is stored."""
        if record.get("outcome") == OUTCOME_PENDING_APPROVAL:
            result = record.get("result")
            approval_id = result.get("approval_id") if isinstance(result, dict) else None
            if str(approval_id) in self._requests:
                self._audits[str(approval_id)] = record
                return
        self._save_audit(record)

    def settle(
        self,
        tool_calls: list[dict[str, Any]],
        pending: list[dict[str, Any]],
        event: dict[str, Any],
        *,
        field_id: str | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        """Store the held approvals with the receipt, or report each as failed with its reason.

        Returns the tool calls and pending approvals as they now stand, and the notice for the
        response (empty when nothing was withheld). Synchronous: the stores are, so the caller
        runs it in a worker thread.
        """
        by_id = {str(req.get("id")): req for req in pending}
        refused = _receipt_refusal(event, field_id)
        calls: list[dict[str, Any]] = []
        stored: list[dict[str, Any]] = []
        reasons: list[str] = []
        for call in tool_calls:
            approval_id = str(call.get("approval_id"))
            request = by_id.get(approval_id)
            if call.get("outcome") != OUTCOME_PENDING_APPROVAL or request is None:
                calls.append(call)
                continue
            del by_id[approval_id]
            reason = refused
            if reason is None and call.get("field_id") not in (None, "", field_id):
                reason = RECEIPT_FIELD_MISMATCH
            if reason is None:
                receipt = {"receipt_id": str(UUID(str(event["receipt_id"]))), "field_id": field_id}
                request = {**request, APPROVAL_RECEIPT_FIELD: receipt}
                reason = self._store(request)
            audit_confirmed = self._write_audit(self._audits.pop(approval_id, None), reason)
            if reason is None:
                calls.append(call if audit_confirmed else {**call, TOOL_AUDIT_UNCONFIRMED: True})
                stored.append(request)
                continue
            reasons.append(reason)
            failed = {k: v for k, v in call.items() if k != "approval_id"}
            failed.update(outcome=OUTCOME_FAILED, reason=reason, result_summary=reason)
            failed = tool_governance.sanitize_tool_result(failed)
            if not audit_confirmed:
                failed[TOOL_AUDIT_UNCONFIRMED] = True
            calls.append(failed)
        # A pending approval no tool call names was never offered for storage: not a real one.
        reasons += [refused or APPROVAL_NOT_PERSISTED for _ in by_id]
        if not reasons:
            return calls, stored, {}
        notice: dict[str, Any] = {
            "count": len(reasons),
            "reason": reasons[0],  # every call names its own
            "retryable": all(reason in _RETRYABLE for reason in reasons),
        }
        if notice["retryable"]:
            # The answer is kept under its key and replayed, so the same key cannot retry.
            notice["retry_with"] = "new_idempotency_key"
        return calls, stored, {"approvals_withheld": notice}

    def _store(self, request: dict[str, Any]) -> str | None:
        try:
            self._save_approval(request)
        except ApprovalWriteUnconfirmedError:
            logger.warning("approval write unconfirmed %s", request["id"])
            return APPROVAL_WRITE_UNCONFIRMED
        except Exception as exc:  # noqa: BLE001 — any store failure is an explicit failed result
            logger.warning("approval not stored %s: %s", request["id"], type(exc).__name__)
            return APPROVAL_NOT_PERSISTED
        return None

    def _write_audit(self, record: dict[str, Any] | None, reason: str | None) -> bool:
        if record is None:
            return False
        if reason is not None:
            record = {
                **record,
                "outcome": OUTCOME_FAILED,
                "result_summary": reason,
                "result": {"reason": reason, "approval_id": None},
            }
        try:
            self._save_audit(record)
        except Exception as exc:  # noqa: BLE001 — as emit_audit: the audit never breaks the call
            logger.warning("tool audit not stored %s: %s", record.get("tool"), type(exc).__name__)
            return False
        return True


def _unavailable() -> HTTPException:
    detail = {
        "code": contract.UNAVAILABLE,
        "reason": "owner_lookup_unavailable",
        "retryable": True,
    }
    return HTTPException(503, detail)


async def read_owner_receipt(
    *, tenant_id: str, field_id: str, receipt_id: str, actor_headers: dict[str, str]
) -> dict[str, Any]:
    """The platform's stamp for this receipt, tenant and field, read for this approver."""
    from . import ai_evidence_runtime as runtime

    path = runtime._FIELD_STATE_PATH.format(field_id=quote(field_id, safe=""))
    signed = runtime._platform_tenant_headers(tenant_id, "GET", path)
    if not runtime.AGENT_TOKEN or signed is None:
        raise _unavailable()
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                runtime.PLATFORM_URL.rstrip("/") + path,
                params={
                    "tenant_id": tenant_id,
                    "advice_receipt_id": receipt_id,
                    # An owner that predates the lookup answers this read-only branch instead of
                    # recomputing the projection; it returns no stamp, which is not a "yes".
                    "engine_proposals": True,
                },
                headers={"X-Agent-Token": runtime.AGENT_TOKEN, **signed, **actor_headers},
                timeout=5.0,
            )
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise _unavailable() from exc
    detail = body.get("detail") if isinstance(body, dict) else None
    if response.status_code == 422 and isinstance(detail, dict) and detail.get("reason"):
        raise contract.AdviceReceiptRefused(
            str(detail.get("code") or contract.UNVERIFIED), str(detail["reason"])
        )
    if response.status_code in (401, 403, 404):
        raise HTTPException(response.status_code, "approval_field_access_not_authorized")
    stamp = body.get(contract.RECEIPT_KEY) if isinstance(body, dict) else None
    if response.status_code != 200 or not isinstance(stamp, dict):
        raise _unavailable()
    return stamp


async def verify_approval_receipt(
    record: dict[str, Any], request: Request, *, tenant: str, user_id: str
) -> dict[str, Any] | None:
    """The owner's stamp for a stored approval, or the refusal that stops approve and resume.

    409: the record cannot be approved as it stands. 503: the owner did not answer; retry.
    A scouting draft is a person's request, not advice, and has its own seal (None here).
    """
    if is_scoped_draft(record):
        return None
    receipt = record.get(APPROVAL_RECEIPT_FIELD)
    try:
        if not isinstance(receipt, dict) or not receipt.get("field_id"):
            raise contract.AdviceReceiptRefused(contract.REQUIRED, STORED_WITHOUT_RECEIPT)
        citation = contract.AdviceCitation(True, str(receipt.get("receipt_id") or ""))
        receipt_id = contract.require_receipt_id(citation)
        field_id = str(receipt["field_id"])
        authorization = request.headers.get("authorization")
        stamp = await read_owner_receipt(
            tenant_id=tenant,
            field_id=field_id,
            receipt_id=receipt_id,
            actor_headers={"Authorization": authorization, "X-User-Id": user_id}
            if authorization
            else {},
        )
        # Never the owner's word alone: the stamp must name this receipt, tenant and field.
        contract.check_stamped_receipt(
            {contract.RECEIPT_ID_KEY: receipt_id, contract.RECEIPT_KEY: stamp},
            tenant_id=tenant,
            field_id=field_id,
        )
    except contract.AdviceReceiptRefused as exc:
        raise HTTPException(503 if exc.status_code == 503 else 409, exc.detail()) from exc
    return stamp
