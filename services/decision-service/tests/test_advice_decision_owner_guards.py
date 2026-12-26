"""ADR-0055: later domain writes cannot silently introduce a fresh citation."""

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit
_TENANT = "00000000-0000-0000-0000-00000000a055"
_TOKEN = "isolated-test-token"
_RECEIPT = "624ee5a8-a3a1-4651-9af0-c4f99066fc24"
_CITATION = {"advice_receipt_id": _RECEIPT}
_CASES = [
    (
        "/v1/decisions/d/execution-plan",
        "create_execution_plan",
        {
            "review_id": "r",
            "candidate_lineage_id": "l",
            "operation_type": "irrigation",
            "idempotency_key": "id",
        },
        {"safety_conditions": {"nested": [_CITATION]}},
        {"status": "ok", "execution_plan_id": "p"},
    ),
    (
        "/v1/outcomes/record",
        "persist_outcome_record",
        {"decision_id": "d", "field_id": "f", "success": False},
        {"actual": {"nested": _CITATION}},
        {"outcome_id": "o", "outcome": {"decision_id": "d", "success": False}},
    ),
    (
        "/v1/recommendation-outcomes",
        "persist_recommendation_outcome",
        {"recommendation_id": "r", "field_id": "f", "outcome": "pending"},
        {"metadata": {"source": "ai-agronomist"}},
        {"outcome_id": "o"},
    ),
    (
        "/v1/execution-requests/x/verify-outcome",
        "verify_execution_outcome",
        {
            "execution_plan_id": "p",
            "dispatch_authorization_id": "a",
            "decision_id": "d",
            "receipt_id": "actuator-receipt",
            "verification_state": "verified_failure",
            "evidence_snapshot_id": "snapshot",
            "idempotency_key": "id",
        },
        {"metrics": {"reference": f"ai_advice:{_RECEIPT}"}},
        {"status": "ok", "outcome_id": "o"},
    ),
    (
        "/v1/dispatch-authorizations/a/execute",
        "create_execution_request",
        {
            "dispatch_authorization_id": "a",
            "execution_plan_id": "p",
            "decision_id": "d",
            "target_type": "equipment",
            "target_id": "v",
            "operation_type": "irrigation",
            "command_payload": {"command": "open_valve"},
            "idempotency_key": "id",
        },
        {"command_payload": {"command": "open_valve", "payload": {"why": [_CITATION]}}},
        {"status": "ok", "execution_request_id": "x"},
    ),
]


@pytest.mark.parametrize("path,writer,body,extra,result", _CASES)
def test_direct_owner_refuses_declared_and_undeclared_advice_but_allows_manual(
    monkeypatch, path, writer, body, extra, result
):
    import main

    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", _TOKEN)
    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    save = AsyncMock(return_value=result)
    monkeypatch.setattr(main, writer, save)
    http = TestClient(main.app)
    headers = {
        "Authorization": f"Bearer {_TOKEN}",
        "X-Tenant-Id": _TENANT,
        "X-Created-By": "human",
        "X-Verified-By": "human",
        "X-Requested-By": "human",
    }
    for marker in (extra, _CITATION):
        response = http.post(path, headers=headers, json={**body, **marker})
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["reason"] == "advice_requires_governed_decision"
    save.assert_not_awaited()
    response = http.post(path, headers=headers, json=body)
    assert response.status_code == 200, response.text
    save.assert_awaited_once()


@pytest.mark.parametrize("number", ["NaN", "Infinity", "1e309"])
@pytest.mark.parametrize("where", ['"metrics": {"kc": %s}', '"undeclared": %s'])
def test_an_outcome_with_a_number_that_is_none_is_refused_and_not_kept(monkeypatch, where, number):
    import main

    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", _TOKEN)
    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    save = AsyncMock()
    monkeypatch.setattr(main, "persist_outcome_record", save)
    response = TestClient(main.app, raise_server_exceptions=False).post(
        "/v1/outcomes/record",
        headers={
            "Authorization": f"Bearer {_TOKEN}",
            "X-Tenant-Id": _TENANT,
            "X-Created-By": "human",
            "Content-Type": "application/json",
        },
        content='{"decision_id": "d", "field_id": "f", %s}' % (where % number),
    )
    assert response.status_code == 422, response.text
    save.assert_not_awaited()


def test_an_outcome_is_answered_with_the_verdict_that_was_stored(ask):
    response, _written = ask(1, success=True)
    assert response.json()["success"] is response.json()["outcome"]["success"] is False


_CLOSE = {"command": "close_valve", "payload": {"cmd": "off"}}


@pytest.fixture
def ask(monkeypatch):
    """One request to a route of ``_CASES``: the answer, and whether the record was written."""
    import main

    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", _TOKEN)
    monkeypatch.setattr(main, "sor_enabled", lambda: True)

    def send(case, **changed):
        path, writer, body, _, result = _CASES[case]
        save = AsyncMock(return_value=result)
        monkeypatch.setattr(main, writer, save)
        response = TestClient(main.app).post(
            path,
            headers={
                "Authorization": f"Bearer {_TOKEN}",
                "X-Tenant-Id": _TENANT,
                "X-Created-By": "human",
                "X-Requested-By": "human",
            },
            json={**body, **changed},
        )
        return response, save.await_count

    return send


@pytest.mark.parametrize("operation", ["irrigation", "valve_close"])
def test_a_close_is_never_refused_for_what_it_cites(ask, operation):
    response, written = ask(4, operation_type=operation, command_payload=_CLOSE, **_CITATION)
    assert (response.status_code, written) == (200, 1), response.text


@pytest.mark.parametrize(
    ("case", "changed"),
    [
        # A plan carries no command, so its name does not say what will be done under it.
        (0, {"operation_type": "stop_irrigation"}),
        (0, {"operation_type": "stop_irrigation", "constraints": {"why": f"ai_advice:{_RECEIPT}"}}),
        (4, {"command_payload": {"command": "close_valve", "payload": {"cmd": "open_valve"}}}),
        (4, {"operation_type": "stop_irrigation", "command_payload": {"cmd": "open_valve"}}),
        (4, {"operation_type": "stop_irrigation", "command_payload": {}}),
        (4, {"target_type": "task", "command_payload": _CLOSE}),
        (4, {"target_type": "task", "command_payload": {**_CLOSE, "instructions": "x"}}),
    ],
    ids=["plan", "plan-why", "decoy", "opens", "no-command", "task", "task-instructions"],
)
def test_what_is_not_a_devices_close_is_asked(ask, case, changed):
    response, written = ask(case, **changed, **_CITATION)
    assert (response.status_code, written) == (422, 0), response.text
    assert response.json()["detail"]["reason"] == "advice_requires_governed_decision"


def test_review_approval_cannot_inject_advice_rejection_and_manual_persist(monkeypatch):
    import main

    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", _TOKEN)
    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    monkeypatch.setattr(main, "_specialist_separation_of_duties", AsyncMock())
    writer = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(main, "review_decision", writer)
    http = TestClient(main.app)
    headers = {
        "Authorization": f"Bearer {_TOKEN}",
        "X-Tenant-Id": _TENANT,
        "X-Reviewed-By": "human",
    }
    body = {
        "action": "approve",
        "candidate_lineage_id": "lin",
        "idempotency_key": "id",
        "policy_version": "v1",
        "decision_value_digest": "a" * 64,
    }
    for marker in ({"reason": f"ai_advice:{_RECEIPT}"}, {"nested": [_CITATION]}):
        response = http.post("/v1/decisions/d/review", headers=headers, json={**body, **marker})
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["reason"] == "advice_requires_governed_decision"
    writer.assert_not_awaited()
    response = http.post("/v1/decisions/d/review", headers=headers, json=body)
    assert response.status_code == 200, response.text
    writer.assert_awaited_once()
    response = http.post(
        "/v1/decisions/d/review",
        headers=headers,
        json={
            **body,
            "action": "reject",
            "reason": f"ai_advice:{_RECEIPT}",
            "nested": [_CITATION],
        },
    )
    assert response.status_code == 200, response.text
    assert writer.await_count == 2
    assert writer.await_args.kwargs["action"] == "reject"


_APPROVAL = (
    "/v1/decisions/d/review",
    "review_decision",
    {"action": "approve", "candidate_lineage_id": "lin", "idempotency_key": "id"}
    | {"policy_version": "v1", "decision_value_digest": "a" * 64},
    {},
    {"status": "ok"},
)


@pytest.mark.parametrize(
    "path,writer,body,extra,result", [_CASES[0], _CASES[3], _CASES[4], _APPROVAL]
)
def test_the_advisor_cannot_be_the_actor_of_an_approval_a_plan_or_a_verification(
    monkeypatch, path, writer, body, extra, result
):
    import main

    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", _TOKEN)
    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    save = AsyncMock(return_value=result)
    monkeypatch.setattr(main, writer, save)
    response = TestClient(main.app).post(
        path,
        headers={
            "Authorization": f"Bearer {_TOKEN}",
            "X-Tenant-Id": _TENANT,
            "X-Created-By": "service:ai_agronomist",
            "X-Verified-By": "service:ai_agronomist",
            "X-Reviewed-By": "service:ai_agronomist",
            "X-Requested-By": "service:ai_agronomist",
        },
        json=body,
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["reason"] == "advice_requires_governed_decision"
    save.assert_not_awaited()
