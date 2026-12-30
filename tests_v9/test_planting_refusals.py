"""What the planting comparison and the shared-water split refuse, hold or leave empty."""

from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests_v9.sahool_platform_path import ensure_platform_path
from tests_v9.test_planting_scenario import example

ensure_platform_path()

pytestmark = pytest.mark.unit


@pytest.fixture
def send():
    from api.platform_runtime import get_current_user
    from api.routers.crop_suitability import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: object()
    with TestClient(app) as client:
        yield lambda payload: client.post("/api/v1/crop-suitability", json=payload)


def _changed(changes):
    payload = example()
    scenario = payload["scenario"]
    for key, value in changes.items():
        target = payload if key in ("crops", "irrigated", "season_rain_mm") else scenario
        target[key] = value
    return payload


SQUARE = [[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]
SHIFTED = [[1, 1], [3, 1], [3, 3], [1, 3], [1, 1]]
BOW_TIE = [[0, 0], [3, 3], [3, 0], [0, 2], [0, 0]]  # crosses itself, area not zero


def _zone(name, polygon):
    return {"zone_id": name, "polygon": polygon, "ph": 7, "ece_ds_m": 1}


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"initial_store_mm": 31}, "invalid_storage_or_start_date"),
        ({"start_date": "1899-11-01"}, "invalid_storage_or_start_date"),
        ({"cases": example()["scenario"]["cases"] * 2}, "duplicate_planting_case"),
        ({"mix_blocks": 4, "goal": "water"}, "mix_requires_profit"),
        ({"mix_blocks": 4, "zones": [_zone("a", SQUARE)]}, "mix_requires_profit"),
        ({"zones": [_zone("a", BOW_TIE)]}, "invalid_planting_zone"),
        ({"zones": [_zone("a", SQUARE), _zone("a", SHIFTED)]}, "invalid_planting_zone"),
        ({"zones": [_zone("a", SQUARE), _zone("b", SHIFTED)]}, "overlapping_planting_zones"),
        ({"crops": ["wheat"]}, "choose_scenario_cases_or_crops"),
        ({"irrigated": False}, "rainfed_with_supply"),
        ({"season_rain_mm": 200}, "use_daily_effective_rain_in_scenario"),
        ({"mix_blocks": 4, "energy_per_m3": None}, "mix_requires_declared_irrigation"),
    ],
)
def test_a_contradictory_scenario_is_refused_by_name(send, changes, reason):
    response = send(_changed(changes))
    assert response.status_code == 422 and reason in response.text


def test_two_zones_that_only_touch_are_both_screened(send):
    beside = [[2, 0], [4, 0], [4, 2], [2, 2], [2, 0]]
    response = send(_changed({"zones": [_zone("a", SQUARE), _zone("b", beside)]}))
    assert response.status_code == 200, response.text[:300]
    assert [z["zone_id"] for z in response.json()["comparison"][0]["zones"]] == ["a", "b"]


def _case(**changes):
    return {**example()["scenario"]["cases"][0], **changes}


@pytest.mark.parametrize(
    "changes,part,reason",
    [
        ({"cases": [_case(variety_id=None)]}, "missing", "variety"),
        ({"cases": [_case(crop="barley")]}, "conflicts", "variety_parent"),
        ({"supply": None}, "missing", "supply"),
        ({"goal": "npv"}, "missing", "orchard_cash_flow"),
        ({"surface_ece_ds_m": 40}, "limits", "germination"),
        ({"surface_ece_ds_m": None}, "missing", "germination_limit_or_surface"),
        ({"cases": [_case(crop="alfalfa", variety_id=None)]}, "missing", "multi_cut_season"),
        (
            {"cases": [_case(crop="date_palm", variety_id=None)]},
            "missing",
            "orchard_evidence",
        ),
        ({"days": [{"et0_mm": 0, "effective_rain_mm": 0}] * 120}, "missing", "zero_season_et"),
    ],
)
def test_a_missing_or_disputed_part_is_named_and_never_ranked(send, changes, part, reason):
    response = send(_changed(changes))
    assert response.status_code == 200, response.text[:300]
    out = response.json()
    row = out["comparison"][0]
    assert reason in row[part] and row["status"] != "CONDITIONAL"
    assert not out["comparison_order"] and not out["ranked"]


def _orchard(**changes):
    year = {
        "chill_hours": 180,
        "required_heat_met": True,
        "frost_at_bloom": False,
        "water_sufficient": True,
        "net_cash_flow": 70,
    }
    orchard = {
        "rootstock_compatible": True,
        "pollination_compatible": True,
        "required_chill_hours": 150,
        "climate_source": "synthetic",
        "years": [{"year": 2026, **year}, {"year": 2027, **year}],
        "establishment_cost": 100,
        "discount_rate": 0,
        **changes,
    }
    days = example()["scenario"]["days"] * 2
    grape = _case(crop="grape", variety_id="grape_razqi", orchard=orchard)
    return {"goal": "npv", "days": days, "cases": [grape]}


@pytest.mark.parametrize(
    "changes,part,reason",
    [
        (_orchard(pollination_compatible=False), "limits", "rootstock_or_pollination"),
        (_orchard(rootstock_compatible=False), "limits", "rootstock_or_pollination"),
        ({**_orchard(), "currency": None}, "missing", "currency"),
        ({"cases": [_case(orchard=_orchard()["cases"][0]["orchard"])]}, "conflicts", "annual_with"),
    ],
)
def test_an_orchard_is_not_ranked_over_its_own_faults(send, changes, part, reason):
    assert send(_changed(_orchard())).json()["comparison_order"] == [0]
    out = send(_changed(changes)).json()
    assert any(r.startswith(reason) for r in out["comparison"][0][part])
    assert not out["comparison_order"]


def test_the_water_goal_ranks_a_complete_case(send):
    out = send(_changed({"goal": "water"})).json()
    assert out["comparison_order"] == [0] and out["comparison"][0]["water"]["gross_m3"] > 0


def test_the_water_goal_puts_the_thriftier_case_first(monkeypatch):
    from types import SimpleNamespace

    from core import variety_suitability as planting

    used = iter([900, 300, 600])
    monkeypatch.setattr(
        planting,
        "_evaluate",
        lambda *_: {
            "status": "CONDITIONAL",
            "water": {"gross_m3": next(used), "daily_m3": []},
            "zones": [],
        },
    )
    scenario = SimpleNamespace(
        supply=None,
        cases=[SimpleNamespace(crop=c) for c in "abc"],
        goal="water",
        mix_blocks=None,
        source_ref="synthetic",
    )
    conditions = SimpleNamespace(irrigated=True, season_rain_mm=None)
    out = planting.compare_planting(scenario, conditions, dict.fromkeys("abc", {}), {})
    assert out["comparison_order"] == [1, 2, 0]


def test_a_field_without_a_water_proof_has_no_values(monkeypatch):
    import asyncio

    from api import irrigation_runtime_orchestrator as orchestrator
    from api.routers import crop_suitability

    async def nothing(conn, **asked):
        assert asked["raise_on_read_error"] is True
        return None

    monkeypatch.setattr(orchestrator, "_current_salinity_proof", nothing)
    water = asyncio.run(crop_suitability.read_water(None, "f", datetime.now(UTC)))
    assert water["status"] == "UNKNOWN" and not water["samples"]
    assert set(water["values"].values()) == {None}


def _split(fields=None, sources=None):
    from api.portfolio_allocation import PortfolioField, WaterSource, allocate_portfolio

    field = {"field_id": "a", "expected_margin": 10, "water_demand_m3": 100}
    return allocate_portfolio(
        [PortfolioField(**{**field, **f}) for f in fields or [{}]],
        [WaterSource(*s) for s in sources or [("well", 100)]],
    )


@pytest.mark.parametrize(
    "fields,sources,reason",
    [
        ([{}, {}], None, "duplicate_field_or_source"),
        (None, [("well", 1), ("well", 2)], "duplicate_field_or_source"),
        (None, [("well", -1)], "invalid_capacity"),
        (None, [("well", float("nan"))], "invalid_capacity"),
        (None, [("well", True)], "invalid_capacity"),
        ([{"water_demand_m3": -1}], None, "invalid_field"),
        ([{"expected_margin": float("inf")}], None, "invalid_field"),
        ([{"min_water_fraction": 1.5}], None, "invalid_field"),
        ([{"priority": True}], None, "invalid_field"),
    ],
)
def test_water_is_not_split_over_numbers_that_mean_nothing(fields, sources, reason):
    with pytest.raises(ValueError, match=reason):
        _split(fields, sources)


def test_a_well_can_be_empty():
    assert _split(sources=[("well", 0)])["unmet_fields"] == ["a"]


def test_the_land_the_water_can_serve_respects_the_seasonal_share():
    from core.variety_suitability import daily_budget

    def served(quota):
        days = 10
        return daily_budget(
            [5] * days, [0] * days, [1e6] * days, 2, 1, 0, 0, 0, quota, "2026-11-01"
        )

    # Two hectares ask 1000 m3 and the pump is never short.
    assert served(1000)["feasible_ha"] == pytest.approx(2)
    assert served(250)["feasible_ha"] == pytest.approx(0.5)
    assert served(250)["unserved_m3"] == pytest.approx(750)


def test_a_qualified_crop_comes_before_a_held_or_refused_one():
    from api.crop_suitability import FieldConditions, rank_crops

    order = {"PROVISIONAL": 0, "HOLD": 1, "REJECT": 2}
    mixed = overtaken = 0
    for ec in (0.5, 2, 4, 6, 8, 10):
        for temp in (12, 18, 24, 30):
            rows = rank_crops(FieldConditions(ph=7, ec_dsm=ec, temp_mean_c=temp, irrigated=True))[
                "ranked"
            ]
            seen = [order[row["decision"]] for row in rows]
            assert seen == sorted(seen), (ec, temp)
            mixed += len(set(seen)) > 1
            scores = [row["score"] or 0 for row in rows]
            overtaken += scores != sorted(scores, reverse=True)
    # The cases say something only where a held crop scores above a qualified one.
    assert mixed and overtaken


@pytest.mark.parametrize("water", ["UNKNOWN", "BLOCKED"])
def test_typed_numbers_never_stand_in_for_a_missing_farm_analysis(water):
    from api.routers import crop_suitability as router

    request = router.CropSuitabilityRequest(**example())
    typed = request.scenario
    assert typed.surface_ece_ds_m == 1 and typed.supply.sar == 1
    resolved = {
        "area_ha": 3,
        "irrigation_type": None,
        "sowing_date": None,
        "season_end": None,
        "surface": {"status": "UNKNOWN", "value": None},
        "water": {"status": water, "values": dict.fromkeys(router._ASSAYS, 0.2)},
    }
    out, holds, conflicts = router.apply_evidence(request, resolved)
    assert out.scenario.surface_ece_ds_m is None
    assert {getattr(out.scenario.supply, key) for key in router._ASSAYS} == {None}
    assert {"owner_surface", "owner_water"} <= set(holds) and not conflicts


def test_an_irrigated_plan_without_a_supply_waits_for_the_farms_water():
    from api.routers import crop_suitability as router

    payload = example()
    payload["scenario"]["supply"] = None
    resolved = {
        "area_ha": 3,
        "irrigation_type": None,
        "sowing_date": None,
        "season_end": None,
        "surface": {"status": "AVAILABLE", "value": 1},
        "water": {"status": "UNKNOWN", "values": {}},
    }
    _, holds, conflicts = router.apply_evidence(router.CropSuitabilityRequest(**payload), resolved)
    assert holds == ["owner_water"] and not conflicts
