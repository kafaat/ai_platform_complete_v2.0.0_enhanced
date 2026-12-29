"""Advice about a field that changed since is not carried out: the platform answers for the field."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from api import decision_service_client as client
from api import platform_runtime
from fastapi import HTTPException

from shared import water_ledger_version as ledger_versions
from shared.ai import advice_audit_receipt as advice
from shared.ai import advice_farm_age
from shared.security.service_tenant_assertion import verify_tenant_assertion

TENANT = "00000000-0000-0000-0000-000000000002"
KEY = "k" * 32
QUESTION = {
    "reason": advice.FIELD_UNCHECKED,
    "receipt_id": "6f1f8f0e-5d0a-4c55-9d55-0000000a0055",
    "field_id": "f-1",
}


@pytest.fixture
def owner(monkeypatch):
    """decision-service as the platform meets it: it asks until the signed word answers."""
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", KEY)
    calls, answers = [], {"refuses": QUESTION, "status": 409}

    async def post(path, payload, *, assertion=None, **_kwargs):
        url = urlsplit(path)
        words = {name: values[0] for name, values in parse_qs(url.query).items()}
        calls.append(words)
        if words:
            verify_tenant_assertion(
                assertion["X-Tenant-Assertion"],
                {"current": KEY},
                ledger_versions.SERVICE,
                TENANT,
                expected_method="POST",
                expected_path=path,
                expected_request_id=assertion["X-Request-Id"],
            )
        if words.get(advice.FIELD_UNCHANGED_KEY) == QUESTION["receipt_id"]:
            return {"accepted": True}
        # What FastAPI makes of ``HTTPException(status, detail=...)``, read by the real client.
        answer = httpx.Response(answers["status"], json={"detail": answers["refuses"]})
        raise HTTPException(answer.status_code, client._detail_from_response(answer))

    monkeypatch.setattr(client, "decision_post_json", post)
    return calls, answers


async def _request(**more):
    return await client.create_execution_request("auth-1", {}, tenant_id=TENANT, **more)


async def test_the_question_is_answered_and_asked_again(owner, monkeypatch):
    calls, _ = owner
    looked = []

    async def unchanged(question, tenant):
        looked.append((question["field_id"], tenant))

    monkeypatch.setattr(client, "_require_unchanged_field", unchanged)
    word = {advice.FIELD_UNCHANGED_KEY: QUESTION["receipt_id"]}
    assert await _request() == {"accepted": True}
    assert calls == [{}, word] and looked == [("f-1", TENANT)]
    # The word on the ledger row goes with both.
    calls.clear()
    await _request(ledger_version="a" * 64)
    ledger = {ledger_versions.KEY: "a" * 64}
    assert calls == [ledger, {**ledger, **word}]


async def test_the_end_of_the_farms_limit_goes_with_the_word(owner, monkeypatch):
    """decision-service keeps it for the claim; without a limit of the farm nothing is said."""
    calls, _ = owner
    end = datetime(2026, 12, 29, 10, 30, tzinfo=timezone(timedelta(hours=3)))

    async def allowed(_question, _tenant):
        return {
            advice_farm_age.VALID_UNTIL_KEY: end.isoformat(),
            advice_farm_age.FARM_DEADLINE_KEY: end.isoformat(),
        }

    monkeypatch.setattr(client, "_require_unchanged_field", allowed)
    assert await _request() == {"accepted": True}
    assert calls[1] == {
        advice.FIELD_UNCHANGED_KEY: QUESTION["receipt_id"],
        advice_farm_age.VALID_UNTIL_KEY: "2026-12-29T10:30:00+03:00",
        advice_farm_age.FARM_DEADLINE_KEY: "2026-12-29T10:30:00+03:00",
        "advice_request_binding": advice_farm_age.request_binding({}),
    }


@pytest.mark.parametrize(
    ("status", "refusal"),
    [(409, "receipt_expired"), (409, {"reason": "another"}), (503, QUESTION)],
)
async def test_another_refusal_is_passed_on_as_it_is(owner, status, refusal):
    calls, answers = owner
    answers.update(status=status, refuses=refusal)
    with pytest.raises(HTTPException) as refused:
        await _request()
    assert (refused.value.status_code, refused.value.detail) == (
        status,
        {"detail": refusal},
    )
    assert calls == [{}]


async def test_a_field_that_cannot_be_read_is_not_taken_for_unchanged(owner, monkeypatch):
    calls, _ = owner
    monkeypatch.setattr(platform_runtime, "_DB_POOL", None)
    with pytest.raises(HTTPException) as refused:
        await _request()
    assert refused.value.status_code == 503 and calls == [{}]


@pytest.mark.parametrize("detail", ["decision-service unavailable", None, ["a"]])
async def test_a_refusal_that_is_no_answer_of_the_owner_is_passed_on(monkeypatch, detail):
    """The client's own 502 and 503 carry a sentence, not the owner's body."""

    async def post(*_args, **_kwargs):
        raise HTTPException(503, detail)

    monkeypatch.setattr(client, "decision_post_json", post)
    with pytest.raises(HTTPException) as refused:
        await _request()
    assert refused.value.status_code == 503
    assert detail is None or refused.value.detail == detail


async def test_a_credential_too_short_to_sign_vouches_for_nothing(owner, monkeypatch):
    calls, _ = owner

    async def unchanged(_question, _tenant):
        raise AssertionError("the field is not looked at for a word that cannot be signed")

    monkeypatch.setattr(client, "_require_unchanged_field", unchanged)
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", "k" * 31)
    with pytest.raises(HTTPException) as refused:
        await _request()
    assert (refused.value.status_code, refused.value.detail) == (503, advice.CHECK_UNAVAILABLE)
    assert calls == [{}]
