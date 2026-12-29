from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chill_accumulation import compute_chill_accumulation  # noqa: E402
from lodging_risk import compute_lodging_risk  # noqa: E402
from pollination_risk import compute_pollination_risk  # noqa: E402

pytestmark = pytest.mark.unit


# ── lodging ──
def test_lodging_unknown_crop_fails_closed():
    out = compute_lodging_risk(crop="unicorn", stage="heading", max_wind_gust_mps=25)
    assert out["status"] == "insufficient_context"
    assert out["risk"] is None and out["evidence_role"] == "supporting"


def test_lodging_no_wind_fails_closed():
    out = compute_lodging_risk(crop="wheat", stage="grain_filling", max_wind_gust_mps=None)
    assert out["status"] == "insufficient_context"
    assert "no_wind_forecast" in out["limiting_factors"]


def test_lodging_high_gust_susceptible_stage_is_high():
    out = compute_lodging_risk(
        crop="barley", stage="grain_filling", max_wind_gust_mps=22.0, forecast_rain_mm=25.0
    )
    assert out["status"] == "ok"
    assert out["risk"] == "high"
    assert out["wet_soil"] is True
    assert "wet_soil_weak_anchorage" in out["limiting_factors"]


def test_lodging_low_wind_short_crop_is_low_or_none():
    out = compute_lodging_risk(crop="sorghum", stage="vegetative", max_wind_gust_mps=9.0)
    assert out["risk"] in {"none", "low"}


# ── pollination ──
def test_pollination_outside_flowering_is_not_applicable():
    out = compute_pollination_risk(crop="maize", stage="vegetative", day_max_c=40, night_min_c=5)
    assert out["status"] == "not_applicable"  # صدق: لا خطر على تلقيح غير جارٍ
    assert out["risk"] is None


def test_pollination_unknown_crop_fails_closed():
    out = compute_pollination_risk(crop="unicorn", stage="flowering", day_max_c=40, night_min_c=5)
    assert out["status"] == "insufficient_context"


def test_pollination_heat_during_silking_is_high():
    out = compute_pollination_risk(crop="maize", stage="silking", day_max_c=42.0, night_min_c=20.0)
    assert out["status"] == "ok"
    assert out["risk"] == "high"
    assert "pollen_sterility_heat" in out["limiting_factors"]


def test_pollination_frost_forces_high():
    out = compute_pollination_risk(crop="almond", stage="bloom", day_max_c=12.0, night_min_c=-2.0)
    assert out["risk"] == "high"
    assert "frost_flower_kill" in out["limiting_factors"]


# ── chill ──
def test_chill_non_perennial_is_not_applicable():
    out = compute_chill_accumulation(crop="wheat", hourly_temp_c=[5] * 100)
    assert out["status"] == "not_applicable"


def test_chill_no_series_fails_closed():
    out = compute_chill_accumulation(crop="almond", hourly_temp_c=[])
    assert out["status"] == "insufficient_context"


def test_chill_counts_hours_and_utah_units_and_pct():
    # 400 ساعة عند 5°م: كلّها ضمن نطاق التبريد (0..7.2) وUtah=1 لكلٍّ.
    out = compute_chill_accumulation(crop="almond", **_chill_window([5.0] * 400 + [14] * 8))
    assert out["status"] == "ok"
    assert out["chilling_hours"] == 400
    assert out["utah_chill_units"] == 400.0
    assert out["requirement_hours"] == 300.0
    assert out["requirement_met"] is True  # 400 >= 300
    assert out["requirement_met_pct"] == 100.0  # مقصوص عند 100


def test_chill_dynamic_model_declared_not_faked():
    out = compute_chill_accumulation(crop="grape", **_chill_window([4.0] * 48))
    assert out["provenance"]["dynamic_model"] == "not_implemented"  # صدق


def test_chill_warm_hours_do_not_accumulate():
    out = compute_chill_accumulation(crop="apple", **_chill_window([25.0] * 120))
    assert out["chilling_hours"] == 0
    assert out["utah_chill_units"] == 0.0  # لا رصيد سالب مُبلَّغ


@pytest.mark.parametrize("stage", [None, "", "unknown", "not-a-stage"])
def test_pollination_unknown_stage_is_not_outside_flowering(stage):
    out = compute_pollination_risk(crop="maize", stage=stage, day_max_c=38, night_min_c=10)
    assert out["status"] == "insufficient_context"
    assert out["risk"] is None and "unknown_stage" in out["limiting_factors"]


def _chill_window(temps):
    from datetime import datetime, timedelta

    start = datetime(2024, 1, 1)
    return {
        "hourly_temp_c": temps,
        "hourly_time": [
            (start + timedelta(hours=i)).isoformat(timespec="minutes") for i in range(len(temps))
        ],
        "start_date": "2024-01-01",
        "end_date": (start + timedelta(hours=len(temps) - 1)).date().isoformat(),
    }


@pytest.mark.parametrize(
    "defect", ["missing", "duplicate", "shift", "invalid", "nan", "inf", "partial"]
)
def test_chill_rejects_bad_coverage_or_temperature(defect):
    data = _chill_window([5.0] * 168)
    if defect == "missing":
        data["hourly_time"].pop()
    if defect == "duplicate":
        data["hourly_time"][2] = data["hourly_time"][1]
    if defect == "shift":
        data["hourly_time"][0] = "2024-01-01T00:30"
    if defect == "invalid":
        data["hourly_temp_c"][2] = None
    if defect in ("nan", "inf"):
        data["hourly_temp_c"][3] = float(defect)
    if defect == "partial":
        data["end_date"] = "2024-01-08"
    out = compute_chill_accumulation(crop="grape", **data)
    assert out["status"] == "insufficient_context"
    assert out.get("requirement_met") is None


def test_raw_hourly_values_without_dates_cannot_certify_chill():
    out = compute_chill_accumulation(crop="grape", hourly_temp_c=[5.0] * 168)
    assert out["status"] == "insufficient_context"
    assert out.get("requirement_met") is None


def test_grape_hourly_reference_and_inclusive_window():
    out = compute_chill_accumulation(crop="grape", **_chill_window([5] * 120))
    assert out["hours_analyzed"] == out["expected_hours"] == 120
    assert out["requirement_hours"] == 150
    assert out["requirement_met"] is False
    assert out["provenance"]["threshold_set"] == "chill_requirements_v1_uncalibrated"
    assert out["provenance"]["time_basis"] == "UTC"
    assert out["provenance"]["scope"] == "requested_window_only"


@pytest.mark.asyncio
async def test_weather_route_checks_archive_times_and_window_before_using_cache(monkeypatch):
    import open_meteo
    import weather_runtime as runtime
    from fastapi import HTTPException

    data = _chill_window([5.0] * 24)
    calls = []

    async def archive(url, params):
        calls.append(params)
        return {"hourly": {"temperature_2m": data["hourly_temp_c"], "time": data["hourly_time"]}}

    monkeypatch.setattr(open_meteo, "_fetch_json", archive)
    monkeypatch.setattr(runtime, "cache_get", lambda key: (None, "missing", None))
    monkeypatch.setattr(runtime, "cache_set", lambda key, value: None)
    for end in ("2024-02-31", "2023-12-31", "2025-01-01"):
        with pytest.raises(HTTPException) as error:
            await runtime.chill_accumulation(15, 44, "grape", "2024-01-01", end)
        assert error.value.status_code == 422
    assert calls == []
    result = await runtime.chill_accumulation(15, 44, "grape", "2024-01-01", "2024-01-01")
    assert result["chilling_hours"] == 24 and result["requirement_met"] is False
    assert calls[0]["timezone"] == "GMT"
    data["hourly_time"].pop()
    result = await runtime.chill_accumulation(15, 44, "grape", "2024-01-01", "2024-01-01")
    assert result["status"] == "insufficient_context"


@pytest.mark.asyncio
async def test_weather_route_does_not_need_a_forecast_to_identify_missing_stage(monkeypatch):
    import weather_runtime as runtime

    monkeypatch.setattr(runtime, "cache_get", lambda key: pytest.fail("unexpected forecast lookup"))
    result = await runtime.pollination_risk(15, 44, "grape", None, 3)
    assert result["status"] == "insufficient_context" and result["risk"] is None


def test_chill_counts_up_to_the_last_hour_the_archive_has_published():
    """The archive answers its last days with null. That delay must not erase the season."""
    data = _chill_window([5.0] * 20 * 24)
    for i in range(15 * 24, 20 * 24):
        data["hourly_temp_c"][i] = None
    out = compute_chill_accumulation(crop="almond", **data)
    assert out["status"] == "ok" and out["chilling_hours"] == out["hours_analyzed"] == 360
    assert out["requirement_met"] is True and out["coverage_fraction"] == 0.75
    assert out["covered_until"] == "2024-01-15T23:00" and "لا يتضمن الأرشيف" in out["note_ar"]

    full = compute_chill_accumulation(crop="almond", **_chill_window([5.0] * 48))
    assert full["covered_until"] == "2024-01-02T23:00" and "لا يتضمن الأرشيف" not in full["note_ar"]


@pytest.mark.parametrize("missing", [range(100, 101), range(13 * 24 - 1, 20 * 24), range(20 * 24)])
def test_chill_gap_that_is_not_the_archive_delay_is_refused(missing):
    data = _chill_window([5.0] * 20 * 24)
    for i in missing:
        data["hourly_temp_c"][i] = None
    assert compute_chill_accumulation(crop="almond", **data)["status"] == "insufficient_context"


def test_chill_accepts_exactly_seven_unpublished_days():
    data = _chill_window([5.0] * 20 * 24)
    for i in range(13 * 24, 20 * 24):
        data["hourly_temp_c"][i] = None
    assert compute_chill_accumulation(crop="almond", **data)["status"] == "ok"
