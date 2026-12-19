import pytest
from pydantic import ValidationError
from test_farmland_lifecycle import model
from test_w3_boq import design


def test_supply_cost_includes_boq_maintenance_energy_and_replacements():
    data = design(1)
    data["discount_rate"] = 0.1
    row = model(data).evaluate()["options"][0]
    volume = 1000 / 1.1 + 1000 / 1.1**2
    expected = 1e10 + 100 + (1e10 + 210) / 1.1 + 210 / 1.1**2
    assert row["levelized_supply_cost_per_delivered_m3"] == pytest.approx(expected / volume)


@pytest.mark.parametrize("shared", [True, False])
def test_design_revision_invalidates_digest(shared):
    data = design(1)
    line = data["shared_quantity_items"][0] if shared else data["options"][0]["boq"][0]
    line["specification"] = {"reference": "BOQ-01", "revision": "A", "document_digest": "e" * 64}
    before = model(data).evaluate()
    line["specification"]["revision"] = "B"
    after = model(data).evaluate()
    assert before["evaluation_digest"] != after["evaluation_digest"]
    assert before["options"][0]["capex"] == after["options"][0]["capex"]
    line["specification"]["document_digest"] = "unknown"
    with pytest.raises(ValidationError):
        model(data)


def test_legacy_manual_quotation_omits_unspecified_specification():
    report = model(design(1)).evaluate()
    for option in report["options"]:
        assert "specification" not in option["assumptions"]["boq"][0]
        assert all("specification" not in line for line in option["boq_lines"])
