import pytest
from test_farmland_lifecycle import comparison, model


def design(quantity):
    data = comparison()
    data["shared_quantity_items"] = [
        dict(item_code="cut", unit="m3", quantity=quantity, source_digest="b" * 64)
    ]
    data["shared_unit_rates"] = [
        dict(item_code="cut", unit="m3", unit_price=1e10, service_life_years=1, source_ref="q")
    ]
    return data


def test_identical_civil_capital_and_renewals_cancel_from_incremental_return():
    scenario = model(design(1e10))
    solar = scenario.evaluate()["options"][2]
    assert solar["incremental_roi_pct"] == pytest.approx(100 / 3)


def test_returned_boq_and_provenance_cannot_change_existing_scenario():
    scenario = model(design(1))
    first = scenario.evaluate()
    baseline = first["evaluation_digest"]
    first["options"][0]["boq_lines"][0]["unit_price"] = 900
    first["options"][0]["quantity_provenance"]["annual_energy_kwh"]["value"] = 12
    first["shared_boq_lines"][0]["quantity"] = 44
    assert scenario.evaluate()["evaluation_digest"] == baseline


def test_last_year_does_not_trigger_extra_renewal_in_return():
    data = design(1e10)
    data["options"][2]["boq"][0]["service_life_years"] = 1
    solar = model(data).evaluate()["options"][2]
    assert solar["incremental_roi_pct"] == pytest.approx(-100)


def test_shared_capital_does_not_erase_incremental_npv():
    result = model(design(1e10)).evaluate()["options"][2]["incremental_finance"]
    assert result["cash_flows_from_year_zero"] == [-300, 200, 200]
    assert result["npv"] == 100


def test_common_energy_does_not_hide_maintenance_savings():
    data = comparison()
    for option in data["options"]:
        option.update(annual_energy_kwh=1e12, energy_price_per_kwh=1e15)
    data["options"][0]["annual_maintenance"] = 300
    solar = model(data).evaluate()["options"][2]
    assert solar["incremental_finance"]["npv"] == 280
    assert solar["incremental_roi_pct"] == pytest.approx(100 * 280 / 300)


def _large_capital(item, life, price=1e10):
    return {
        "item": item,
        "unit": "set",
        "quantity": 1e10,
        "unit_price": price,
        "service_life_years": life,
    }


def test_capital_with_different_service_lives_keeps_small_initial_difference():
    data = comparison()
    grid, _, solar = data["options"]
    grid["boq"].append(_large_capital("grid works", 10))
    solar["boq"].append(_large_capital("solar works", 11))
    result = model(data).evaluate()["options"][2]
    finance = result["incremental_finance"]
    assert finance["cash_flows_from_year_zero"] == [-300, 200, 200]
    assert finance["npv"] == 100
    assert result["incremental_roi_pct"] == pytest.approx(100 / 3)


def test_replacement_that_reopens_a_deficit_cancels_payback():
    data = comparison()
    data["horizon_years"] = 3
    grid, _, solar = data["options"]
    grid["energy_price_per_kwh"] = solar["energy_price_per_kwh"] = 0
    grid["boq"].extend([_large_capital("grid replacement", 1), _large_capital("grid works", 3)])
    solar["boq"].append(_large_capital("solar replacement", 2, 2e10))
    finance = model(data).evaluate()["options"][2]["incremental_finance"]
    assert finance["cash_flows_from_year_zero"] == [-300, 1e20, -1e20, 0]
    assert finance["npv"] == -300
    assert finance["sustained_simple_payback_year"] is None


def test_capital_sensitivity_includes_civil_works():
    data = comparison()
    grid, _, solar = data["options"]
    grid["energy_price_per_kwh"] = solar["energy_price_per_kwh"] = 0
    solar["boq"] = grid["boq"]
    solar["quantity_items"] = [
        dict(item_code="cut", unit="m3", quantity=10, source_digest="a" * 64)
    ]
    solar["unit_rates"] = [
        dict(item_code="cut", unit="m3", unit_price=30, service_life_years=10, source_ref="rate")
    ]
    finance = model(data).evaluate()["options"][2]["incremental_finance"]
    assert finance["npv"] == -300
    assert finance["common_price_sensitivity_npv"]["capital_and_replacements"] == {
        "minus_10_pct": -270,
        "plus_10_pct": -330,
    }
