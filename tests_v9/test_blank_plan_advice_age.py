"""D06: an existing but unnamed plan is distinct from a review without a plan."""

from datetime import UTC, datetime, timedelta
from importlib import import_module

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("blank", ["", "  ", "\t"])
def test_blank_operation_uses_shortest_age_on_signed_decision(monkeypatch, blank):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from shared.ai.advice_audit_receipt import seal_body, sign_configured_stamp, stamp

    _stored_advice_refusal = import_module(
        "services.decision-service.persistence"
    )._stored_advice_refusal
    owner = Ed25519PrivateKey.generate()
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "1")
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", owner.private_bytes_raw().hex())
    monkeypatch.setenv(
        "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", owner.public_key().public_bytes_raw().hex()
    )
    monkeypatch.setenv(
        "ADVICE_RECEIPT_MAX_AGE_SECONDS",
        "irrigation=86400,soil=172800,pesticides=172800,other=604800",
    )
    tenant = "00000000-0000-0000-0000-00000000a055"
    event = "6f1f8f0e-5d0a-4c55-9d55-0000000a0055"

    def record(hours):
        receipt = stamp(
            event_id=event,
            tenant_id=tenant,
            field_id="field-a055",
            payload_hash="a" * 64,
            occurred_at=(datetime.now(UTC) - timedelta(hours=hours)).isoformat(),
            advisory_validation_status="verified",
        )
        return seal_body(
            {
                "field_id": "field-a055",
                "decision_type": "recommendation",
                "decision_value": {
                    "advice_receipt_id": event,
                    "advice_audit_receipt": sign_configured_stamp(receipt),
                },
            },
            "decision_value",
        )

    older = record(30)
    assert _stored_advice_refusal(older, tenant_id=tenant) is None
    assert _stored_advice_refusal(older, tenant_id=tenant, plan_operation="recommendation") is None
    assert _stored_advice_refusal(record(12), tenant_id=tenant, plan_operation=blank) is None
    assert _stored_advice_refusal(older, tenant_id=tenant, plan_operation=blank) == {
        "status": "conflict",
        "reason": "receipt_expired",
    }
