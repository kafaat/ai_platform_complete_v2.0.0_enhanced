"""C05 platform to decision owner signed handoff, with a synthetic farm clock."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit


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
    db.fetchrow.return_value = {"field_id": "f", "field_digest": "value", "occurred_at": when}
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
                        "receipt_id": "event",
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
    db.fetchrow.return_value = {
        "field_id": "f",
        "field_digest": "d",
        "occurred_at": datetime.now(UTC),
    }
    monkeypatch.setattr(client, "advice_field_refusal", AsyncMock(return_value=None))

    async def read(conn, tenant, field, keys, *, broken):
        assert key in keys
        return {key: row["value"]}

    monkeypatch.setattr(settings, "read_settings", read)
    signed = {}
    question = {
        "field_id": "f",
        "receipt_id": "r",
        "operations": [{"operation_type": "irrigation"}],
    }
    assert (
        asyncio.run(client.asked_advice_refusal(db, question, "tenant", attestation=signed)) is None
    )
    assert signed == {"advice_claim_mode": "earliest-v1", "advice_farm_deadline": "unlimited"}


@pytest.mark.parametrize("age", [10, 11])
def test_platform_receipt_belongs_to_a_fresh_question(monkeypatch, age):
    from types import SimpleNamespace

    from api import service_token_auth as platform
    from starlette.datastructures import Headers, QueryParams

    from shared.security import claim_check, service_tenant_assertion
    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    tenant = str(uuid4())
    monkeypatch.setenv("DECISION_CLAIM_AUTHORITY_KEY", uuid4().hex)
    now = 1_800_000_000
    monkeypatch.setattr(service_tenant_assertion, "time", SimpleNamespace(time=lambda: now))
    decide = AsyncMock(return_value=True)
    monkeypatch.setattr(platform, "_decision_claim_allowed", decide)

    def question(field):
        context = '{"specialty":null}'
        headers = tenant_assertion_headers(
            key=claim_check.key(),
            key_id="current",
            service=claim_check.SERVICE,
            tenant_id=tenant,
            method="GET",
            path=claim_check.path_for(field, context),
        )
        headers[claim_check.HEADER] = context
        return SimpleNamespace(
            method="GET",
            path_params={"field_id": field},
            headers=Headers(headers),
            query_params=QueryParams(tenant_id=tenant),
        )

    first, other = question("f1"), question("f2")
    now += age
    check = platform.check_decision_claim(first, tenant)
    if age == 11:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(check)
        assert exc.value.status_code == 401 and exc.value.detail == "claim_signature_invalid"
        decide.assert_not_awaited()
        return
    answer = asyncio.run(check)
    decide.assert_awaited_once_with(tenant, "f1", {"specialty": None})
    assert answer["allowed"] is True
    assert answer["proof"] == claim_check.proof(first.headers["X-Tenant-Assertion"], True)
    assert answer["proof"] != claim_check.proof(other.headers["X-Tenant-Assertion"], True)
