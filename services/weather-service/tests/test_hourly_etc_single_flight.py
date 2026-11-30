"""PERF-08 — identical cold hourly-ETc requests share one provider call.

Every concurrent miss on the same key fetched the provider itself before the first fill.
The count measured here is provider calls, not elapsed time.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys

import pytest
from fastapi import HTTPException

SERVICE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SERVICE_DIR not in sys.path:
    sys.path.insert(0, SERVICE_DIR)

import cache  # noqa: E402

rt = importlib.import_module("weather_runtime")

pytestmark = pytest.mark.unit


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(cache, "REDIS_URL", None)
    monkeypatch.setattr(cache, "_CACHE", {})
    monkeypatch.setattr(rt, "_HOURLY_ETC_FLIGHTS", {})
    state = {"calls": [], "gate": None, "fail": False}

    async def fetch(lat, lon, *, horizon_hours, model):
        state["calls"].append((lat, lon, horizon_hours, model))
        if state["gate"] is not None:
            await state["gate"].wait()
        else:
            await asyncio.sleep(0.01)
        if state["fail"]:
            raise RuntimeError("provider down")
        return {"model": model}

    def build(*, provider_payload, daily_kc_by_date, daily_runoff_mm_by_date, model, **_):
        return {
            "status": "verified",
            "model": model,
            "kc": dict(daily_kc_by_date),
            "runoff": dict(daily_runoff_mm_by_date),
        }

    monkeypatch.setattr(rt, "fetch_hourly_fao_et0_precipitation", fetch)
    monkeypatch.setattr(rt, "build_hourly_etc_product", build)
    return state


def _request(**overrides):
    base = {"lat": 15.0, "lon": 44.0, "horizon_hours": 48, "daily_kc_by_date": {"2026-12-01": 1.0}}
    return rt.HourlyEtcRequest(**{**base, **overrides})


def test_twenty_identical_cold_requests_make_one_provider_call_then_warm_makes_none(provider):
    async def scenario():
        results = await asyncio.gather(*(rt.agro_hourly_etc(_request()) for _ in range(20)))
        warm = await rt.agro_hourly_etc(_request())
        return results, warm

    results, warm = asyncio.run(scenario())
    assert len(provider["calls"]) == 1
    assert all(r["status"] == "verified" for r in results)
    assert warm["cache_state"] == "fresh"
    # Callers do not share one mutable dict.
    results[0]["cache_state"] = "mutated"
    assert results[1]["cache_state"] == "refreshed"
    assert rt._HOURLY_ETC_FLIGHTS == {}


@pytest.mark.parametrize(
    "other",
    [
        {"model": "ecmwf_ifs025"},
        {"daily_kc_by_date": {"2026-12-01": 1.15}},
        {"daily_runoff_mm_by_date": {"2026-12-01": 2.0}},
        {"horizon_hours": 72},
        {"lat": 15.5},
    ],
)
def test_requests_differing_in_any_key_input_do_not_share_a_result(provider, other):
    async def scenario():
        return await asyncio.gather(
            rt.agro_hourly_etc(_request()), rt.agro_hourly_etc(_request(**other))
        )

    first, second = asyncio.run(scenario())
    assert len(provider["calls"]) == 2
    if "model" in other:
        assert (first["model"], second["model"]) == ("best_match", "ecmwf_ifs025")
    if "daily_kc_by_date" in other:
        assert first["kc"] != second["kc"]
    if "daily_runoff_mm_by_date" in other:
        assert first["runoff"] != second["runoff"]


def test_a_cancelled_caller_does_not_cancel_the_others(provider):
    async def scenario():
        provider["gate"] = asyncio.Event()
        leaver = asyncio.create_task(rt.agro_hourly_etc(_request()))
        stayer = asyncio.create_task(rt.agro_hourly_etc(_request()))
        await asyncio.sleep(0.01)
        leaver.cancel()
        await asyncio.gather(leaver, return_exceptions=True)
        provider["gate"].set()
        return await stayer

    result = asyncio.run(scenario())
    assert result["status"] == "verified"
    assert len(provider["calls"]) == 1


def test_a_failed_flight_reaches_every_waiter_and_is_not_replayed(provider):
    async def scenario():
        provider["fail"] = True
        failed = await asyncio.gather(
            *(rt.agro_hourly_etc(_request()) for _ in range(5)), return_exceptions=True
        )
        assert rt._HOURLY_ETC_FLIGHTS == {}
        provider["fail"] = False
        return failed, await rt.agro_hourly_etc(_request())

    failed, recovered = asyncio.run(scenario())
    assert all(isinstance(e, HTTPException) and e.status_code == 502 for e in failed)
    assert recovered["status"] == "verified"
    assert len(provider["calls"]) == 2  # one shared failure, one fresh retry


def test_a_request_arriving_while_a_flight_is_being_cancelled_starts_its_own_call():
    """Review R-P04: the slot stayed registered until the cancelled task finished, so a new
    request joined it and received CancelledError although nobody cancelled that request."""
    rt._HOURLY_ETC_FLIGHTS.clear()

    async def scenario():
        started = asyncio.Event()
        cleanup = asyncio.Event()
        calls = []

        async def slow():
            calls.append("first")
            try:
                started.set()
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await cleanup.wait()  # cancellation takes several loop turns to finish
                raise

        async def fresh():
            calls.append("second")
            return "fresh result"

        first = asyncio.create_task(rt._hourly_etc_once("k", slow))
        await started.wait()
        first.cancel()
        await asyncio.sleep(0)  # the only waiter left; the flight is now being cancelled
        second = asyncio.create_task(rt._hourly_etc_once("k", fresh))
        await asyncio.sleep(0.01)
        cleanup.set()
        assert await second == "fresh result"
        with pytest.raises(asyncio.CancelledError):
            await first
        assert calls == ["first", "second"]
        assert rt._HOURLY_ETC_FLIGHTS == {}

    asyncio.run(scenario())
