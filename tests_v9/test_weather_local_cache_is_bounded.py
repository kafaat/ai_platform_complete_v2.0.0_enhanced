"""PERF-07 — the weather service's in-process fallback cache is bounded.

An entry was removed only when its own key was read after expiry. Keys never read again
stayed for the life of the process, so a Redis outage with many distinct locations grew
memory without limit.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PATH = Path(__file__).resolve().parents[1] / "services" / "weather-service" / "cache.py"


@pytest.fixture
def cache(monkeypatch):
    spec = importlib.util.spec_from_file_location("perf07_weather_cache", _PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    clock = {"now": 1000.0}
    monkeypatch.setattr(module, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(module, "REDIS_URL", None)  # Redis unavailable: local fallback only
    monkeypatch.setattr(module, "TTL_S", 600.0)
    monkeypatch.setattr(module, "STALE_TTL_S", 3600.0)
    module.clock = clock
    return module


def test_entries_never_read_again_are_swept_once_past_the_stale_window(cache):
    for i in range(50):
        cache.set(f"k{i}", {"i": i})
    assert len(cache._CACHE) == 50
    cache.clock["now"] += 3601
    cache.set("new", {"v": 1})
    assert list(cache._CACHE) == ["new"]
    assert cache.stats()["local_expired_evictions"] == 50


def test_the_size_bound_evicts_the_oldest_writes_and_keeps_the_newest(cache, monkeypatch):
    monkeypatch.setattr(cache, "LOCAL_MAX_ENTRIES", 3)
    for i in range(5):
        cache.clock["now"] += 1
        cache.set(f"k{i}", {"i": i})
    assert sorted(cache._CACHE) == ["k2", "k3", "k4"]
    stats = cache.stats()
    assert stats["local_entries"] == 3
    assert stats["local_size_evictions"] == 2
    assert cache.get("k4")[:2] == ({"i": 4}, "fresh")
    assert cache.get("k0")[1] == "miss"


def test_fresh_and_stale_entries_survive_the_sweep_with_their_states(cache):
    cache.set("old", {"v": "old"})
    cache.clock["now"] += 1800  # past TTL, inside the stale window
    cache.set("young", {"v": "young"})
    assert cache.get("old")[:2] == ({"v": "old"}, "stale")
    assert cache.get("young")[:2] == ({"v": "young"}, "fresh")
    assert cache.stats()["local_expired_evictions"] == 0
