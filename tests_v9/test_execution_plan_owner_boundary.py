"""Manual irrigation must use the authoritative decision plan for the exact tenant."""

import asyncio

import pytest
from fastapi import HTTPException

from api import decision_service_client as client

pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-00000000a11c"
OTHER = "00000000-0000-0000-0000-00000000b22c"
PLAN = "xplan_1"


def _owner(**changes):
    return {
        "status": "ok",
        "authoritative": True,
        "tenant_id": TENANT,
        "execution_plan_id": PLAN,
        "bound": True,
    } | changes


def _mock_owner(monkeypatch, response):
    calls = []

    async def get_json(path, *, tenant_id):
        calls.append((path, tenant_id))
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(client, "decision_get_json", get_json)
    return calls


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"tenant_id": OTHER}, 503),
        ({"tenant_id": None}, 503),
        ({"authoritative": False}, 503),
        ({"execution_plan_id": "xplan_2"}, 502),
    ],
)
def test_owner_read_rejects_mismatched_lineage(monkeypatch, changes, status):
    calls = _mock_owner(monkeypatch, _owner(**changes))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(client.get_execution_plan_state(PLAN, tenant_id=TENANT))
    assert exc.value.status_code == status
    assert calls == [(f"/v1/execution-plans/{PLAN}", TENANT)]


def test_missing_tenant_never_calls_owner(monkeypatch):
    calls = _mock_owner(monkeypatch, _owner())
    with pytest.raises(HTTPException) as exc:
        asyncio.run(client.get_execution_plan_state(PLAN))
    assert exc.value.status_code == 503
    assert calls == []


def test_owner_read_preserves_current_plan(monkeypatch):
    state = _owner(bound=False)
    calls = _mock_owner(monkeypatch, state)
    assert asyncio.run(client.get_execution_plan_state(PLAN, tenant_id=TENANT)) == state
    assert calls == [(f"/v1/execution-plans/{PLAN}", TENANT)]


@pytest.mark.parametrize("status", [404, 503])
def test_owner_refusals_are_not_replaced(monkeypatch, status):
    error = HTTPException(status_code=status, detail="owner refusal")
    _mock_owner(monkeypatch, error)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(client.get_execution_plan_state(PLAN, tenant_id=TENANT))
    assert exc.value is error
