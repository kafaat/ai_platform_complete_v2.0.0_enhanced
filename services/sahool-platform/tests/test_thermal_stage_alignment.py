"""Regression cases for season-relative stages and the Weather evidence boundary."""

from datetime import date, timedelta
from unittest.mock import AsyncMock

import pytest
from api.api_models import GDDRequest, WhatIfPlantingRequest
from api.crop_twin import TwinDay, crop_twin_state
from api.field_season_projection import (
    assemble_field_season_state,
    gather_season_weather_inputs,
)
from api.nutrient_4r import nutrient_uptake
from api.routers import crop_twin as compose_router
from api.routers import gdd as tracker_router
from api.routers import scenario as scenario_router
from api.routers.phenology import _shape_phenology, _shape_stage_actions
from core.crop_intelligence import CropIntelligenceInput, build_crop_intelligence_state
from fastapi import HTTPException

SOWING = date(2026, 1, 1)
TODAY = date(2026, 2, 20)


@pytest.mark.parametrize(
    ("total", "expected"),
    [
        (249.999, "initial"),
        (250, "development"),
        (666.7, "mid"),
        (800, "mid"),
        (1499.999, "mid"),
        (1500, "late"),
        (2000, "late"),
    ],
)
def test_wheat_stage_is_shared_across_read_models_and_uptake(total, expected):
    season = assemble_field_season_state(
        crop="wheat", sowing_date=SOWING, today=TODAY, accumulated_gdd=total
    )
    route = _shape_phenology("wheat", SOWING, today=TODAY, weather={"accumulated_gdd": total})
    twin = crop_twin_state(
        "wheat",
        [TwinDay(10, 22, 4, 1)],
        taw_mm=100,
        raw_fraction=0.5,
        gdd_product={"accumulated_gdd": total},
    )
    assert season["current_stage"] == expected
    assert route["current_stage"]["stage"] == expected
    assert route["current_stage_kc"] == season["current_kc"]
    assert twin["phenology"]["stage"] == expected
    assert twin["phenology"]["gdd_cumulative"] == total
    assert twin["crop_intelligence"]["phenology"]["stage"] == expected
    assert nutrient_uptake("wheat", total / 2000, 100)["matched_stage"] == expected


@pytest.mark.parametrize(
    "invalid",
    [
        {"daily_gdd": [10.0, None]},
        {"daily_gdd": [10.0]},
        {"accumulated_gdd": 800.0},
        {"accumulated_gdd": -1},
        {"accumulated_gdd": 10**400},
        {"input_completeness": 0.9},
        {"quality_status": "degraded"},
        {"series_quality_status": "degraded_incomplete_coverage"},
    ],
)
def test_partial_or_invalid_gdd_is_unavailable_in_twin(invalid):
    product = {"accumulated_gdd": 32.0, "daily_gdd": [16.0, 16.0], **invalid}
    out = crop_twin_state(
        "wheat",
        [TwinDay(10, 22, 4, 1)] * 2,
        taw_mm=100,
        raw_fraction=0.5,
        gdd_daily_override=[16.0, 16.0],
        gdd_product=product,
    )
    assert out["phenology"]["status"] == "unavailable"
    assert out["phenology"]["stage"] is None
    assert out["crop_intelligence"]["phenology"]["stage"] is None


def test_weather_state_availability_does_not_promote_degraded_gdd():
    crop = build_crop_intelligence_state(
        CropIntelligenceInput(
            crop="wheat",
            gdd_cumulative=800.0,
            gdd_to_maturity=2000.0,
            weather_state={
                "product_id": "canonical_weather_state",
                "availability": {"gdd": True},
                "products": {"gdd": {"accumulated_gdd": 800.0, "quality_status": "degraded"}},
            },
        )
    )
    assert crop["phenology"]["stage"] is None


@pytest.mark.parametrize(
    ("sowing_date", "as_of", "reason"),
    [
        (TODAY + timedelta(days=1), TODAY, "season_not_yet_sown"),
        (SOWING, TODAY + timedelta(days=1), "future_as_of"),
    ],
)
async def test_invalid_season_windows_skip_archive_and_forecast(sowing_date, as_of, reason):
    owner = AsyncMock()
    result = await gather_season_weather_inputs(
        crop="wheat",
        sowing_date=sowing_date,
        as_of=as_of,
        today=TODAY,
        lat=15,
        lon=44,
        tenant_id="test",
        get_historical=owner,
        get_gdd=owner,
        get_forecast=owner,
    )
    owner.assert_not_called()
    assert result["unavailable"] == [reason]
    assert result["accumulated_gdd"] is None


def test_before_sowing_neither_read_model_suggests_stage_kc_or_actions():
    future = TODAY + timedelta(days=1)
    season = assemble_field_season_state(
        crop="wheat", sowing_date=future, today=TODAY, accumulated_gdd=800.0
    )
    weather = {"accumulated_gdd": 800.0}
    route = _shape_phenology("wheat", future, today=TODAY, weather=weather)
    actions = _shape_stage_actions("wheat", future, today=TODAY, weather=weather)
    assert season["current_stage"] is None
    assert season["current_kc"] is None
    assert route["current_stage"] is None
    assert route["current_stage_kc"] is None
    assert actions["available"] is False


@pytest.mark.parametrize(
    ("crop", "days", "total", "stage", "kc"),
    [
        ("wheat", 0, None, "initial", 0.3),  # the day of sowing is the first day of the curve
        ("wheat", 50, None, "mid", 1.15),
        ("wheat", 50, -1.0, "mid", 1.15),  # no total can be below nothing
        ("wheat", 400, None, None, 0.4),  # after the last stage the curve stays at its end
        # No yearly stages, but a curve: between 0.90 and 0.95.
        ("coffee", 150, None, None, pytest.approx(0.925, abs=0.026)),
    ],
)
def test_without_a_total_kc_follows_the_days_and_no_total_is_dated(crop, days, total, stage, kc):
    season = assemble_field_season_state(
        crop=crop,
        sowing_date=TODAY - timedelta(days=days),
        today=TODAY,
        accumulated_gdd=total,
        accumulated_gdd_through=TODAY - timedelta(days=1),
    )
    assert (season["current_stage"], season["current_kc"]) == (stage, kc)
    assert season["accumulated_gdd"] is season["accumulated_gdd_through"] is None
    if crop == "wheat":
        assert season["stage_fallback_reason"] == "accumulated_gdd_missing"


@pytest.mark.asyncio
async def test_forecast_missing_a_date_is_rejected_before_gdd():
    gdd = AsyncMock()
    out = await gather_season_weather_inputs(
        crop="wheat",
        sowing_date=TODAY,
        as_of=TODAY,
        today=TODAY,
        lat=15,
        lon=44,
        tenant_id="test",
        get_gdd=gdd,
        get_forecast=AsyncMock(
            return_value={
                "days": [
                    {"date": today.isoformat(), "temp_min_c": 10, "temp_max_c": 22}
                    for today in (TODAY, TODAY + timedelta(days=2))
                ]
            }
        ),
    )
    gdd.assert_not_called()
    assert out["forecast_daily"] is None
    assert "weather_forecast_unavailable" in out["unavailable"]


async def test_previews_reject_reversed_temperatures_without_calling_owner(monkeypatch):
    owner = AsyncMock(return_value={"accumulated_gdd": 16.0, "daily_gdd": [16.0]})
    day = {"t_min_c": 22, "t_max_c": 10}
    monkeypatch.setattr(tracker_router, "_engine_gdd", owner)
    monkeypatch.setattr(compose_router, "get_gdd_product", owner)
    monkeypatch.setattr(scenario_router, "get_gdd_product", owner)
    with pytest.raises(HTTPException, match="invalid_daily_temperature"):
        await tracker_router.gdd_track(GDDRequest(crop="wheat", temps=[day]), user=None)
    with pytest.raises(HTTPException, match="invalid_daily_temperature"):
        await compose_router._compose_state(
            compose_router.CropTwinComposeRequest(crop="wheat", forecast=[{**day, "et0_mm": 4}])
        )
    with pytest.raises(HTTPException, match="invalid_daily_temperature"):
        await scenario_router.scenario_planting_date(
            WhatIfPlantingRequest(crop="wheat", temps_baseline=[day], temps_scenario=[day]),
            user=None,
        )
    owner.assert_not_called()


async def test_valid_undated_previews_keep_landmarks_separate_from_season_stages(monkeypatch):
    product = {
        "accumulated_gdd": 800.0,
        "daily_gdd": [16.0] * 50,
        "quality_status": "validated",
        "series_quality_status": "validated",
    }
    owner = AsyncMock(return_value=product)
    temps = [{"t_min_c": 10, "t_max_c": 22}] * 50
    monkeypatch.setattr(tracker_router, "_engine_gdd", owner)
    monkeypatch.setattr(scenario_router, "get_gdd_product", owner)
    tracker = await tracker_router.gdd_track(GDDRequest(crop="wheat", temps=temps), user=None)
    scenario = await scenario_router.scenario_planting_date(
        WhatIfPlantingRequest(crop="wheat", temps_baseline=temps, temps_scenario=temps),
        user=None,
    )
    assert tracker["stage_kind"] == scenario["stage_kind"] == "thermal_landmark"
    assert tracker["current_stage"] == scenario["baseline_stage"] == "tillering"
    assert tracker["cumulative_gdd"] == 800
    # Wheat's base, cap and maturity come from its card, read with the season model's method.
    assert owner.await_args_list
    assert all(call.kwargs["method"] == "modified" for call in owner.await_args_list)
