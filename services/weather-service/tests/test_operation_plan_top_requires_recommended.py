"""G1 — the operation plan offers no top recommendation when no window is recommended.

`operation_plan` computes a per-operation `recommended` flag, but `top_recommendation` used to
be the highest-ranked item whatever that flag said. A consumer that saves "the top
recommendation" (the platform's task/recommendation save paths) then saved a window the plan
itself did not recommend. These tests use the existing `recommended` flag only; they add no
threshold of their own.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

main = importlib.import_module("main")
cache = importlib.import_module("cache")

pytestmark = pytest.mark.unit


def _sample(**overrides):
    base = {
        "location": {"lat": 15.0, "lon": 44.0},
        "temperature_c": 24.0,
        "humidity_pct": 55.0,
        "wind_speed_10m_kmh": 9.0,
        "wind_gusts_10m_kmh": 12.0,
        "precipitation_mm": 0.0,
        "cloud_cover_pct": 20,
        "et0_mm": 4.2,
        "vpd_kpa": 1.4,
        "soil_temperature_6cm_c": 21.0,
        "soil_moisture_1_to_3cm_m3m3": 0.22,
        "surface_pressure_hpa": 890,
        "time": "2026-07-08T12:00",
        "source": "open-meteo",
    }
    base.update(overrides)
    return base


def _plan(monkeypatch, sample, operations):
    cache._CACHE.clear()

    async def tile(lat, lon, time_key="now", model="best_match"):
        return sample

    monkeypatch.setattr(main, "fetch_tile_sample", tile)
    client = TestClient(main.app)
    return client.get(
        f"/v1/weather/operation-plan?lat=15&lon=44&operations={operations}&hours=0,3"
    ).json()


def test_no_top_recommendation_when_no_window_is_recommended(monkeypatch):
    # Spraying with the wind input missing fails closed (insufficient_data, score 0), so the
    # plan's own flag says "not recommended" for every frame.
    sample = _sample()
    sample.pop("wind_speed_10m_kmh")
    sample.pop("wind_gusts_10m_kmh")
    plan = _plan(monkeypatch, sample, "spraying")
    assert plan["operations"], plan
    assert all(item["recommended"] is False for item in plan["operations"])
    assert plan["recommended_now"] == []
    assert plan["top_recommendation"] is None


def test_top_recommendation_is_a_recommended_item_when_one_exists(monkeypatch):
    plan = _plan(monkeypatch, _sample(), "spraying,harvesting")
    recommended = [item for item in plan["operations"] if item["recommended"]]
    assert recommended, plan
    assert plan["top_recommendation"] is not None
    assert plan["top_recommendation"]["recommended"] is True
    assert plan["top_recommendation"]["operation"] == recommended[0]["operation"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"wind_gusts_10m_kmh": None},
        {"humidity_pct": False},
        {"humidity_pct": 101},
        {"temperature_c": "22"},
        {"precipitation_mm": -1},
        {"wind_speed_10m_kmh": -1},
        {"wind_speed_10m_kmh": 20},
        {"wind_gusts_10m_kmh": 30},
        {"precipitation_mm": 5},
        {"temperature_c": 38},
        {"humidity_pct": 86},
        {"humidity_pct": 90},
    ],
)
def test_single_spray_blocker_overrides_quality_score(monkeypatch, overrides):
    plan = _plan(monkeypatch, _sample(**overrides), "spraying")
    assert plan["top_recommendation"] is None
    assert not plan["recommended_now"]
    (item,) = plan["operations"]
    assert not item["best"]["operation"]["safe"]
    assert item["best"]["operation"]["suitability"] in {"unsafe", "insufficient_data"}
    assert "مناسبة" not in item["advice_ar"]


def test_missing_hourly_gust_is_not_replaced_with_wind(monkeypatch):
    from open_meteo import normalize_tile_sample

    payload = {
        "current": {"time": "2026-07-08T12:00"},
        "hourly": {
            "time": ["2026-07-08T13:00"],
            "wind_speed_10m": [9],
            "precipitation": [0],
            "temperature_2m": [25],
            "relative_humidity_2m": [55],
        },
    }
    sample = normalize_tile_sample(payload, lat=15, lon=44, time_key="+1h", model="best_match")
    assert sample["wind_speed_10m_kmh"] == 9
    assert sample["wind_gusts_10m_kmh"] is None
    plan = _plan(monkeypatch, sample, "spraying")
    assert plan["operations"][0]["best"]["operation"]["missing_inputs"] == ["gust"]
    assert plan["top_recommendation"] is None


def test_stale_spray_frame_loses_to_fresh_lower_score():
    runtime = importlib.import_module("weather_runtime")
    stale = {"time": "now", "sample": _sample(), "cache_state": "stale_fallback"}
    fresh = {"time": "+3h", "sample": _sample(temperature_c=27), "cache_state": "fresh"}
    result = runtime._operation_window_result(15, 44, "spraying", "best_match", [stale, fresh], [])
    assert result["partial"]
    assert "frame_stale" in result["frames"][0]["operation"]["limiting_factors"]
    assert not result["frames"][0]["operation"]["safe"]
    assert result["frames"][0]["operation"]["suitability"] == "unsafe"
    assert result["best"]["time"] == "+3h"
    assert result["best"]["operation"]["safe"]


@pytest.mark.asyncio
async def test_stale_spray_tile_exposes_no_positive_value(monkeypatch):
    from unittest.mock import AsyncMock

    runtime = importlib.import_module("weather_runtime")
    stale = {"sample": _sample(), "cache_state": "stale_fallback"}
    monkeypatch.setattr(runtime, "tile_data", AsyncMock(return_value=stale))
    tile = await runtime.operation_tile_data(1, 0, 0)
    assert tile["value"] == 0
    assert tile["operation"]["suitability"] == "unsafe"
    assert "frame_stale" in tile["operation"]["limiting_factors"]


@pytest.mark.parametrize("key", ["wind_speed_10m", "wind_gusts_10m"])
@pytest.mark.parametrize(
    ("reading", "allowed"),
    [
        (None, True),
        (0, True),
        ("40", False),
        ("missing", False),
        (False, False),
        (float("inf"), False),
    ],
)
@pytest.mark.asyncio
async def test_current_wind_is_not_replaced_when_invalid(monkeypatch, key, reading, allowed):
    import weather_runtime as runtime
    from open_meteo import normalize_tile_sample

    calm = dict(
        temperature_2m=23,
        relative_humidity_2m=50,
        wind_speed_10m=8,
        wind_gusts_10m=12,
        wind_direction_10m=20,
        precipitation=0,
    )
    hourly = {field: [value, value] for field, value in calm.items()}
    hourly["time"] = ["2026-07-08T23:00", "2026-07-09T00:00"]
    raw = {"current": {**calm, "time": "2026-07-08T23:15", key: reading}, "hourly": hourly}

    async def local_sample(lat, lon, time, model, *_):
        sample = normalize_tile_sample(raw, lat=lat, lon=lon, time_key=time, model=model)
        return sample, "fresh", 0, None

    monkeypatch.setattr(runtime, "_cached_sample", local_sample)
    plan = await runtime.operation_plan(15, 44, "spraying", "0,1", "best_match")
    now = plan["operations"][0]["frames"][0]
    assert now["operation"]["safe"] is allowed
    assert (plan["top_recommendation"] is not None) is allowed
    if not allowed:
        assert now["sample"][key + "_kmh"] is None
    hourly["time"].pop()
    plan = await runtime.operation_plan(15, 44, "spraying", "0,1", "best_match")
    assert not plan["operations"][0]["frames"][1]["operation"]["safe"]
    assert plan["top_recommendation"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["calm", "rain", "stale", "nearest", "gap", "later"])
async def test_spray_plan_requires_two_consecutive_safe_hours(monkeypatch, case):
    runtime = importlib.import_module("weather_runtime")

    async def cached(lat, lon, time, *args):
        offset = 0 if time == "now" else int(time[1:-1])
        stamp = f"2026-07-08T{12 + offset}:00" if offset else "2026-07-08T12:15"
        sample = _sample(time=stamp)
        state = "fresh"
        if offset == 1:
            if case in ("rain", "later"):
                sample["precipitation_mm"] = 5
            if case == "stale":
                state = "stale_fallback"
            if case == "nearest":
                sample["time_resolution"] = {
                    "policy": "nearest",
                    "requested_offset_hours": 1,
                    "delta_hours": -1,
                }
            if case == "gap":
                sample["time"] = "2026-07-08T16:00"
        if offset == 2:
            sample["vpd_kpa"] = 4  # Lower scoring start wins over either isolated best hour.
        return sample, state, 0, None

    monkeypatch.setattr(runtime, "_cached_sample", cached)
    hours = "0,1,2,3" if case == "later" else "0,1"
    plan = await runtime.operation_plan(15, 44, "spraying", hours, "best_match")
    (item,) = plan["operations"]
    assert item["frames"][0]["operation"]["safe"]
    if case in ("calm", "later"):
        assert item["recommended"] and plan["top_recommendation"] == item
        assert item["best"]["hour_offset"] == (2 if case == "later" else 0)
    else:
        assert not item["recommended"] and not plan["recommended_now"]
        assert plan["top_recommendation"] is None
        assert "مناسبة" not in item["advice_ar"]
    if case == "nearest":
        assert item["partial"]
        assert "frame_time_unconfirmed" in item["frames"][1]["operation"]["limiting_factors"]


@pytest.mark.asyncio
@pytest.mark.parametrize("time_key", ["+3h", "+03h"])
@pytest.mark.parametrize("case", ["exact", "nearest", "wrong_offset", "shifted"])
async def test_spray_tile_respects_the_hour_requested_from_the_provider(
    monkeypatch, case, time_key
):
    runtime = importlib.import_module("weather_runtime")
    stamp = "2026-07-08T15:00"

    async def cached(lat, lon, time, *args):
        assert time == time_key
        resolution = {
            "requested_offset_hours": 4 if case == "wrong_offset" else 3,
            "target": stamp,
            "resolved": stamp,
            "policy": "nearest" if case == "nearest" else "exact",
            "delta_hours": 1 if case == "shifted" else 0,
        }
        return _sample(time=stamp, time_resolution=resolution), "fresh", 0, None

    monkeypatch.setattr(runtime, "_cached_sample", cached)
    tile = await runtime.operation_tile_data(1, 0, 0, time=time_key)
    assert tile["operation"]["safe"] is (case == "exact")
    if case == "exact":
        assert tile["value"] > 0
    else:
        assert tile["value"] == 0
        assert "frame_time_unconfirmed" in tile["operation"]["limiting_factors"]
