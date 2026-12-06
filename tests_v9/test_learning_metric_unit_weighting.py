"""Article F10: row replication must not reweight independent farm-season metrics."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
sys.path.insert(0, str(PLATFORM))

from api.learning_feedback import evaluate_season_learning  # noqa: E402

pytestmark = pytest.mark.unit
TENANT = "00000000-0000-0000-0000-000000000001"
ARGS = dict(tenant_id=TENANT, field_id="field-1", season_id="season-1", minimum_outcomes=3)


def row(identifier, error, *, farm="farm-1", season="season-1", field="field-1", **extra):
    return {
        "recommendation_id": identifier,
        "predicted_yield_t_ha": 4.0,
        "actual_yield_t_ha": 4.0 + error,
        "matured_within_lag": True,
        "accepted": True,
        "tenant_id": TENANT,
        "farm_id": farm,
        "season_id": season,
        "field_id": field,
        "crop": "wheat",
        **extra,
    }


def test_repeated_outcomes_do_not_give_one_farm_season_more_weight():
    pool = [
        row("b", 0, farm="farm-2", field="field-2"),
        row("c", 0, farm="farm-3", field="field-3"),
    ]
    once = evaluate_season_learning([row("a", 1)], pool, **ARGS)
    repeated = evaluate_season_learning([row(f"a-{i}", 1) for i in range(100)], pool, **ARGS)
    assert once["independent_units"] == repeated["independent_units"] == 3
    assert once["mae_t_ha"] == 0.333333
    assert repeated["mae_t_ha"] == 0.980392  # the compatible row-weighted metric is retained
    assert repeated["metric_weighting"] == "outcome_row"
    assert once["unit_weighted_metrics"]["mae_t_ha"] == 0.333333
    assert repeated["unit_weighted_metrics"]["mae_t_ha"] == 0.333333
    assert repeated["unit_weighted_metrics"]["bias_t_ha"] == 0.333333
    assert repeated["unit_weighted_metrics"]["weighting"] == "equal_farm_season"


def test_absolute_errors_are_averaged_within_units_before_between_units():
    closing = [row("a1", 2), row("a2", -2)]
    pool = [row("b", 1, farm="farm-2", field="field-2")]
    result = evaluate_season_learning(closing, pool, **ARGS)
    metrics = result["unit_weighted_metrics"]
    assert metrics["unit_count"] == 2
    assert metrics["mae_t_ha"] == 1.5  # mean(2, 1), not abs(mean(+2, -2, +1))
    assert metrics["bias_t_ha"] == 0.5
    assert metrics["units"] == [
        {
            "farm_id": "farm-1",
            "season_id": "season-1",
            "outcome_count": 2,
            "mae_t_ha": 2.0,
            "bias_t_ha": 0.0,
        },
        {
            "farm_id": "farm-2",
            "season_id": "season-1",
            "outcome_count": 1,
            "mae_t_ha": 1.0,
            "bias_t_ha": 1.0,
        },
    ]
    assert result["status"] == "blocked"  # reporting the metric does not loosen the evidence gate


def test_other_fields_in_one_farm_season_share_one_weight():
    closing = [row("a", 1)]
    pool = [
        row("a-field2", 3, field="field-9"),
        row("b", 0, farm="farm-2", field="field-2"),
    ]
    result = evaluate_season_learning(closing, pool, **ARGS)
    assert result["unit_weighted_metrics"]["unit_count"] == result["independent_units"] == 2
    assert result["unit_weighted_metrics"]["mae_t_ha"] == 1.0
    assert result["unit_weighted_metrics"]["units"][0]["outcome_count"] == 2


def test_ineligible_or_non_comparable_outcomes_do_not_enter_unit_metrics():
    closing = [row("a", 1), row("early", 10, matured_within_lag=False)]
    pool = [
        row("b", 0, farm="farm-2", field="field-2"),
        row("wrong-tenant", 20, farm="farm-3", field="field-3", tenant_id="other"),
        row("wrong-crop", 20, farm="farm-4", field="field-4", crop="sorghum"),
    ]
    result = evaluate_season_learning(closing, pool, **ARGS)
    assert result["unit_weighted_metrics"]["unit_count"] == 2
    assert result["unit_weighted_metrics"]["mae_t_ha"] == 0.5
    assert result["unit_weighted_metrics"]["bias_t_ha"] == 0.5


def test_empty_evidence_has_no_numeric_error_metric():
    result = evaluate_season_learning([], [], **ARGS)
    metrics = result["unit_weighted_metrics"]
    assert metrics["unit_count"] == 0
    assert metrics["mae_t_ha"] is None and metrics["bias_t_ha"] is None
    assert metrics["units"] == []
    assert result["status"] == "blocked"


def test_unit_metrics_use_the_existing_field_fallback_and_are_order_invariant():
    closing = [row("a", 1, farm=None), row("a2", 3, farm=None)]
    pool = [row("b", -1, farm=None, field="field-2")]
    a = evaluate_season_learning(closing, pool, **ARGS)
    b = evaluate_season_learning(list(reversed(closing)), list(reversed(pool)), **ARGS)
    assert a["unit_weighted_metrics"] == b["unit_weighted_metrics"]
    assert a["unit_weighted_metrics"]["units"][0]["farm_id"] == "field:field-1"
    assert a["unit_weighted_metrics"]["mae_t_ha"] == 1.5
    assert a["unit_weighted_metrics"]["bias_t_ha"] == 0.5
