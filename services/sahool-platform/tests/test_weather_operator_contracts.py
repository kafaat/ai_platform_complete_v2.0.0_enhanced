"""Operator endpoints keep authentication, cache ownership and diagnostics explicit."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit
SYNTHETIC_CREDENTIAL = "fixture-redis-credential-never-deployed"
REDIS_FAILURE = f"cannot connect redis://fixture:{SYNTHETIC_CREDENTIAL}@redis.invalid:6379/0"


@pytest.fixture
def weather(monkeypatch):
    from api.routers import weather as module

    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "fixture-weather-operator-token")
    monkeypatch.setenv("SAHOOL_WEATHER_CACHE_BACKEND", "redis")
    monkeypatch.setenv("SAHOOL_WEATHER_RATE_LIMIT_BACKEND", "redis")
    monkeypatch.setenv("SAHOOL_WEATHER_REDIS_URL", "redis://fixture.invalid:6379/0")
    monkeypatch.setattr(module, "_WEATHER_TILE_CACHE", {})
    monkeypatch.setattr(module, "_WEATHER_RATE_WINDOWS", {})
    monkeypatch.setattr(module, "_WEATHER_REDIS_CLIENT", None)
    monkeypatch.setattr(module, "_WEATHER_REDIS_LAST_ERROR", None)
    monkeypatch.setattr(module, "_WEATHER_RATE_REDIS_LAST_ERROR", None)
    return module


def http_client(weather):
    app = FastAPI()
    app.include_router(weather.router)
    assert not app.dependency_overrides
    return TestClient(app)


class BrokenAsyncRedis:
    async def get(self, *_args):
        raise ConnectionError(REDIS_FAILURE)

    async def setex(self, *_args):
        raise ConnectionError(REDIS_FAILURE)

    async def execute_command(self, command, _key):
        assert command == "INCR"
        raise ConnectionError(REDIS_FAILURE)


@pytest.mark.parametrize("failure_at", ["create", "read", "write", "rate_create", "rate_count"])
async def test_public_redis_diagnostics_never_include_exception_text(
    weather, monkeypatch, failure_at
):
    import redis.asyncio as redis

    def failed_client(*_args, **_kwargs):
        raise ConnectionError(REDIS_FAILURE)

    monkeypatch.setattr(redis, "from_url", failed_client)
    if failure_at not in {"create", "rate_create"}:
        monkeypatch.setattr(weather, "_WEATHER_REDIS_CLIENT", BrokenAsyncRedis())
    if failure_at == "create":
        await weather._weather_redis_client()
    elif failure_at == "read":
        await weather._cache_get_async("fixture")
    elif failure_at == "write":
        await weather._cache_set_async("fixture", {"temperature": 20})
    else:
        await weather._redis_rate_limit_result(None, "default")

    with http_client(weather) as client:
        for path in ("observability", "tile-cache/backend", "rate-limit/backend"):
            response = client.get(f"/api/v1/weather/{path}")
            assert response.status_code == 200
            safe = SYNTHETIC_CREDENTIAL not in response.text and "redis://" not in response.text
            assert safe, (
                "public diagnostics exposed the Redis exception's private connection details"
            )
        path = "rate-limit/backend" if failure_at.startswith("rate") else "tile-cache/backend"
        assert client.get(f"/api/v1/weather/{path}").json()["redis_last_error"] == "ConnectionError"


def test_prune_is_authenticated_and_describes_its_process_memory_owner(weather):
    weather._WEATHER_TILE_CACHE["expired"] = (
        weather.monotonic() - weather._WEATHER_TILE_STALE_TTL_S - 2,
        {"fixture": True},
    )
    with http_client(weather) as client:
        assert client.post("/api/v1/weather/tile-cache/prune").status_code == 403
        assert (
            client.post(
                "/api/v1/weather/tile-cache/prune", headers={"X-Agent-Token": "wrong"}
            ).status_code
            == 403
        )
        assert "expired" in weather._WEATHER_TILE_CACHE
        response = client.post(
            "/api/v1/weather/tile-cache/prune",
            headers={"X-Agent-Token": "fixture-weather-operator-token"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["removed"] == 1 and body["after"] == 0
        assert body["cache_owner"] == "sahool-platform"
        assert body["cache_scope"] == "process_memory"
        assert body["cache"]["cache_owner"] == "sahool-platform"
        assert body["cache"]["cache_scope"] == "process_memory"
        assert body["affects_redis"] is False
        assert body["affects_weather_service"] is False


def test_smoke_plan_requires_ready_status_and_names_service_credentials(weather):
    with http_client(weather) as client:
        response = client.get("/api/v1/weather/runtime-smoke-plan")
    assert response.status_code == 200
    body = response.json()
    by_path = {item["path"]: item for item in body["critical_endpoints"]}
    ready = by_path["/api/v1/weather/readyz"]
    assert ready["expected"] == [200]
    assert ready["required_status"] == "ready"
    for name in ("runtime-contract", "env-doctor", "metrics.prom"):
        assert by_path[f"/api/v1/weather/{name}"]["requires_service_token"] is True
    assert body["service_token_env"] == "SAHOOL_AGENT_TOKEN"
    assert body["service_token_header"] == "X-Agent-Token"
    assert body["optional_external_refusal_is_provider_success"] is False


def test_generated_plan_and_cli_cover_the_same_control_endpoints(weather):
    from scripts.weather_runtime_smoke import _default_probes

    plan = weather.weather_runtime_smoke_plan()
    advertised = {item["path"]: item for item in plan["critical_endpoints"]}
    probes = _default_probes()
    assert set(advertised) == {probe.path for probe in probes}
    for probe in probes:
        item = advertised[probe.path]
        assert item["expected"] == list(probe.expected)
        assert item.get("requires_service_token", False) == probe.requires_service_token


@pytest.fixture
def service_cache(monkeypatch):
    root = Path(os.environ.get("WEATHER_REPAIR_SOURCE_ROOT", Path(__file__).resolve().parents[3]))
    spec = importlib.util.spec_from_file_location(
        "operator_contract_service_cache", root / "services/weather-service/cache.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "REDIS_URL", "redis://fixture.invalid:6379/0")
    return module


class BrokenSyncRedis:
    def get(self, *_args):
        raise ConnectionError(REDIS_FAILURE)

    def setex(self, *_args):
        raise ConnectionError(REDIS_FAILURE)


@pytest.mark.parametrize("failure_at", ["create", "read", "write"])
def test_service_cache_stats_never_include_redis_exception_text(
    service_cache, monkeypatch, failure_at
):
    import redis

    def failed_client(*_args, **_kwargs):
        raise ConnectionError(REDIS_FAILURE)

    monkeypatch.setattr(redis.Redis, "from_url", failed_client)
    if failure_at != "create":
        monkeypatch.setattr(service_cache, "_REDIS_CLIENT", BrokenSyncRedis())
    if failure_at == "read":
        service_cache.get("fixture")
    elif failure_at == "write":
        service_cache.set("fixture", {"temperature": 20})
    stats = service_cache.stats()
    safe = SYNTHETIC_CREDENTIAL not in str(stats) and "redis://" not in str(stats)
    assert safe, "weather-service cache stats exposed private connection details"
    assert stats["redis_error"] == "ConnectionError"


def test_service_cache_stats_describe_the_owner_of_entries(service_cache, monkeypatch):
    monkeypatch.setattr(service_cache, "REDIS_URL", None)
    service_cache.set("fixture", {"temperature": 20})
    stats = service_cache.stats()
    assert stats["entries"] == stats["local_entries"] == 1
    assert stats["cache_owner"] == "weather-service"
    assert stats["cache_scope"] == "service_cache"
