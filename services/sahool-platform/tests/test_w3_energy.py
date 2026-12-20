import math

import pytest
from pydantic import ValidationError
from test_farmland_lifecycle import comparison, model

from shared.farmland.seasonal_energy import SeasonalAllocation


def split():
    return {
        "service_year": 2026,
        "source_ref": "estimated allocation",
        "shares": [
            {"crop_code": "maize", "season_id": "summer", "water_share_ppm": 250000},
            {"crop_code": "wheat", "season_id": "winter", "water_share_ppm": 750000},
        ],
    }


def test_seasonal_cost_reconciles_to_annual_service():
    scenario = model(comparison())
    report = SeasonalAllocation(**split()).evaluate(scenario.options, scenario.currency)
    assert report["currency"] == "YER"
    assert report["booked"] is False
    grid, diesel, solar = report["options"]
    assert grid["rows"][0]["energy_cost"] == 50
    assert diesel["rows"][0]["operating_cost"] == 77.5
    assert solar["rows"][0]["energy_cost"] == 0
    assert solar["rows"][0]["maintenance_cost"] == 2.5
    assert solar["operating_cost_per_delivered_m3"] == 0.01
    for option in report["options"]:
        rows = option["rows"]
        assert math.fsum(r["delivered_m3"] for r in rows) == 1000
        assert math.fsum(r["energy_kwh"] for r in rows) == 100
        assert math.fsum(r["operating_cost"] for r in rows) == option["annual_operating_cost"]


@pytest.mark.parametrize("part", [0, -1, 1, 250001, True, 250000.0, "250000"])
def test_invalid_water_share(part):
    data = split()
    data["shares"][0]["water_share_ppm"] = part
    with pytest.raises(ValidationError):
        SeasonalAllocation(**data)


def test_duplicate_crop_season():
    data = split()
    data["shares"][1].update(crop_code=" maize ", season_id="summer")
    with pytest.raises(ValidationError, match="duplicate crop"):
        SeasonalAllocation(**data)


def test_separate_seasons_same_crop():
    data = split()
    data["shares"][1]["crop_code"] = "maize"
    assert len(SeasonalAllocation(**data).shares) == 2
