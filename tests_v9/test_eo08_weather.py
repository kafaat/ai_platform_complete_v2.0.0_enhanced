"""EO08 synthetic replay. No production weather or gauge data."""

import importlib.util
from datetime import date, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

spec = importlib.util.spec_from_file_location(
    "eo08_weather", Path(__file__).resolve().parents[1] / "scripts" / "eo08_weather.py"
)
weather = importlib.util.module_from_spec(spec)
spec.loader.exec_module(weather)


def record(i):
    day = date(2024, 1, 1) + timedelta(days=i)
    members = [
        {
            "location": {"lat": 15, "lon": 44},
            "source": "open-meteo",
            "model": model,
            "timezone": "UTC",
            "days": [{"date": str(day), "precipitation_mm": 4 if i % 2 else 1}],
        }
        for model in ["a", "b"]
    ]
    return {
        "date": str(day),
        "issued_at": f"{day - timedelta(days=1)}T12:00Z",
        "members": members,
        "observation": {
            "date": str(day),
            "timezone": "UTC",
            "station_id": "S1",
            "precipitation_mm": 8 if i % 2 else 2,
            "quality": "verified",
            "available_at": f"{day + timedelta(days=1)}T01:00Z",
        },
    }


@pytest.fixture
def bundle():
    target = record(45)
    del target["observation"]
    return {
        "station_id": "S1",
        "rain_threshold_mm": 6,
        "holdout_from": "2024-02-01T00:00Z",
        "history": [record(i) for i in range(43)],
        "target": target,
    }


def test_replay(bundle):
    result = weather.replay(bundle)
    assert result["train_days"] == 30
    assert result["test_days"] == 11
    assert result["embargoed_days"] == 2
    assert result["rain_scale"] == 2
    assert result["adjusted_scores"] == {"brier": 0, "crps_mm": 0}
    assert result["raw_probability"] == 0
    assert result["rain_shortfall_probability"] == 0
    assert result["status"] == "research_candidate"
    assert not result["dispatch_allowed"]


def test_holdout_cannot_train(bundle):
    for row in bundle["history"][32:]:
        row["observation"]["precipitation_mm"] = 0
    result = weather.replay(bundle)
    assert result["rain_scale"] == 2
    assert result["status"] == "retain_baseline"
    assert result["rain_shortfall_probability"] == 1


def test_scores():
    assert weather._scores([2, 0], 1, 2) == {"brier": 0.25, "crps_mm": 0.5}


@pytest.mark.parametrize("value", [None, -1, float("nan"), True])
def test_bad_rain(bundle, value):
    bundle["target"]["members"][0]["days"][0]["precipitation_mm"] = value
    with pytest.raises(ValueError):
        weather.replay(bundle)


@pytest.mark.parametrize(
    "key,value",
    [
        ("available_at", "2025-01-01T00:00Z"),
        ("available_at", "2024-01-01T00:00Z"),
        ("station_id", "S2"),
        ("quality", "suspect"),
        ("timezone", "Asia/Aden"),
    ],
)
def test_bad_observation(bundle, key, value):
    bundle["history"][0]["observation"][key] = value
    with pytest.raises(ValueError):
        weather.replay(bundle)


def test_duplicate_day(bundle):
    bundle["history"].append(bundle["history"][0])
    with pytest.raises(ValueError):
        weather.replay(bundle)


def test_duplicate_member(bundle):
    bundle["target"]["members"][0]["model"] = "b"
    with pytest.raises(ValueError):
        weather.replay(bundle)


def test_short_window(bundle):
    bundle["history"].pop(0)
    assert weather.replay(bundle)["status"] == "insufficient_history"


def test_mixed_lead(bundle):
    bundle["history"][0]["issued_at"] = "2023-12-31T12:05Z"
    with pytest.raises(ValueError):
        weather.replay(bundle)


def test_location_missing(bundle):
    bundle["target"]["members"][0]["location"] = {}
    with pytest.raises(ValueError):
        weather.replay(bundle)


def test_dry_training(bundle):
    for row in bundle["history"][:30]:
        row["observation"]["precipitation_mm"] = 0
    assert weather.replay(bundle)["status"] == "insufficient_wet_history"
