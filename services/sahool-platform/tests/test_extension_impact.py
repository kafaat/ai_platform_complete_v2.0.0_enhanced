"""DOK-10..14: matched reports, no causal or catchment claims."""

from datetime import UTC, datetime

import pytest
from core.impact_measurement import ImpactStudy, evaluate_impact

pytestmark = pytest.mark.unit
START = datetime(2025, 1, 1, tzinfo=UTC)
CUTOFF = datetime(2025, 10, 31, tzinfo=UTC)


def _row(field, year, area, harvest, water, energy, sales, costs):
    key = f"{field}-{year}"
    return dict(
        tenant_id="t",
        field_id=field,
        season_id=key,
        period_id=f"autumn-{year}",
        crop_id="wheat",
        soil_class="loam",
        irrigation_method="pivot",
        observed_at=f"{year}-10-30T00:00:00Z",
        area_ha=area,
        evidence_id=f"record-{key}",
        yield_kg=harvest,
        metered_m3=water,
        meter_ref=f"meter-{key}",
        energy_kwh=energy,
        grid_pumping_kwh=energy,
        energy_ref=f"power-{key}",
        revenue=sales,
        total_cost=costs,
        currency="YER",
        grid_kg_co2e_per_kwh=0.25,
        factor_ref="grid-factor-v1",
    )


@pytest.fixture
def study():
    return {
        "baseline": _row("treated", 2024, 1, 4000, 1000, 500, 3000, 2500),
        "current": _row("treated", 2025, 2, 9600, 1600, 800, 7000, 5400),
        "control_baseline": _row("other", 2024, 2, 8000, 2000, 1000, 6000, 5000),
        "control": _row("other", 2025, 1, 4200, 900, 450, 3200, 2500),
    }


def _evaluate(data, **overrides):
    scope = dict(
        tenant_id="t",
        field_id="treated",
        season_id="treated-2025",
        intervention_at=START,
        as_of=CUTOFF,
    )
    return evaluate_impact(ImpactStudy.model_validate(data), **(scope | overrides))


def test_matched_comparison_normalises_area_and_removes_control_trend(study):
    result = _evaluate(study)
    assert result["current"] == {
        "yield_kg_ha": 4800,
        "withdrawal_m3_ha": 800,
        "pumping_kwh_ha": 400,
        "kg_per_m3": 6,
        "kg_per_kwh": 12,
        "kwh_per_m3": 0.5,
        "margin_per_ha": 800,
        "pumping_kg_co2e_ha": 100,
    }
    assert result["change"]["yield_kg_ha"] == 800
    assert result["control_change"]["yield_kg_ha"] == 200
    diff = result["difference_in_differences"]
    assert diff["yield_kg_ha"] == 600
    assert diff["withdrawal_m3_ha"] == -100
    assert diff["margin_per_ha"] == 100
    assert diff["pumping_kg_co2e_ha"] == -12.5
    assert result["currency"] == "YER"
    assert result["status"] == "complete"
    assert result["evidence_status"] == "reported"
    assert result["causal_claim"] is False
    assert result["savings_claim"]["status"] == "not_established"
    assert result["promotion_signal"] is False


def test_partial_is_local_and_no_invented_zero(study):
    study["control"].update(
        metered_m3=None, meter_ref=None, total_cost=None, grid_kg_co2e_per_kwh=None, factor_ref=None
    )
    result = _evaluate(study)
    assert result["status"] == "partial"
    assert result["change"]["withdrawal_m3_ha"] == -200
    for name in ("control", "control_change", "difference_in_differences"):
        for key in (
            "withdrawal_m3_ha",
            "kg_per_m3",
            "kwh_per_m3",
            "margin_per_ha",
            "pumping_kg_co2e_ha",
        ):
            assert result[name][key] is None
    assert result["difference_in_differences"]["yield_kg_ha"] == 600


def test_costs_without_an_income_give_no_margin(study):
    study["current"]["revenue"] = None
    result = _evaluate(study)
    assert result["current"]["margin_per_ha"] is None
    assert result["difference_in_differences"]["margin_per_ha"] is None


def test_zero_meter_is_real_but_not_a_denominator(study):
    study["current"].update(metered_m3=0, energy_kwh=0, grid_pumping_kwh=0, revenue=0)
    current = _evaluate(study)["current"]
    assert current["withdrawal_m3_ha"] == current["pumping_kg_co2e_ha"] == 0
    assert current["kg_per_m3"] is current["kg_per_kwh"] is current["kwh_per_m3"] is None
    assert current["margin_per_ha"] == -2700


@pytest.mark.parametrize(
    "role,changes",
    [
        ("baseline", {"field_id": "unrelated"}),
        ("baseline", {"season_id": "treated-2025"}),
        ("control", {"tenant_id": "other"}),
        ("control", {"period_id": "autumn-2027"}),
        ("control_baseline", {"field_id": "different"}),
        ("current", {"season_id": "incorrect"}),
        ("control", {"soil_class": "sand"}),
        ("control_baseline", {"crop_id": "maize"}),
        ("current", {"irrigation_method": "flood"}),
        ("current", {"observed_at": "2025-11-01T00:00:00+00:00"}),
        ("baseline", {"observed_at": "2025-01-01T03:00:00+03:00"}),
        ("control", {"observed_at": "2024-12-31T23:59:59Z"}),
        ("current", {"observed_at": "2025-07-01T14:00:00"}),
        ("control", {"currency": "USD"}),
        ("baseline", {"currency": None}),
        ("control", {"evidence_id": "record-treated-2025"}),
        ("control", {"meter_ref": "meter-treated-2024"}),
        ("baseline", {"energy_ref": "power-other-2025"}),
        ("current", {"meter_ref": None}),
        ("current", {"energy_ref": " "}),
        ("current", {"factor_ref": None}),
        ("control", {"grid_kg_co2e_per_kwh": 1}),
        ("control", {"area_ha": 0}),
        ("current", {"energy_kwh": -1}),
        ("current", {"metered_m3": True}),
        ("control", {"yield_kg": "5400"}),
        ("control", {"revenue": float("inf")}),
        ("current", {"total_cost": float("nan")}),
        ("baseline", {"metered_m3": 1e-310}),
        ("current", {"verified": True}),
    ],
)
def test_unbound_unknown_or_forged_inputs_are_not_comparisons(study, role, changes):
    study[role].update(changes)
    with pytest.raises(ValueError):
        _evaluate(study)


def test_control_must_be_an_independent_field(study):
    study["control"]["field_id"] = study["control_baseline"]["field_id"] = "treated"
    with pytest.raises(ValueError):
        _evaluate(study)


@pytest.mark.parametrize(
    "overrides",
    [
        {"tenant_id": "other"},
        {"field_id": "other"},
        {"season_id": "old"},
        {"as_of": CUTOFF.replace(tzinfo=None)},
        {"intervention_at": CUTOFF},
    ],
)
def test_authority_is_external_to_the_four_reports(study, overrides):
    with pytest.raises(ValueError):
        _evaluate(study, **overrides)


def test_unknown_soil_cannot_match_another_unknown(study):
    for row in study.values():
        row["soil_class"] = "Unknown"
    with pytest.raises(ValueError):
        _evaluate(study)


def test_empty_report_cannot_fix_the_baseline(study):
    study["baseline"].update(
        yield_kg=None,
        metered_m3=None,
        meter_ref=None,
        energy_kwh=None,
        energy_ref=None,
        grid_pumping_kwh=None,
        total_cost=None,
    )
    with pytest.raises(ValueError, match="observation_without_measures"):
        _evaluate(study)


def test_duplicate_fields_via_uuid_alias(study):
    field_id = "3a0031db-0ac8-4efb-9886-60589d3e2be8"
    study["baseline"]["field_id"] = study["current"]["field_id"] = field_id
    study["control"]["field_id"] = study["control_baseline"]["field_id"] = field_id.replace("-", "")
    with pytest.raises(ValueError):
        _evaluate(study, field_id=field_id)


def test_zero_yield_baseline_is_not_percentage_growth(study):
    for row in study.values():
        for key in ("currency", "revenue", "total_cost"):
            row.pop(key)
    study["baseline"]["yield_kg"] = 0
    result = _evaluate(study)
    assert result["yield_change_pct"] is result["currency"] is None
    assert result["control_yield_change_pct"] == 5
    assert result["difference_in_differences"]["yield_kg_ha"] == 4600


def test_grid_emissions_do_not_guess_all_pumping_is_grid(study):
    for row in study.values():
        row.pop("grid_pumping_kwh")
    result = _evaluate(study)
    assert result["current"]["pumping_kwh_ha"] == 400
    assert result["current"]["pumping_kg_co2e_ha"] is None
    assert result["status"] == "partial"


def test_mixed_source_emissions_use_only_reported_grid_share(study):
    study["current"]["grid_pumping_kwh"] = 200
    result = _evaluate(study)
    assert result["current"]["pumping_kwh_ha"] == 400
    assert result["current"]["pumping_kg_co2e_ha"] == 25
    assert result["current"]["kg_per_kwh"] == 12
    assert result["evidence_status"] == "reported"


@pytest.mark.parametrize("amount", [801, -1, True, float("nan")])
def test_grid_share_cannot_exceed_or_misrepresent_total(study, amount):
    study["current"]["grid_pumping_kwh"] = amount
    with pytest.raises(ValueError):
        _evaluate(study)


def test_grid_share_requires_reported_total(study):
    study["current"].update(energy_kwh=None, energy_ref=None)
    with pytest.raises(ValueError, match="grid_pumping_share_exceeds_or_lacks_total"):
        _evaluate(study)


@pytest.mark.parametrize("alias", ["upper", "compact", "braced"])
def test_conflicting_grid_factor_uuid_spellings_are_rejected(study, alias):
    ref = "4dd7ece1-923d-4ac0-aba3-b98e6ed34052"
    spelling = {"upper": ref.upper(), "compact": ref.replace("-", ""), "braced": "{" + ref + "}"}
    study["baseline"]["factor_ref"] = ref
    study["current"]["factor_ref"] = spelling[alias]
    expected = _evaluate(study)
    study["current"]["grid_kg_co2e_per_kwh"] = 0.5
    with pytest.raises(ValueError, match="inconsistent_emissions_factor"):
        _evaluate(study)
    study["current"]["factor_ref"] = "grid-factor-v2"
    assert _evaluate(study)["difference_in_differences"] != expected["difference_in_differences"]
