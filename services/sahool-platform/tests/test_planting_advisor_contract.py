"""Contracts between rotation, planting windows and weather-driven season estimates."""

import pytest
from api.crop_rotation import rotation_principles, suggest_next_crop
from api.gdd_tracker import GDD_CROP_PARAMS, stage_result_from_cumulative
from api.planting_calendar import check_planting_date, planting_window, supported_crops
from api.season_simulation import (
    PARAMETER_VERSION,
    PARAMETER_VERSION_HISTORY,
    DayWeather,
    SimContext,
    _params_for,
    crop_gdd_policy,
    simulate_season,
)
from core.gdd_phenology import gdd_base_c, gdd_to_maturity, phenology_progress

pytestmark = pytest.mark.unit


def test_rotation_to_calendar_round_trip_every_candidate():
    calendar = {row["crop"] for row in supported_crops()}
    crops = {row["crop"]: row["name_ar"] for row in rotation_principles()["supported_crops"]}
    assert calendar <= crops.keys()
    hits = 0
    for previous, name in crops.items():
        rotation = suggest_next_crop(name)
        assert rotation["previous_crop_id"] == previous
        assert {c["candidate_crop_id"] for c in rotation["ranked"]} == crops.keys() - {previous}
        for candidate in rotation["ranked"]:
            crop = candidate["candidate_crop_id"]
            assert candidate["previous_crop_id"] == previous
            assert candidate["candidate_crop"] == crops[crop]
            result = check_planting_date(crop, 1)
            assert result["supported"] is (crop in calendar)
            if result["supported"]:
                hits += 1
                assert result["crop"] == crop
                assert check_planting_date(crops[crop], 1) == result
                assert planting_window(crops[crop]) == planting_window(crop)
            else:
                assert result["message_ar"] and "status" not in result
    assert hits == len(calendar) * (len(crops) - 1) == 55


@pytest.mark.parametrize("month", [0, 13, True, 1.5, None])
def test_bad_month_has_no_advice(month):
    result = check_planting_date("wheat", month)
    assert not result["supported"] and "status" not in result


@pytest.mark.parametrize("crop", ["barley", "wheat"])
def test_wrapped_winter_windows(crop):
    window = planting_window(crop)
    assert check_planting_date(crop, 12)["status"] == "optimal"
    assert check_planting_date(crop, 1)["status"] == "acceptable"
    assert window["late_risk_ar"] in check_planting_date(crop, 2)["advice_ar"]
    assert window["early_risk_ar"] in check_planting_date(crop, 9)["advice_ar"]


@pytest.mark.parametrize("crop", ["wheat", "barley", "sorghum"])
def test_card_drives_tracker_and_simulation(crop):
    maturity = gdd_to_maturity(crop)
    params = GDD_CROP_PARAMS[crop]
    assert crop_gdd_policy(crop) == (gdd_base_c(crop), params["t_upper"])
    assert params["t_base"] == gdd_base_c(crop)
    assert maturity == _params_for(crop).gdd_to_maturity
    assert PARAMETER_VERSION_HISTORY[PARAMETER_VERSION][crop] == {
        "t_base_c": params["t_base"],
        "gdd_to_maturity": maturity,
    }
    assert PARAMETER_VERSION_HISTORY["sahool-season-defaults/2"]["wheat"]["gdd_to_maturity"] == 2000
    for value, reached in [(maturity - 1, False), (maturity, True)]:
        stage = stage_result_from_cumulative(crop, value, 100)
        assert (stage.current_stage == "maturity") is reached
        assert phenology_progress(crop, 100, value)["maturity_reached_gdd"] is reached
        result = _season(crop, value, irrigation_mm_total=800)
        assert result.maturity_reached is reached
        assert (result.yield_kg_ha is not None) is reached


def _season(crop, cumulative, **kwargs):
    weather = [DayWeather(t_min_c=10, t_max_c=30, et0_mm=5, rain_mm=0) for _ in range(100)]
    daily = [cumulative // 100] * 100
    daily[-1] += cumulative % 100
    return simulate_season(
        SimContext(crop=crop, weather=weather, gdd_daily_override=daily, **kwargs)
    )


@pytest.mark.parametrize("supply", [{"irrigation_mm_total": 0}, {"irrigation_type": "rainfed"}])
def test_zero_water_is_known_but_not_a_yield_estimate(supply):
    result = _season("wheat", 2000, **supply)
    assert result.water_supply_mm == 0
    assert result.water_stress_factor == 0
    assert result.yield_status == "unavailable_zero_water_supply"
    assert result.yield_kg_ha is result.yield_low_kg_ha is result.yield_high_kg_ha is None
    assert result.scenario_yield_kg_ha is None and result.confidence == 0
    assert any("عجز مائي" in w for w in result.warnings_ar)


@pytest.mark.parametrize("supply", [None, 800])
@pytest.mark.parametrize("fapar", [None, 0.6])
def test_immature_crop_is_biomass_only(supply, fapar):
    result = _season("wheat", 1000, irrigation_mm_total=supply, observed_fapar=fapar)
    assert result.maturity_reached is False and result.biomass_kg_ha > 0
    assert result.yield_kg_ha is result.yield_low_kg_ha is result.yield_high_kg_ha is None
    assert result.scenario_yield_kg_ha is None and result.confidence == 0
    assert "MATURITY_NOT_REACHED" in result.limitations
    assert any("النضج" in w for w in result.warnings_ar)


@pytest.mark.parametrize("fapar", [None, 0.5])
def test_rainfed_with_recorded_irrigation_requires_reconciliation(fapar):
    result = _season(
        "wheat", 2000, irrigation_type="rainfed", irrigation_mm_total=800, observed_fapar=fapar
    )
    assert result.water_supply_mm is result.water_stress_factor is None
    assert result.yield_status == "unavailable_irrigation_conflict"
    assert result.yield_kg_ha is result.yield_low_kg_ha is result.yield_high_kg_ha is None
    assert result.scenario_yield_kg_ha is None and result.confidence == 0
    assert "RAINFED_IRRIGATION_CONFLICT" in result.limitations
    assert any("يتعارض" in warning for warning in result.warnings_ar)
    assert not any("استُخدم المطر" in assumption for assumption in result.assumptions_ar)


@pytest.mark.parametrize("supply", [1, None])
def test_zero_seasonal_et0_cannot_prove_water_adequacy(supply):
    result = _season("wheat", 2000, et0_daily_override=[0.0] * 100, irrigation_mm_total=supply)
    assert result.water_need_mm == 0 and result.water_supply_mm == supply
    assert result.water_stress_factor is None
    assert result.yield_status == "unavailable_zero_water_need"
    assert result.yield_kg_ha is result.yield_low_kg_ha is result.yield_high_kg_ha is None
    assert result.scenario_yield_kg_ha is None and result.confidence == 0
    assert "ZERO_SEASONAL_WATER_NEED" in result.limitations
    assert any("ET₀" in warning for warning in result.warnings_ar)
