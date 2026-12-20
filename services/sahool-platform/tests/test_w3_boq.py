"""Shared synthetic bill of quantities for lifecycle and field acceptance checks."""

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


def test_each_option_carries_the_same_design_quantity_once():
    data = design(50)
    data["shared_unit_rates"][0].update(unit_price=10, service_life_years=5)
    result = model(data).evaluate()
    assert len(result["shared_boq_lines"]) == 1
    assert [row["capex"] for row in result["options"]] == [600, 700, 900]
