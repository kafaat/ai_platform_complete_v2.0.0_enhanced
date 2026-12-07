"""Regression: partial irrigation observations must not become period KPIs."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))
from api.water_efficiency import compute_water_efficiency  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "irrigation, decision",
    [
        (None, None),
        (-1, None),
        (float("nan"), None),
        (float("inf"), None),
        (True, None),
        (0, "auto:irrigation_unobserved"),
        (2, "auto:irrigation_volume_untracked"),
        (2, "auto:irrigation_unknown_inherited"),
        (2, "auto:missing_days_irrigation_unobserved"),
        (2, "auto:missing_days_irrigation_volume_untracked"),
    ],
)
def test_partial_irrigation_withholds_period_kpi_and_totals(irrigation, decision):
    rows = [
        {"etc_mm": 5, "rain_mm": 0, "irrigation_mm": 5, "decision": "auto:daily_balance"},
        {"etc_mm": 5, "rain_mm": 0, "irrigation_mm": irrigation, "decision": decision},
    ]
    result = compute_water_efficiency(rows)
    assert result["status"] == "needs_irrigation_data"
    for key in (
        "water_use_efficiency",
        "demand_met_pct",
        "over_application_mm",
        "irrigation_mm_total",
        "supplied_mm_total",
    ):
        assert result[key] is None


@pytest.mark.parametrize(
    "decision", [None, "auto:daily_balance", "auto:bootstrap_assumed_field_capacity"]
)
def test_explicit_zero_is_not_missing_irrigation(decision):
    rows = [
        {"etc_mm": 5, "rain_mm": 0, "irrigation_mm": 5},
        {
            "etc_mm": 5,
            "rain_mm": 0,
            "irrigation_mm": 0,
            "decision": decision,
            "rain_source": "reanalysis",
        },
    ]
    result = compute_water_efficiency(rows)
    assert result["status"] == "ok"
    assert result["irrigation_mm_total"] == 5
    assert result["demand_met_pct"] == 50


def _worker_day(date, **changes):
    return {
        "ledger_date": date,
        "etc_mm": 5,
        "rain_mm": 0,
        "rain_source": "station_observed",
        "irrigation_mm": 5,
        "created_by": "water-balance-auto",
        "decision": "auto:daily_balance",
        **changes,
    }


@pytest.mark.parametrize("decision", [None, "legacy", "auto:", "auto:;;"])
@pytest.mark.parametrize("depth", [0, 7])
def test_undeclared_worker_row_does_not_supply_period_evidence(decision, depth):
    result = compute_water_efficiency(
        [
            _worker_day("2026-11-01"),
            _worker_day("2026-11-02", decision=decision, irrigation_mm=depth),
        ],
        date_from="2026-11-01",
        date_to="2026-11-02",
    )
    assert result["status"] == "needs_irrigation_data"
    for key in (
        "irrigation_mm_total",
        "supplied_mm_total",
        "water_use_efficiency",
        "demand_met_pct",
        "over_application_mm",
    ):
        assert result[key] is None


@pytest.mark.parametrize("depth", [0, 7])
@pytest.mark.parametrize("source", [None, "farm_ledger"])
def test_owner_report_on_worker_row_is_explicit_observation(depth, source):
    result = compute_water_efficiency(
        [
            _worker_day("2026-11-01"),
            _worker_day(
                "2026-11-02",
                decision=None,
                irrigation_mm=depth,
                irrigation_reported_by="fixture-reporter",
                irrigation_source=source,
            ),
        ]
    )
    assert result["status"] == "ok"
    assert result["irrigation_mm_total"] == 5 + depth


def test_manual_and_worker_declared_zero_remain_observations():
    result = compute_water_efficiency(
        [
            _worker_day("2026-11-01"),
            _worker_day("2026-11-02", created_by="fixture-user", decision=None, irrigation_mm=0),
            _worker_day("2026-11-03", irrigation_mm=0),
        ]
    )
    assert result["status"] == "ok"
    assert result["irrigation_mm_total"] == 5


def test_unknown_flag_not_overridden_by_report_before_balance_recompute():
    result = compute_water_efficiency(
        [
            _worker_day("2026-11-01"),
            _worker_day(
                "2026-11-02",
                decision="auto:irrigation_unknown_inherited",
                irrigation_reported_by="fixture-reporter",
            ),
        ]
    )
    assert result["status"] == "needs_irrigation_data"
    assert result["irrigation_mm_total"] is None


def test_worker_row_without_rain_or_irrigation_provenance_withholds_both():
    result = compute_water_efficiency(
        [
            _worker_day("2026-11-01"),
            _worker_day("2026-11-02", decision=None, rain_source=None),
        ]
    )
    assert result["status"] == "needs_irrigation_data"
    assert result["irrigation_mm_total"] is None
    assert result["effective_rain_mm_total"] is None
    assert result["supplied_mm_total"] is None
