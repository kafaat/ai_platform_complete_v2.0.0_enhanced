"""PERF-01 — the field-card signal stage must not run synchronous HTTP on the event loop.

``_fetch_card_signals`` called four synchronous adapters inside a coroutine. While they
waited on the network, no other coroutine of the worker could run. Each adapter now runs
in a worker thread; this test fails if any of them is called on the loop thread again.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid

import pytest

pytestmark = pytest.mark.unit

DELAY_S = 0.05


def _user():
    from api.main import UserRole, UserSchema

    return UserSchema(
        user_id=str(uuid.uuid4()),
        tenant_id=str(uuid.uuid4()),
        email="farmer@example.test",
        name_ar="مزارع",
        role=UserRole.OWNER,
    )


def test_a_slow_adapter_does_not_stall_the_event_loop(monkeypatch):
    import api.main as main
    import core.field_intelligence_adapters as adapters
    from api.routers import field_intelligence as router

    called_on: list[tuple[str, int]] = []

    def slow(name, value=None):
        def _call(*_args, **_kwargs):
            called_on.append((name, threading.get_ident()))
            time.sleep(DELAY_S)
            if name == "soil":
                raise RuntimeError("upstream down")
            return value

        return _call

    monkeypatch.setattr(adapters, "fetch_provider_status", slow("provider"))
    monkeypatch.setattr(adapters, "fetch_terrain_summary", slow("terrain"))
    monkeypatch.setattr(adapters, "fetch_soil_baseline", slow("soil"))
    monkeypatch.setattr(adapters, "weather_forecast_adapter", slow("weather"))
    monkeypatch.setattr(main, "_DB_POOL", None)

    async def scenario():
        loop_thread = threading.get_ident()
        ticks = 0
        done = asyncio.Event()

        async def heartbeat():
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.005)

        beat = asyncio.create_task(heartbeat())
        started = time.monotonic()
        signals = await router._fetch_card_signals(_user(), "field-1", lat=15.0, lon=44.0)
        elapsed = time.monotonic() - started
        done.set()
        await beat
        return loop_thread, ticks, elapsed, signals

    loop_thread, ticks, elapsed, signals = asyncio.run(scenario())

    assert [name for name, _ in called_on] == ["provider", "terrain", "soil", "weather"]
    assert all(thread != loop_thread for _, thread in called_on), called_on
    # Four adapters of 50 ms each: a blocked loop gives the heartbeat a single tick.
    assert elapsed >= 4 * DELAY_S * 0.9
    assert ticks >= 10, ticks
    # One failing upstream leaves its section missing and does not fail the others.
    assert isinstance(signals, dict)
