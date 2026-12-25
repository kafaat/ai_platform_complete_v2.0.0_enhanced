"""Regression: daily water KPI consumes the owner's rain provenance and full period."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))
from api.water_efficiency import compute_water_efficiency  # noqa: E402

pytestmark = pytest.mark.unit


def _day(day, **changes):
    return {
        "ledger_date": day,
        "etc_mm": 5,
        "rain_mm": 0,
        "irrigation_mm": 5,
        "rain_source": "reanalysis",
        "decision": "auto:daily_balance",
        **changes,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"rain_source": "forecast"},
        {"rain_source": "forecast", "rain_mm": 3},
        {"rain_source": None},
        {"rain_source": "unknown"},
        {
            "rain_source": None,
            "decision": None,
            "created_by": "water-balance-auto",
            "irrigation_reported_by": "fixture-reporter",
        },
        {"rain_mm": None},
        {"rain_mm": -1},
        {"decision": "auto:precipitation_assumed_zero"},
    ],
)
def test_rain_unavailable_does_not_invent_supply(changes):
    result = compute_water_efficiency([_day("2026-11-01"), _day("2026-11-02", **changes)])
    assert result["status"] == "needs_data"
    assert result["irrigation_mm_total"] == 10  # independent, complete observation
    for key in (
        "effective_rain_mm_total",
        "supplied_mm_total",
        "water_use_efficiency",
        "demand_met_pct",
        "over_application_mm",
    ):
        assert result[key] is None


@pytest.mark.parametrize("source", ["reanalysis", "observed", "station_observed", "field_measured"])
def test_known_rain_sources_are_usable_as_uncalibrated_balance(source):
    result = compute_water_efficiency([_day("2026-11-01", rain_source=source, rain_mm=2)])
    assert result["status"] == "ok"
    assert result["supplied_mm_total"] == 7
    assert result["calibrated"] is False
    if source in ("reanalysis", "observed"):
        assert "إعادة التحليل" in result["note_ar"]


@pytest.mark.parametrize("note", ["daily_balance", "precipitation_assumed_zero"])
def test_rain_a_person_stated_on_the_workers_day_is_recorded_rain(note):
    day = {"rain_source": None, "rain_mm": 2, "decision": f"auto:{note}"}
    day["created_by"] = "water-balance-auto"
    unknown = compute_water_efficiency([_day("2026-11-01", **day)])
    assert (unknown["status"], unknown["effective_rain_mm_total"]) == ("needs_data", None)
    for kept in ({"stated_at": "2026-11-01T09:00:00Z"}, '{"stated_at": "2026-11-01T09:00:00Z"}'):
        stated = compute_water_efficiency([_day("2026-11-01", **day, rain_provenance=kept)])
        assert (stated["status"], stated["effective_rain_mm_total"]) == ("ok", 2)


def test_explicit_manual_zero_rain_is_not_a_forecast():
    result = compute_water_efficiency([_day("2026-11-01", rain_source=None, decision=None)])
    assert result["status"] == "ok"
    assert result["effective_rain_mm_total"] == 0


@pytest.mark.parametrize(
    "entries",
    [
        [],
        [_day("2026-11-01"), _day("2026-11-03")],
        [_day("2026-11-01"), _day("2026-11-01")],
        [_day("2026-11-01"), _day("2026-11-02", etc_mm=None)],
        [_day("2026-11-01"), _day("bad-date")],
    ],
)
def test_incomplete_period_not_used_for_costing(entries):
    result = compute_water_efficiency(entries)
    assert result["status"] == "needs_data"
    assert result["water_use_efficiency"] is None
    assert result["irrigation_mm_total"] is None
    assert result["etc_mm_total"] is None
    assert result["supplied_mm_total"] is None


@pytest.mark.parametrize("bounds", [{"date_from": "2026-10-31"}, {"date_to": "2026-11-02"}])
def test_explicit_period_boundary_is_not_silently_truncated(bounds):
    result = compute_water_efficiency([_day("2026-11-01")], **bounds)
    assert result["status"] == "needs_data"
    assert result["irrigation_mm_total"] is None


def test_zero_demand_day_still_counts_delivered_water():
    result = compute_water_efficiency([_day("2026-11-01"), _day("2026-11-02", etc_mm=0)])
    assert result["status"] == "ok"
    assert result["etc_mm_total"] == 5
    assert result["irrigation_mm_total"] == 10
    assert result["over_application_mm"] == 5
