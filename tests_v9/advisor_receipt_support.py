"""Advisor approvals in the endpoint tests: a receipt on the record and an owner that verifies it.

ADR-0055 refuses to approve or resume an approval without a receipt the platform verifies. The
tests that use this measure roles, identity and store races, not that rule; the rule itself is
measured against the real owner and database in ``test_decision_advice_receipt_live_pg.py``.
"""

from __future__ import annotations

from typing import Any

from services.ai_agronomist import approval_receipts
from shared.ai.advice_audit_receipt import stamp

RECEIPT_ID = "6f1f8f0e-5d0a-4c55-9d55-0000000a0055"


def with_receipt(record: dict[str, Any]) -> dict[str, Any]:
    receipt = {"receipt_id": RECEIPT_ID, "field_id": record["params"]["field_id"]}
    return {**record, "advice_receipt": receipt}


def owner_verifies(monkeypatch) -> None:
    async def read(*, tenant_id, field_id, receipt_id, actor_headers):
        return stamp(
            event_id=receipt_id,
            tenant_id=tenant_id,
            field_id=field_id,
            payload_hash="b" * 64,
            occurred_at="2026-12-23T10:00:00+00:00",
            advisory_validation_status=None,
        )

    monkeypatch.setattr(approval_receipts, "read_owner_receipt", read)
