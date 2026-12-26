"""ADR-0055: an authenticated retry cannot mint identities outside the signed body.

What the database keeps of a replay is tested in test_advice_receipt_lifecycle_pg16.py.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import main
import persistence
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from shared.ai import advice_audit_receipt as receipts

TENANT = "00000000-0000-0000-0000-00000000a055"
TOKEN = "isolated-test-token"
SIGN = "ADVICE_RECEIPT_SIGNING_PRIVATE_KEY"
VERIFY = "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY"


@pytest.fixture
def signed_body(monkeypatch):
    owner = Ed25519PrivateKey.generate()
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "1")
    monkeypatch.setenv(VERIFY, owner.public_key().public_bytes_raw().hex())
    monkeypatch.delenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", raising=False)
    monkeypatch.delenv("ADVICE_RECEIPT_VERIFY_PREVIOUS_PUBLIC_KEY", raising=False)

    def build(kind, **kwargs):
        field = f"field-{uuid4().hex}"
        body = {"field_id": field, "created_by": "manual"}
        if kind == "record":
            key = "decision_value"
            body["decision_type"] = "irrigation"
        else:
            key = "command"
            body.update(recommendation_id=f"rec-{uuid4().hex}", action_type="irrigation")
        body.update(kwargs)
        event_id = str(uuid4())
        with monkeypatch.context() as platform:
            platform.setenv(SIGN, owner.private_bytes_raw().hex())
            body[key] = {
                "mm": 12,
                receipts.RECEIPT_ID_KEY: event_id,
                receipts.RECEIPT_KEY: receipts.signed_stamp(
                    event_id=event_id,
                    tenant_id=TENANT,
                    field_id=body["field_id"],
                    payload_hash="a" * 64,
                    occurred_at=datetime.now(UTC).isoformat(),
                    advisory_validation_status="verified",
                ),
            }
            return receipts.seal_body(body, key)

    return build


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["record", "dispatch"])
def test_signed_exact_body_replays_same_identity_despite_header(signed_body, monkeypatch, kind):
    body = signed_body(kind)
    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    monkeypatch.setattr(main, "agronomic_context_required", lambda: False)
    writer = AsyncMock(return_value={})
    path = "/v1/decisions/record" if kind == "record" else "/v1/dispatch/decisions"
    monkeypatch.setattr(
        main, f"persist_{'decision_record' if kind == 'record' else 'dispatch_decision'}", writer
    )
    http = TestClient(main.app)
    headers = {"Authorization": f"Bearer {TOKEN}", "X-Tenant-Id": TENANT}
    results = [
        http.post(path, headers={**headers, **extra}, json=body)
        for extra in ({}, {"Idempotency-Key": "first"}, {"Idempotency-Key": "changed"}, {})
    ]
    assert all(result.status_code == 200 for result in results)
    ids = {result.json()["decision_id"] for result in results}
    assert len(ids) == 1
    assert {call.kwargs["decision_id"] for call in writer.await_args_list} == ids


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["record", "dispatch"])
def test_signed_direct_writer_cannot_choose_another_identity(signed_body, monkeypatch, kind):
    body = signed_body(kind, **({"decision_id": "dec_signed"} if kind == "record" else {}))
    if kind == "record":
        writer, payload = persistence.persist_decision_record, main.DecisionRecordIn(**body)
    else:
        writer, payload = persistence.persist_dispatch_decision, main.DispatchDecisionIn(**body)
    # Nothing listens there: asking the database first would end in another error.
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    with pytest.raises(receipts.AdviceReceiptRefused, match="receipt_decision_id_mismatch"):
        asyncio.run(writer(tenant_id=TENANT, payload=payload, decision_id="foreign-id"))


@pytest.mark.unit
@pytest.mark.parametrize("seal", ["none", "malformed", "valid", "unsigned"])
def test_stored_seal_required_only_for_configured_verifier(monkeypatch, seal):
    owner = Ed25519PrivateKey.generate()
    monkeypatch.delenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", raising=False)
    monkeypatch.delenv("ADVICE_RECEIPT_VERIFY_PREVIOUS_PUBLIC_KEY", raising=False)
    event = str(uuid4())
    stamp = receipts.stamp(
        event_id=event,
        tenant_id=TENANT,
        field_id="f1",
        payload_hash="a" * 64,
        occurred_at=datetime.now(UTC).isoformat(),
        advisory_validation_status="verified",
    )
    if seal != "unsigned":
        monkeypatch.setenv(VERIFY, owner.public_key().public_bytes_raw().hex())
        monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "1")
        with monkeypatch.context() as platform:
            platform.setenv(SIGN, owner.private_bytes_raw().hex())
            if seal == "malformed":
                stamp[receipts.BODY_DIGEST] = "a" * 63
            stamp = receipts.sign_configured_stamp(stamp)
            body = {
                "field_id": "f1",
                "decision_value": {receipts.RECEIPT_ID_KEY: event, receipts.RECEIPT_KEY: stamp},
            }
            if seal == "valid":
                body = receipts.seal_body(body, "decision_value")
    else:
        monkeypatch.delenv(VERIFY, raising=False)
        monkeypatch.delenv(SIGN, raising=False)
        monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "0")
        body = {
            "field_id": "f1",
            "decision_value": {receipts.RECEIPT_ID_KEY: event, receipts.RECEIPT_KEY: stamp},
        }
    assert persistence._stored_advice_refusal(body, tenant_id=TENANT) == (
        {"status": "conflict", "reason": "receipt_body_seal_missing_or_invalid"}
        if seal in {"none", "malformed"}
        else None
    )
