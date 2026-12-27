from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from shared.agronomy.sowing_depth_trial import SeedPlacement, TrialPlot, summarize_trial

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 27, tzinfo=UTC)
PLAN = TrialPlot("t", "f", "s", "p", "wheat", 30, NOW - timedelta(days=1), "protocol")
SAMPLE = SeedPlacement(
    "t",
    "f",
    "s",
    "p",
    "one",
    20,
    NOW,
    "independent_excavation",
    "finished_mineral_soil_surface",
    "observer",
    "cal",
    "photo-one",
)


def test_no_measurement_never_replaced_by_plan():
    result = summarize_trial(PLAN, [], as_of=NOW)
    assert result["sample_count"] == 0
    assert result["actual_median_mm"] is None
    assert result["mean_absolute_error_mm"] is None
    assert result["evidence_status"] == "not_measured"
    assert result["operational_eligible"] is False


def test_descriptive_error_not_acceptance():
    result = summarize_trial(
        PLAN,
        [SAMPLE, replace(SAMPLE, sample_id="two", evidence_ref="photo-two", actual_depth_mm=35)],
        as_of=NOW,
    )
    assert result["actual_median_mm"] == 27.5
    assert result["mean_absolute_error_mm"] == 7.5
    assert result["evidence_status"] == "unverified_records"
    assert result["operational_eligible"] is False


@pytest.mark.parametrize("key", ["tenant_id", "field_id", "season_id", "plot_id"])
def test_scope(key):
    with pytest.raises(ValueError):
        summarize_trial(PLAN, [replace(SAMPLE, **{key: "another"})], as_of=NOW)


@pytest.mark.parametrize(
    "change",
    [
        {"method": "machine_command"},
        {"surface_reference": "unknown"},
        {"calibration_ref": ""},
        {"evidence_ref": ""},
        {"actual_depth_mm": True},
        {"actual_depth_mm": float("nan")},
        {"actual_depth_mm": float("inf")},
        {"actual_depth_mm": -1},
        {"actual_depth_mm": 301},
        {"measured_at": NOW.replace(tzinfo=None)},
    ],
)
def test_bad_input(change):
    with pytest.raises(ValueError):
        replace(SAMPLE, **change)


def test_duplicate_and_chronology():
    for samples in [
        [SAMPLE, SAMPLE],
        [SAMPLE, replace(SAMPLE, sample_id="another")],
        [replace(SAMPLE, measured_at=NOW + timedelta(seconds=1))],
        [replace(SAMPLE, measured_at=PLAN.planned_at - timedelta(seconds=1))],
    ]:
        with pytest.raises(ValueError):
            summarize_trial(PLAN, samples, as_of=NOW)
