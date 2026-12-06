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


@pytest.mark.parametrize("decision", [None, "auto:daily_balance", "auto:bootstrap_assumed_field_capacity"])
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
