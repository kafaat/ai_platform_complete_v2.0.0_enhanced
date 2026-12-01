"""Offline weighed-harvest evaluation. Season-close routing is exercised at its worker boundary."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

PLATFORM = Path(__file__).resolve().parents[1] / "services/sahool-platform"
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

from core.harvest_feedback import (  # noqa: E402
    HarvestOutcome,
    RecommendationPrediction,
    evaluate_harvest_feedback,
)


@pytest.mark.parametrize(
    "harvest",
    [
        HarvestOutcome("field-1", "season-1", "state-current", 4.0, 1.0, weighed=False),
        HarvestOutcome("field-1", "season-0", "state-current", 4.0, 1.0),
        HarvestOutcome("field-1", "season-1", "state-stale", 4.0, 1.0),
        HarvestOutcome("field-0", "season-1", "state-current", 4.0, 1.0),
    ],
)
def test_offline_evaluation_rejects_unweighed_or_mismatched_harvest(harvest):
    prediction = RecommendationPrediction("rec-1", "field-1", "season-1", "state-current", 5.0)
    result = evaluate_harvest_feedback([prediction], [harvest])
    assert result.n_pairs == 0
    assert result.rmse is None
    assert result.calibration_ready is False


def test_offline_threshold_applies_to_distinct_pairs_and_replay_preserves_metrics():
    predictions = [
        RecommendationPrediction(f"rec-{i}", f"field-{i}", "season-1", "state-current", 5.0)
        for i in range(30)
    ]
    harvests = [
        HarvestOutcome(f"field-{i}", "season-1", "state-current", 4.0 + i / 10, 1.0)
        for i in range(30)
    ]
    initial = evaluate_harvest_feedback(predictions[:29], harvests[:29])
    replay = evaluate_harvest_feedback(
        [*predictions[:29], predictions[0]], [*harvests[:29], harvests[0]]
    )
    assert initial.n_pairs == 29
    assert initial.calibration_ready is False
    assert replay == initial
    assert evaluate_harvest_feedback(predictions, harvests).calibration_ready is True


def test_conflicting_weighed_outcomes_are_excluded_in_any_order():
    predictions = [
        RecommendationPrediction("r1", "f1", "s", "h", 5),
        RecommendationPrediction("r2", "f2", "s", "h", 4),
    ]
    first = HarvestOutcome("f1", "s", "h", 4, 1)
    other = HarvestOutcome("f1", "s", "h", 7, 1)
    unique = HarvestOutcome("f2", "s", "h", 4, 1)
    expected = evaluate_harvest_feedback(predictions, [unique])
    for conflicting in ([first, other], [other, first], [first, other, first]):
        assert evaluate_harvest_feedback(predictions, [unique, *conflicting]) == expected
