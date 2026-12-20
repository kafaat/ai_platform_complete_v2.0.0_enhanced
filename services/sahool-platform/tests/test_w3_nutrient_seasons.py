from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from api.canonical_nutrient_ledger import (
    CropNutrientDemand,
    NutrientApplication,
    SoilNutrientEvidence,
)
from api.nutrient_seasons import SeasonEvidence, compare_nutrient_seasons


def season(year, supply):
    start = datetime(year, 1, 1, tzinfo=UTC)
    return SeasonEvidence(
        "tenant",
        "field",
        str(year),
        "wheat",
        "mid",
        start,
        start + timedelta(days=30),
        SoilNutrientEvidence(start, "a" * 64, supply, 1, 1),
        CropNutrientDemand("b" * 64, 100, 10, 10),
        (
            NutrientApplication(
                str(year),
                start + timedelta(days=3),
                "c" * 64,
                True,
                nitrogen_kg_ha=10,
                cost_amount=30,
                currency="YER",
            ),
        ),
    )


A, B = season(2025, 120), season(2026, 20)


def test_separate_budgets_and_replay():
    result = compare_nutrient_seasons([B, A])
    assert result == compare_nutrient_seasons([A, B])
    first, second = result["seasons"]
    assert first["balances"][0]["surplus_kg_ha"] == 30
    assert second["balances"][0]["remaining_requirement_kg_ha"] == 70
    assert second["remaining_change_kg_ha"] == {"N": 70, "P": 0, "K": 0}
    assert second["submitted_operations_cost"] == 30
    revised = compare_nutrient_seasons([A, season(2026, 21)])
    assert revised["comparison_digest"] != result["comparison_digest"]


@pytest.mark.parametrize("soil", [None, replace(B.soil, nitrogen_kg_ha=None)])
def test_unknown_supply_is_not_zero(soil):
    row = compare_nutrient_seasons([A, replace(B, soil=soil)])["seasons"][1]
    assert row["remaining_change_kg_ha"]["N"] is None
    assert row["balances"][0]["remaining_requirement_kg_ha"] is None


def test_stale_n_only():
    row = compare_nutrient_seasons([A, replace(B, as_of=B.start + timedelta(days=60))])["seasons"][
        1
    ]
    assert row["remaining_change_kg_ha"] == {"N": None, "P": 0, "K": 0}


def test_missing_price_is_not_zero():
    extra = replace(B.applications[0], operation_id="other", cost_amount=None)
    row = compare_nutrient_seasons([A, replace(B, applications=(*B.applications, extra))])[
        "seasons"
    ][1]
    assert row["submitted_operations_cost"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": "other"},
        {"field_id": "other"},
        {"season_id": A.season_id},
        {"start": A.as_of},
        {"soil": A.soil},
        {"soil": replace(B.soil, sampled_at=B.as_of + timedelta(seconds=1))},
        {"applications": (replace(B.applications[0], operation_id=A.season_id),)},
        {"applications": (replace(B.applications[0], applied_at=A.as_of),)},
        {"applications": (replace(B.applications[0], verified="false"),)},
    ],
)
def test_refuse_mixed_or_replayed_inputs(change):
    with pytest.raises(ValueError):
        compare_nutrient_seasons([A, replace(B, **change)])
