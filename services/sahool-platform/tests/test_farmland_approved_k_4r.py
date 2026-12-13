"""The field 4R consumer must retain owner K evidence without authorizing a dose."""

from datetime import date

import pytest
from api.nutrient_4r import SoilContext, approved_sample_4r_plan, full_4r_plan

AS_OF = date(2026, 11, 30)


def _row(**overrides):
    return {
        "analyte": "potassium_mg_kg",
        "result_id": "synthetic-k-1",
        "sample_id": "synthetic-sample-1",
        "sampled_on": "2026-11-29",
        "depth_cm_from": 0,
        "depth_cm_to": 20,
        "zone_id": "synthetic-pivot-a",
        "value_json": "120.0",
        "method_code": "ammonium_acetate",
        "unit": "mg/kg",
        "quality_status": "approved",
    } | overrides


def _plan(*rows):
    return approved_sample_4r_plan("synthetic-field-1", rows, as_of=AS_OF)


def _potassium(result):
    row = next(item for item in result["plan"] if item["nutrient"] == "potassium")
    assert row["status"] == "blocked"
    assert row["source_ar"] == row["timing_ar"] == row["placement_ar"] == "—"
    return row


@pytest.mark.parametrize("value", ["120.0", 0])
def test_current_owner_k_measurement_retains_evidence_but_no_dose(value):
    result = _plan(_row(value_json=value))
    assert result["status"] == "available"
    assert result["scope"] == "sample"
    assert result["sample_id"] == "synthetic-sample-1"
    assert result["evidence_ids"] == {"k_ppm": "synthetic-k-1"}
    assert "mg/kg" in _potassium(result)["warnings_ar"][0]


def test_mixed_owner_evidence_preserves_p_and_k():
    p = _row(
        analyte="phosphorus_mg_kg", result_id="synthetic-p-1", value_json=15, method_code="olsen"
    )
    result = _plan(p, _row())
    assert result["evidence_ids"] == {"p_ppm": "synthetic-p-1", "k_ppm": "synthetic-k-1"}
    phosphorus = next(item for item in result["plan"] if item["nutrient"] == "phosphorus")
    assert phosphorus["status"] == "ok"
    _potassium(result)


def test_field_plan_identifies_missing_k_without_fabricated_evidence():
    result = _plan(_row(analyte="ph", result_id="synthetic-ph-1", value_json=7, unit="1"))
    assert result["evidence_ids"] == {"ph": "synthetic-ph-1"}
    assert "mg/kg" not in _potassium(result)["warnings_ar"][0]


@pytest.mark.parametrize(
    "overrides",
    [
        {"unit": "kg/ha"},
        {"result_id": None},
        {"value_json": True},
        {"value_json": "NaN"},
        {"value_json": -1},
        {"sampled_on": "2020-01-01"},
    ],
)
def test_invalid_or_stale_k_cannot_supply_current_plan(overrides):
    result = _plan(_row(**overrides))
    assert (result["status"], result["evidence_ids"], result["plan"]) == ("unavailable", {}, [])


def test_manual_default_unchanged_and_explicit_k_stays_blocked():
    assert [row["nutrient"] for row in full_4r_plan(SoilContext())] == [
        "nitrogen",
        "phosphorus",
        "iron",
        "zinc",
    ]
    _potassium({"plan": full_4r_plan(SoilContext(), ["potassium"])})
