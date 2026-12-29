"""The aggregate may publish status but never the payload of an operator probe."""

import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.platform_runtime import get_current_user  # noqa: E402
from api.routers import settings  # noqa: E402
from core.canonical_schemas import UserRole, UserSchema  # noqa: E402

pytestmark = pytest.mark.unit
PATH = "/api/v1/settings"
VIEW = PATH + "?view=service-health"


@pytest.mark.parametrize(
    "body,code,expected",
    [
        ({"status": "ready"}, 200, "unknown"),
        ({"status": "ready", "service": "sahool-platform"}, 200, "unknown"),
        ({"status": "ready", "service": "auth", "component": "frontend-gateway"}, 200, "unknown"),
        ({"status": "ready", "service": "auth", "ready": False}, 200, "unknown"),
        ({"status": "ready", "service": "auth"}, 200, "ok"),
        ({"status": "degraded", "service": "auth"}, 200, "error"),
        ({"status": "not_ready", "service": "auth"}, 503, "error"),
        ({"detail": "forbidden"}, 403, "forbidden"),
    ],
)
def test_identity_and_status_are_both_required(body, code, expected):
    assert settings._verdict(httpx.Response(code, json=body), "auth") == expected


def test_anonymous_clients_never_trigger_service_probes(monkeypatch):
    async def forbidden():
        pytest.fail("probe before authentication")

    app = FastAPI()
    app.include_router(settings.router)
    monkeypatch.setattr(settings, "service_health_snapshot", forbidden)
    assert TestClient(app).get(VIEW).status_code == 401


def test_only_per_card_verdicts_cross_the_boundary(monkeypatch):
    app = FastAPI()
    app.include_router(settings.router)
    app.dependency_overrides[get_current_user] = lambda: UserSchema("u", "t", UserRole.OWNER, "u")
    owners = {}
    calls = []
    monkeypatch.setenv("SUPERVISOR_AGENT_URL", "http://supervisor-agent.test")
    for name, (owner, setting, _) in settings.PROBES.items():
        if name == "supervisor-agent":
            monkeypatch.delenv(setting, raising=False)
            continue
        monkeypatch.setenv(setting, f"http://{name}.test")
        owners[name] = owner

    async def probe(client, url):
        request = httpx.URL(url)
        assert request.path == "/readyz"
        assert not client.follow_redirects
        assert "authorization" not in client.headers
        name = request.host.split(".")[0]
        calls.append(name)
        if name == "soil-service":
            return httpx.Response(200, text="<html>SPA</html>")
        if name == "indicators-service":
            return httpx.Response(200, content=b"{", headers={"Content-Type": "application/json"})
        if name == "auth-service":
            return httpx.Response(401)
        return httpx.Response(
            200, json={"service": owners[name], "status": "ready", "redis": "private"}
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", probe)
    result = TestClient(app).get(VIEW)
    assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
    assert "private" not in result.text
    rows = result.json()["services"]
    assert sorted(calls) == [
        "auth-service",
        "indicators-service",
        "notification-agent",
        "soil-service",
        "vegetation-service",
        "weather-service",
    ]
    assert len(rows) == 7
    assert {"name": "supervisor-agent", "status": "unknown", "latency": None} in rows
    assert all(set(row) == {"name", "latency", "status"} for row in rows)
    assert {row["name"]: row["status"] for row in rows} == {
        **dict.fromkeys(owners, "ok"),
        "soil-service": "unknown",
        "indicators-service": "unknown",
        "supervisor-agent": "unknown",
        "auth-service": "forbidden",
    }


def test_service_view_reuses_settings_without_an_additional_mount():
    from api.main import app

    from scripts.ci import endpoint_ui_coverage_gate as gate

    selected = [
        route
        for route in app.routes
        if getattr(route, "path", None) == PATH and "GET" in route.methods
    ]
    assert not any(getattr(route, "path", None) == PATH + "/service-health" for route in app.routes)
    assert "view" in {p.name for p in selected[0].dependant.query_params}
    actual = gate.mounted_http(selected)
    expected, review = gate.platform_inventory()
    assert actual == {"GET " + PATH: expected["GET " + PATH]}
    assert review["GET " + PATH]["consumer"] == "web"


@pytest.mark.parametrize(
    "query", ["view=other", "view=service-health&farm_id=x", "scope=x&view=service-health"]
)
def test_settings_view_must_not_bypass_farm_or_scope_filters(query):
    app = FastAPI()
    app.include_router(settings.router)
    app.dependency_overrides[get_current_user] = lambda: UserSchema("u", "t", UserRole.OWNER, "u")
    result = TestClient(app).get(PATH + "?" + query)
    assert result.status_code == 422
    assert result.json()["detail"] == "invalid_settings_view"
