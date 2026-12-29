from __future__ import annotations

import importlib
import sys
from pathlib import Path

from fastapi.testclient import TestClient

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

main = importlib.import_module("main")
cache = importlib.import_module("cache")


def test_readyz_reports_ready_when_open_meteo_probe_succeeds(monkeypatch):
    async def ok_probe():
        return {"ok": True, "provider": "open-meteo", "time": "2026-07-09T12:00"}

    monkeypatch.setattr(main, "readiness_probe", ok_probe)
    client = TestClient(main.app)
    payload = client.get("/readyz").json()
    assert payload["status"] == "ready"
    assert payload["upstream_open_meteo"]["ok"] is True
    assert payload["cache"]["backend"] in {"memory", "redis"}
    assert payload["circuit_breaker"]["provider"] == "open-meteo"


def test_readyz_reports_degraded_when_open_meteo_probe_fails(monkeypatch):
    async def bad_probe():
        return {"ok": False, "provider": "open-meteo", "error": "circuit breaker is open"}

    monkeypatch.setattr(main, "readiness_probe", bad_probe)
    client = TestClient(main.app)
    response = client.get("/readyz")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "degraded"
    assert payload["upstream_open_meteo"]["ok"] is False


def test_cache_falls_back_to_memory_when_redis_is_configured_but_unavailable(monkeypatch):
    class FailingRedis:
        @classmethod
        def from_url(cls, *_args, **_kwargs):
            raise RuntimeError("redis unavailable")

    class RedisModule:
        Redis = FailingRedis

    monkeypatch.setitem(sys.modules, "redis", RedisModule)
    monkeypatch.setattr(cache, "REDIS_URL", "redis://does-not-exist:6379/0")
    monkeypatch.setattr(cache, "_REDIS_CLIENT", None)
    monkeypatch.setattr(cache, "_REDIS_ERROR", None)
    cache._CACHE.clear()

    cache.set("k", {"value": 7})
    value, state, _age = cache.get("k")
    stats = cache.stats()

    assert value == {"value": 7}
    assert state == "fresh"
    assert stats["backend"] == "memory"
    assert stats["redis_configured"] is True
    # Diagnostics are redacted to the exception class (owner patch f39aa8c6): the
    # backend message can carry a host or credential, so it never reaches the report.
    assert stats["redis_error"] == "RuntimeError"
    assert "redis unavailable" not in str(stats)


def test_cache_uses_redis_backend_when_available(monkeypatch):
    class FakeRedisClient:
        store: dict[str, str] = {}
        ttls: dict[str, int] = {}

        def ping(self):
            return True

        def get(self, key: str):
            return self.store.get(key)

        def setex(self, key: str, ttl: int, value: str):
            self.store[key] = value
            self.ttls[key] = ttl
            return True

        def ttl(self, key: str):
            # عدّادُ الخادم: كامل المدّة فور الكتابة ⇒ عمرٌ صفر بحقّ لا بالتلفيق.
            return self.ttls.get(key, -2)

    class FakeRedisFactory:
        @classmethod
        def from_url(cls, *_args, **_kwargs):
            return FakeRedisClient()

    class RedisModule:
        Redis = FakeRedisFactory

    monkeypatch.setitem(sys.modules, "redis", RedisModule)
    monkeypatch.setattr(cache, "REDIS_URL", "redis://redis:6379/0")
    monkeypatch.setattr(cache, "_REDIS_CLIENT", None)
    monkeypatch.setattr(cache, "_REDIS_ERROR", None)
    cache._CACHE.clear()

    cache.set("redis-key", {"temperature_c": 28.5})
    value, state, age = cache.get("redis-key")
    stats = cache.stats()

    assert value == {"temperature_c": 28.5}
    assert state == "fresh"
    assert age == 0
    assert stats["backend"] == "redis"
    assert stats["redis_configured"] is True


def test_failed_redis_write_keeps_newer_value_until_complete_same_key_recovery(monkeypatch):
    import json

    class IntermittentRedis:
        rejected_prefix = "sahool:weather:fresh:"
        stored = {}

        def setex(self, key, ttl, value):
            if self.rejected_prefix and key.startswith(self.rejected_prefix):
                raise RuntimeError("weather cache write refused")
            self.stored[key] = value

        def get(self, key):
            return self.stored.get(key)

        def ttl(self, key):
            return int(cache.TTL_S) - 3

    client = IntermittentRedis()
    monkeypatch.setattr(cache, "REDIS_URL", "redis://fixture")
    monkeypatch.setattr(cache, "_REDIS_CLIENT", client)
    monkeypatch.setattr(cache, "_REDIS_ERROR", None)
    monkeypatch.setattr(cache, "_CACHE", {})
    clock = [100.0]
    monkeypatch.setattr(cache, "monotonic", lambda: clock[0])
    client.stored[cache._fresh_key("k")] = json.dumps({"value": {"revision": 0}})
    cache.set("k", {"revision": 1})
    assert cache.get("k") == ({"revision": 1}, "fresh", 0)
    assert cache.stats()["redis_error"] == "RuntimeError"

    client.rejected_prefix = "sahool:weather:stale:"
    cache.set("k", {"revision": 2})
    clock[0] += cache.TTL_S + 1
    assert cache.get("k") == ({"revision": 2}, "stale", int(cache.TTL_S) + 1)
    client.rejected_prefix = ""
    cache.set("another", {"revision": 4})
    assert cache.stats()["redis_error"] == "RuntimeError"
    cache.set("k", {"revision": 3})
    assert "redis_error" not in cache.stats()
    assert cache.get("k") == ({"revision": 3}, "fresh", 3)
    client.stored.clear()
    assert cache.get("k") == (None, "miss", None)


def test_redis_miss_preserves_memory_expiry_after_write_denial(monkeypatch):
    class ReadOnly:
        def get(self, key):
            return None

        def setex(self, key, ttl, value):
            raise RuntimeError("read only")

    monkeypatch.setattr(cache, "REDIS_URL", "redis://fixture")
    monkeypatch.setattr(cache, "_REDIS_CLIENT", ReadOnly())
    monkeypatch.setattr(cache, "_CACHE", {})
    monkeypatch.setattr(cache, "_REDIS_ERROR", None)
    monkeypatch.setattr(cache, "monotonic", lambda: 10.0)
    cache.set("k", {"temp": 31})
    assert cache.stats()["redis_error"] == "RuntimeError"
    assert cache.get("k") == ({"temp": 31}, "fresh", 0)
    age = int(cache.STALE_TTL_S) + 1
    monkeypatch.setattr(cache, "monotonic", lambda: 10.0 + age)
    assert cache.get("k") == (None, "expired", age)
    assert cache.get("k") == (None, "miss", None)


def test_expired_local_fallback_does_not_hide_another_workers_fresh_redis_value(monkeypatch):
    class RecoveredRedis:
        def get(self, key):
            return '{"value":{"revision":2}}'

        def ttl(self, key):
            return int(cache.TTL_S) - 4

    monkeypatch.setattr(cache, "REDIS_URL", "redis://fixture")
    monkeypatch.setattr(cache, "_REDIS_CLIENT", RecoveredRedis())
    monkeypatch.setattr(cache, "_CACHE", {"k": (0.0, {"revision": 1})})
    monkeypatch.setattr(cache, "monotonic", lambda: cache.STALE_TTL_S + 1)
    assert cache.get("k") == ({"revision": 2}, "fresh", 4)
    assert "k" not in cache._CACHE


def test_required_redis_readiness_checks_live_client_and_recovers(monkeypatch):
    from unittest.mock import Mock

    async def ok_probe():
        return {"ok": True}

    monkeypatch.setattr(main, "readiness_probe", ok_probe)
    monkeypatch.setenv("WEATHER_REDIS_REQUIRED", "true")
    client = Mock()
    client.ping.side_effect = [True, RuntimeError("sensitive"), True]
    client.setex.return_value = True
    client.get.return_value = b"ok"
    client.ttl.return_value = 15
    monkeypatch.setattr(cache, "REDIS_URL", "redis://private")
    monkeypatch.setattr(cache, "_REDIS_CLIENT", client)
    monkeypatch.setattr(cache, "_REDIS_ERROR", None)
    with TestClient(main.app) as api:
        assert api.get("/readyz").json()["status"] == "ready"
        body = api.get("/readyz").json()
        assert body["status"] == "degraded"
        assert body["cache"]["redis_error"] == "RuntimeError"
        assert "sensitive" not in str(body)
        assert api.get("/readyz").json()["status"] == "ready"
        monkeypatch.setattr(cache, "REDIS_URL", None)
        assert api.get("/readyz").json()["status"] == "degraded"


def test_probe_recovers_after_failed_read_but_requires_working_redis_acl(monkeypatch):
    from unittest.mock import Mock

    client = Mock()
    client.ping.return_value = True
    client.get.return_value = b"ok"
    client.ttl.return_value = 14
    client.setex.side_effect = [PermissionError("redacted"), True, True]
    monkeypatch.setattr(cache, "REDIS_URL", "redis://private")
    monkeypatch.setattr(cache, "_REDIS_CLIENT", client)
    monkeypatch.setattr(cache, "_REDIS_ERROR", "ConnectionError")
    assert cache.probe()["redis_error"] == "PermissionError"
    assert "redis_error" not in cache.probe()
    assert "redis_error" not in cache.stats()


def test_helm_readiness_keeps_a_replica_that_can_serve_while_open_meteo_is_down(monkeypatch):
    """Open-Meteo fails for every replica at once. A 503 then leaves no replica to serve the
    forecasts already cached. The body still says degraded."""
    from unittest.mock import Mock

    async def down():
        return {"ok": False, "error": "timeout"}

    monkeypatch.setattr(main, "readiness_probe", down)
    monkeypatch.setenv("WEATHER_REDIS_REQUIRED", "1")
    monkeypatch.setenv("WEATHER_READYZ_STRICT_HTTP", "1")
    client = Mock()
    client.ping.return_value = client.setex.return_value = True
    client.get.return_value = b"ok"
    client.ttl.return_value = 14
    monkeypatch.setattr(cache, "REDIS_URL", "redis://private")
    monkeypatch.setattr(cache, "_REDIS_CLIENT", client)
    monkeypatch.setattr(cache, "_REDIS_ERROR", None)
    with TestClient(main.app) as api:
        served = api.get("/readyz")
        assert (served.status_code, served.json()["status"]) == (200, "degraded")
        client.setex.side_effect = ConnectionError("gone")
        assert api.get("/readyz").status_code == 503


def test_helm_readiness_rejects_ping_only_and_partial_acl_from_cold_start(monkeypatch):
    from unittest.mock import Mock

    async def ok_probe():
        return {"ok": True}

    monkeypatch.setattr(main, "readiness_probe", ok_probe)
    monkeypatch.setenv("WEATHER_REDIS_REQUIRED", "1")
    monkeypatch.setenv("WEATHER_READYZ_STRICT_HTTP", "1")
    monkeypatch.setattr(cache, "REDIS_URL", "redis://private")
    monkeypatch.setattr(cache, "_REDIS_ERROR", None)
    client = Mock()
    monkeypatch.setattr(cache, "_REDIS_CLIENT", client)
    client.ping.return_value = True
    client.get.return_value = b"ok"
    client.ttl.return_value = 14
    client.setex.side_effect = PermissionError("secret details")
    with TestClient(main.app) as api:
        denied = api.get("/readyz")
        assert denied.status_code == 503
        assert denied.json()["status"] == "degraded"
        assert denied.json()["cache"]["redis_error"] == "PermissionError"
        assert "secret details" not in denied.text
        client.setex.side_effect = None
        client.setex.return_value = True
        client.get.side_effect = lambda key: b"ok" if ":fresh:" in key else None
        assert api.get("/readyz").status_code == 503
        client.get.side_effect = None
        client.ttl.return_value = -1
        assert api.get("/readyz").status_code == 503
        client.ttl.return_value = 14
        assert api.get("/readyz").status_code == 200
        assert api.get("/healthz").status_code == 200


def test_readyz_identifies_its_own_image_and_rejects_another_service(monkeypatch, tmp_path):
    import json
    from functools import partial

    from shared import runtime_identity

    async def probe():
        return {"ok": True, "provider": "open-meteo", "time": "2026-07-09T12:00"}

    monkeypatch.setattr(main, "readiness_probe", probe)
    client = TestClient(main.app)
    metadata = tmp_path / "build.json"
    stamp = {"service": "weather-service", "git_sha": "a" * 40, "build_id": "qualification-12"}
    metadata.write_text(json.dumps(stamp), encoding="utf-8")
    load = runtime_identity.load_build_identity
    monkeypatch.setattr(
        runtime_identity, "load_build_identity", partial(load, metadata_path=metadata)
    )
    identity = client.get("/readyz").json()["runtime_identity"]
    assert identity["metadata_source"] == "immutable-image-file"
    assert {key: identity[key] for key in stamp} == stamp

    foreign = tmp_path / "foreign.json"
    foreign.write_text(json.dumps({**stamp, "service": "other"}), encoding="utf-8")
    monkeypatch.setattr(
        runtime_identity, "load_build_identity", partial(load, metadata_path=foreign)
    )
    assert client.get("/readyz").json()["runtime_identity"] is None
