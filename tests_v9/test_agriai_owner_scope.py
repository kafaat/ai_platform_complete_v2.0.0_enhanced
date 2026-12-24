"""Supervisor authorizes the exact farm and field before invoking the computation service."""

import secrets
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from service_module import load_service_main

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
SCOPE = {"tenant_id": "tenant-a", "user_id": "user-a", "farm_id": "farm-a", "field_id": "field-a"}
QUERY = {"farm_id": SCOPE["farm_id"], "field_id": SCOPE["field_id"]}
OWNER = {"status": "authorized", **SCOPE}
TOKEN = "fixture-agent-token"


@pytest.fixture
def routed(monkeypatch):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", TOKEN)
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", secrets.token_urlsafe(32))
    supervisor = load_service_main(
        str(ROOT / "services/supervisor-agent"), required_attrs=("app", "_get_current_user")
    )
    monkeypatch.setitem(
        supervisor.app.dependency_overrides,
        supervisor._get_current_user,
        lambda: {
            "sub": SCOPE["user_id"],
            "tenant_id": SCOPE["tenant_id"],
            "_mcp_bearer": "user-jwt",
        },
    )
    monkeypatch.setattr(supervisor, "PLATFORM_URL", "http://platform.test")
    monkeypatch.setenv("AGRIAI_ENGINE_URL", "http://engine.test")
    calls = []
    replies = {"platform.test": (200, OWNER), "engine.test": (200, {"output_hash": "digest"})}

    async def reply(request):
        calls.append(request)
        status, body = replies[request.url.host]
        return httpx.Response(status, json=body)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(reply), **kwargs),
    )
    return TestClient(supervisor.app), calls, replies


@pytest.mark.parametrize("operation", ["simulate", "plan"])
def test_scoped_calculation_retains_engine_identity_without_forwarding_client_authority(
    routed, operation
):
    client, calls, _ = routed
    response = client.post(
        f"/v1/agriai/{operation}",
        params=QUERY,
        json={"weather": {"gdd": 600}},
        headers={"X-Agent-Token": "client-token", "X-Tenant-Id": "client-tenant"},
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "scope": SCOPE,
        "basis": "caller_scenario",
        "actionable": False,
        "result": {"output_hash": "digest"},
    }
    owner, engine = calls
    assert owner.url.path == "/internal/fields/field-a/state"
    assert dict(owner.url.params) == {"tenant_id": "tenant-a", "agriai_farm_id": "farm-a"}
    assert owner.headers["authorization"] == "Bearer user-jwt"
    assert owner.headers["x-tenant-assertion"]
    assert owner.headers["x-agent-token"] == engine.headers["x-agent-token"] == TOKEN
    assert engine.url.path == f"/v1/{operation}" and not engine.url.params
    assert "authorization" not in engine.headers and "x-tenant-id" not in engine.headers
    assert engine.content == b'{"weather":{"gdd":600}}'


@pytest.mark.parametrize(
    ("owner", "status"),
    [
        ((401, {}), 401),
        ((403, {}), 403),
        ((404, {}), 404),
        ((503, {}), 503),
        ((307, {}), 503),
        ((200, {**OWNER, "farm_id": "farm-b"}), 503),
        ((200, {**OWNER, "user_id": "user-b"}), 503),
    ],
)
def test_owner_refusal_never_invokes_engine(routed, owner, status):
    client, calls, replies = routed
    replies["platform.test"] = owner
    assert client.post("/v1/agriai/plan", params=QUERY, json={}).status_code == status
    assert [r.url.host for r in calls] == ["platform.test"]


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b'{"agronomic_context":{"field_id":"field-a"}}', 422),
        (b'{"evidence":[]}', 422),
        (b'{"field_id":"field-b"}', 422),
        (b'{"soil":{},"soil":{}}', 422),
        (b'{"soil":{"value":NaN}}', 422),
        (b" " * ((1 << 20) + 1), 413),
    ],
)
def test_invalid_scenario_does_not_invoke_engine(routed, body, status):
    client, calls, _ = routed
    assert (
        client.post(
            "/v1/agriai/plan",
            params=QUERY,
            content=body,
            headers={"Content-Type": "application/json"},
        ).status_code
        == status
    )
    assert calls == []


def test_unscoped_or_internal_operation_never_reaches_owner_or_engine(routed):
    client, calls, _ = routed
    assert client.post("/v1/agriai/simulate", json={}).status_code == 422
    assert (
        client.post(
            "/v1/agriai/plan", params={**QUERY, "farm_id": ["farm-a", "farm-b"]}, json={}
        ).status_code
        == 422
    )
    assert client.post("/v1/agriai/recommend", params=QUERY, json={}).status_code == 404
    assert client.post("/v1/agriai/replay/verify", params=QUERY, json={}).status_code == 404
    assert calls == []
