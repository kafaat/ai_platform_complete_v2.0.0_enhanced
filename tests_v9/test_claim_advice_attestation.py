"""C05 platform to decision owner signed handoff, with a synthetic farm clock."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit


def _receipt(tenant, when):
    from shared.ai import advice_audit_receipt as advice

    return {
        "event_id": str(uuid4()),
        "tenant_id": tenant,
        "entity_type": "field",
        "entity_id": "f",
        "field_id": "f",
        "field_digest": "value",
        "runtime": advice.ADVICE_RUNTIME,
        "actor_id": advice.ADVICE_EVENT_ACTOR,
        "payload_hash": "e" * 64,
        "validation_status": advice.VALIDATED,
        "occurred_at": when,
    }


def test_c05_signed_age_and_command_are_bound_to_the_question(monkeypatch):
    from api import decision_service_client as client

    from shared import water_ledger_version as versions
    from shared.agronomy import agronomic_settings
    from shared.ai import advice_audit_receipt as advice
    from shared.ai.advice_farm_age import FARM_DEADLINE_KEY, request_binding
    from shared.security.service_tenant_assertion import verify_tenant_assertion

    tenant, token = str(uuid4()), uuid4().hex
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", token)
    when = datetime.now(UTC) - timedelta(minutes=59)
    db = AsyncMock()
    db.fetchrow.return_value = _receipt(tenant, when)
    monkeypatch.setattr(client, "advice_field_refusal", AsyncMock(return_value=None))
    key = agronomic_settings.advice_age_keys()["irrigation"]
    monkeypatch.setattr(agronomic_settings, "read_settings", AsyncMock(return_value={key: 1}))

    async def answer(question, tenant_id):
        signed = {}
        assert not await client.asked_advice_refusal(db, question, tenant_id, attestation=signed)
        return signed

    monkeypatch.setattr(client, "_require_unchanged_field", answer)
    body = {"operation_type": "irrigation", "target_id": "a", "idempotency_key": "k"}

    async def send(path, payload, **kw):
        if "?" not in path:
            raise HTTPException(
                409,
                {
                    "detail": {
                        "reason": advice.FIELD_UNCHECKED,
                        "field_id": "f",
                        "receipt_id": db.fetchrow.return_value["event_id"],
                        "operations": [{"operation_type": "irrigation"}],
                    }
                },
            )
        headers = {k.lower(): v for k, v in kw["assertion"].items()}
        verify_tenant_assertion(
            headers["x-tenant-assertion"],
            {"current": token},
            versions.SERVICE,
            tenant,
            expected_method="POST",
            expected_path=path,
            expected_request_id=headers["x-request-id"],
        )
        q = parse_qs(urlsplit(path).query)
        assert q[FARM_DEADLINE_KEY] == [(when + timedelta(hours=1)).isoformat()]
        assert q["advice_valid_until"] == q[FARM_DEADLINE_KEY]
        assert q["advice_request_binding"] == [request_binding(body)]
        assert request_binding(body) != request_binding({**body, "target_id": "b"})
        return {"ok": True}

    monkeypatch.setattr(client, "decision_post_json", send)
    assert asyncio.run(client.create_execution_request("a", body, tenant_id=tenant))["ok"]


def test_c05_farm_override_is_signed_and_invalid_choice_is_not_a_default(monkeypatch):
    import pytest
    from api import decision_service_client as client

    from shared.agronomy import agronomic_settings as settings

    key = settings.ADVICE_CLAIM
    setting = settings.AGRONOMIC_SETTINGS[key]
    with pytest.raises(settings.SettingRefused):
        settings.checked_value(setting, {"value": 0.5, "decided_by": "owner"})
    row = settings.checked_value(setting, {"value": 1, "decided_by": "owner"})
    db = AsyncMock()
    tenant = str(uuid4())
    db.fetchrow.return_value = _receipt(tenant, datetime.now(UTC))
    monkeypatch.setattr(client, "advice_field_refusal", AsyncMock(return_value=None))

    async def read(conn, tenant, field, keys, *, broken):
        assert key in keys
        return {key: row["value"]}

    monkeypatch.setattr(settings, "read_settings", read)
    signed = {}
    question = {
        "field_id": "f",
        "receipt_id": db.fetchrow.return_value["event_id"],
        "operations": [{"operation_type": "irrigation"}],
    }
    assert (
        asyncio.run(client.asked_advice_refusal(db, question, tenant, attestation=signed)) is None
    )
    assert signed == {"advice_claim_mode": "earliest-v1", "advice_farm_deadline": "unlimited"}
