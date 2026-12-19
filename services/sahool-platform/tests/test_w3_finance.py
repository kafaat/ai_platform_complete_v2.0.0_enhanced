import pytest
from test_farmland_lifecycle import comparison, model

from shared.precision_agriculture.irrigation_economics import _irr


def test_incremental_cashflows():
    report = model(comparison()).evaluate()
    base, _, solar = report["options"]
    assert base["incremental_finance"] is None
    data = solar["incremental_finance"]
    assert data["scope"] == "manual_scope_unverified"
    assert data["cash_flows_from_year_zero"] == [-300, 200, 200]
    assert data["npv"] == 100
    assert data["irr_fraction"] == pytest.approx((7**0.5 - 2) / 3)
    assert data["sustained_simple_payback_year"] == 2
    sensitivity = data["common_price_sensitivity_npv"]
    assert sensitivity["energy"]["plus_10_pct"] == 140
    assert sensitivity["capital_and_replacements"]["minus_10_pct"] == 130


def test_renewals_are_counted_year_by_year():
    payload = comparison()
    payload.update(horizon_years=3, discount_rate=0.1)
    payload["options"][2]["boq"][0]["service_life_years"] = 2
    grid, _, solar = model(payload).evaluate()["options"]
    data = solar["incremental_finance"]
    assert data["cash_flows_from_year_zero"] == [-300, 200, -200, 200]
    assert data["npv"] == pytest.approx(grid["discounted_cost"] - solar["discounted_cost"])
    assert data["irr_fraction"] is None
    assert data["irr_status"] == "nonconventional_cash_flows"
    assert data["sustained_simple_payback_year"] is None


def test_no_unequal_water_comparison():
    payload = comparison()
    payload["options"][2]["annual_delivered_m3"] /= 2
    assert model(payload).evaluate()["options"][2]["incremental_finance"] is None


@pytest.mark.parametrize(
    ("flows", "expected"),
    [
        ([-100, 50], -0.5),
        ([-100, 50, 50], 0),
        ([-100, 110], 0.1),
        ([-100, 0, 121], 0.1),
        ([-100, 900], 8),
    ],
)
def test_irr(flows, expected):
    assert _irr(flows)[0] == pytest.approx(expected)


@pytest.mark.parametrize("flows", [[0, 10], [-100, 0], [-100, 200, -30]])
def test_irr_withheld(flows):
    assert _irr(flows)[0] is None
