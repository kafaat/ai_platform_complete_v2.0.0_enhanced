import pytest
from pydantic import ValidationError
from test_farmland_lifecycle import comparison, model


def project():
    return {
        "currency": "YER",
        "source_ref": "illustrative offer",
        "initial_cost_excluding_boq": 50,
        "years_by_source": {
            source: [
                {
                    "year": year,
                    "crop_sales_revenue": 500,
                    "crop_input_cost": 100,
                    "water_tariff_per_delivered_m3_excluding_pumping": 0.02,
                    "other_operating_cost": 10,
                }
                for year in [1, 2]
            ]
            for source in ["grid", "diesel", "solar"]
        },
    }


def evaluate(quote):
    return model({**comparison(), "project_cashflows": quote}).evaluate()


def test_explicit_project_cashflow_and_sensitivity():
    response = evaluate(project())
    report = response["project_cashflows"]
    assert report["booked"] is False
    grid, _, solar = report["options"]
    assert grid["cash_flows_from_year_zero"] == [-150, 160, 160]
    assert grid["npv"] == 170
    assert grid["sustained_simple_payback_year"] == 1
    assert solar["cash_flows_from_year_zero"] == [-450, 360, 360]
    assert solar["npv"] == 270
    assert solar["sustained_simple_payback_year"] == 2
    assert solar["npv"] - grid["npv"] == response["options"][2]["incremental_finance"]["npv"]
    factor = 1 + grid["irr_fraction"]
    assert -150 + 160 / factor + 160 / factor**2 == pytest.approx(0)
    effects = grid["sensitivity_npv"]
    assert effects["crop_price"]["minus_10_pct"] == 70
    assert effects["crop_inputs"]["plus_10_pct"] == 150
    assert effects["water_tariff"]["plus_10_pct"] == 166
    assert effects["energy_price"]["plus_10_pct"] == 130


def test_project_renewal_and_discount():
    data = comparison()
    data.update(project_cashflows=project(), discount_rate=0.1)
    data["options"][0]["boq"][0]["service_life_years"] = 1
    grid = model(data).evaluate()["project_cashflows"]["options"][0]
    assert grid["cash_flows_from_year_zero"] == [-150, 60, 160]
    assert grid["npv"] == pytest.approx(-150 + 60 / 1.1 + 160 / 1.21)


def test_project_loss_after_initial_recovery():
    quote = project()
    quote["years_by_source"]["grid"][1]["crop_sales_revenue"] = 0
    grid = evaluate(quote)["project_cashflows"]["options"][0]
    assert grid["irr_fraction"] is None
    assert grid["irr_status"] == "nonconventional_cash_flows"
    assert grid["sustained_simple_payback_year"] is None


def test_project_digest_is_distinct_from_legacy():
    legacy = model(comparison()).evaluate()
    assert "project_cashflows" not in legacy
    quote = project()
    old = evaluate(quote)
    quote["source_ref"] = "new quote"
    assert old["evaluation_digest"] != evaluate(quote)["evaluation_digest"]
    assert old["options"] == legacy["options"]


@pytest.mark.parametrize(
    "change", ["currency", "missing", "year", "order", "infinity", "negative", "double"]
)
def test_project_refuses_ambiguous_evidence(change):
    quote = project()
    years = quote["years_by_source"]["solar"]
    if change == "currency":
        quote["currency"] = "USD"
    elif change == "missing":
        del quote["years_by_source"]["grid"]
    elif change == "year":
        years.pop()
    elif change == "order":
        years.reverse()
    elif change == "infinity":
        years[0]["crop_input_cost"] = float("inf")
    elif change == "negative":
        years[0]["crop_sales_revenue"] = -1
    elif change == "double":
        years[0]["energy_cost"] = 1
    with pytest.raises(ValidationError):
        evaluate(quote)


@pytest.mark.parametrize("rate", [0.0, 0.1])
@pytest.mark.parametrize("direction", [-1, 1])
def test_compound_sensitivity_matches_repricing(rate, direction):
    data = comparison()
    data.update(project_cashflows=project(), discount_rate=rate)
    data["options"][0]["boq"][0]["service_life_years"] = 1
    original = model(data).evaluate()
    for option in data["options"]:
        option["energy_price_per_kwh"] *= 1 + direction / 10
    for years in data["project_cashflows"]["years_by_source"].values():
        for year in years:
            year["crop_sales_revenue"] *= 1 - direction / 10
            year["crop_input_cost"] *= 1 + direction / 10
            year["water_tariff_per_delivered_m3_excluding_pumping"] *= 1 + direction / 10
    stressed = model(data).evaluate()
    key = "adverse" if direction == 1 else "favorable"
    for old, new in zip(
        original["project_cashflows"]["options"],
        stressed["project_cashflows"]["options"],
        strict=True,
    ):
        assert old["combined_sensitivity_npv"][key] == pytest.approx(new["npv"])
    assert original["evaluation_digest"] != stressed["evaluation_digest"]
