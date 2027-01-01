from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from operations import operation_suitability  # noqa: E402

pytestmark = pytest.mark.unit


def _complete(**over):
    base = {
        "temperature_c": 22.0,
        "humidity_pct": 55.0,
        "wind_speed_10m_kmh": 8.0,
        "wind_gusts_10m_kmh": 12.0,
        "precipitation_mm": 0.0,
    }
    base.update(over)
    return base


def test_missing_wind_makes_spraying_unsafe_not_falsely_safe():
    # المشهد الخطر: عيّنة بلا رياح إطلاقاً — سابقاً كانت رياح=0 ⇒ نافذة «آمنة» زوراً.
    sample = {"temperature_c": 22.0, "humidity_pct": 55.0, "precipitation_mm": 0.0}
    out = operation_suitability(sample, "spraying")
    assert out["status"] == "insufficient_data"
    assert out["safe"] is False
    assert out["suitability"] == "insufficient_data"
    assert "missing_wind" in out["limiting_factors"]


def test_missing_precip_fails_closed_for_spraying():
    sample = {"temperature_c": 22.0, "wind_speed_10m_kmh": 8.0}
    out = operation_suitability(sample, "spraying")
    assert out["status"] == "insufficient_data"
    assert out["safe"] is False
    assert "missing_precip" in out["limiting_factors"]


def test_wind_from_ms_field_is_accepted():
    # الرياح متاحة عبر m/s ⇒ ليست مفقودة (تحويل صحيح).
    sample = _complete(wind_speed_ms=3.0)
    sample.pop("wind_speed_10m_kmh")
    out = operation_suitability(sample, "spraying")
    assert out["status"] == "ok"  # 3 m/s = 10.8 km/h < 18 ⇒ لا عقوبة رياح


def test_high_wind_still_penalized_normally():
    # سلوك قائم غير مُتأثِّر بإصلاح الـfail-closed: رياح عالية تُعاقَب كالمعتاد.
    out = operation_suitability(
        _complete(wind_speed_10m_kmh=40.0, wind_gusts_10m_kmh=52.0), "spraying"
    )
    assert out["status"] == "ok"
    assert "wind_speed_high" in out["limiting_factors"]
    assert out["suitability"] == "unsafe" and not out["safe"]
    assert out["score"] == 0.30  # 1.0 - 0.45 - 0.25 = 0.30


def test_complete_calm_sample_is_safe_ok():
    out = operation_suitability(_complete(), "spraying")
    assert out["status"] == "ok"
    assert out["safe"] is True
    assert out["suitability"] in {"optimal", "acceptable"}


def test_irrigation_only_needs_precip_not_wind():
    # الريّ حرِجه المطر فقط — غياب الرياح لا يُفشِله.
    out = operation_suitability({"temperature_c": 20.0, "precipitation_mm": 0.0}, "irrigation")
    assert out["status"] == "ok"


@pytest.mark.parametrize("reading", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize(
    "field, operation, missing",
    [
        ("precipitation_mm", "irrigation", "missing_precip"),
        ("wind_speed_10m_kmh", "spraying", "missing_wind"),
    ],
)
def test_nonfinite_safety_readings_fail_closed(reading, field, operation, missing):
    out = operation_suitability(_complete(**{field: reading}), operation)
    assert out["status"] == "insufficient_data"
    assert out["safe"] is False
    assert missing in out["limiting_factors"]


@pytest.mark.parametrize("key", ["wind_speed_10m", "wind_gusts_10m"])
@pytest.mark.parametrize("malformed", [False, "0", float("inf"), 10**500])
def test_current_invalid_wind_cannot_become_calm(key, malformed):
    from open_meteo import normalize_current

    current = dict(
        temperature_2m=22,
        relative_humidity_2m=50,
        wind_speed_10m=8,
        wind_gusts_10m=11,
        precipitation=0,
    )
    current[key] = malformed
    sample = normalize_current(current, lat=15, lon=44)
    assert sample[key + "_kmh"] is None
    assert operation_suitability(sample, "spraying")["status"] == "insufficient_data"


@pytest.mark.parametrize("field", ["wind_speed_10m", "wind_gusts_10m"])
@pytest.mark.parametrize("bad", [False, "40", "invalid", float("inf"), 10**400])
def test_invalid_wind_must_not_be_replaced_by_a_calm_hour(field, bad):
    from open_meteo import normalize_tile_sample

    key = f"{field}_kmh"
    metric = "wind_speed_ms" if field == "wind_speed_10m" else "wind_gusts_ms"
    data = {
        "current": {"time": "2026-07-08T12:15", field: bad},
        "hourly": {"time": ["2026-07-08T12:00", "2026-07-08T13:00"], field: [0, bad]},
    }

    def sample(time):
        return normalize_tile_sample(data, lat=15, lon=44, time_key=time, model="best_match")

    for time in ("now", "+1h"):
        got = sample(time)
        assert got[key] is None and got[metric] is None
        assert not operation_suitability(_complete(**{key: got[key]}), "spraying")["safe"]
    data["current"][field] = None
    assert sample("now")[key] == 0
    data["hourly"][field][0] = bad
    assert sample("now")[key] is None
    data["hourly"] = {"time": ["2026-07-08T13:00"], field: [0]}
    assert sample("now")[key] is None
