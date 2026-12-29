"""Authenticated, non-authoritative comparisons. All inputs are synthetic."""

from copy import deepcopy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests_v9.sahool_platform_path import ensure_platform_path

ensure_platform_path()

pytestmark = pytest.mark.unit


@pytest.fixture
def post():
    from api.platform_runtime import get_current_user
    from api.routers.crop_suitability import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    url = "/api/v1/crop-suitability"

    def send(payload, code=200):
        response = client.post(url, json=payload)
        assert response.status_code == code, response.text[:400]
        return response.json()

    send({"ph": 7, "ec_dsm": 1}, 401)
    app.dependency_overrides[get_current_user] = lambda: object()
    return send


def example():
    supply = dict(
        flow_m3_h=120,
        network_m3_h=130,
        hours_per_day=12,
        seasonal_m3=300000,
        efficiency=0.85,
        ecw_ds_m=1,
        sar=1,
        boron_mg_l=0.1,
        chloride_mg_l=25,
    )
    case = dict(
        crop="wheat",
        variety_id="wheat_aziz",
        max_ecw_ds_m=2,
        max_boron_mg_l=1,
        max_chloride_mg_l=50,
        risk_review="clear",
        sales_per_ha=1000,
        costs_per_ha=100,
    )
    return dict(
        ph=7,
        ec_dsm=1,
        temp_mean_c=20,
        irrigated=True,
        scenario=dict(
            area_ha=1,
            start_date="2026-11-01",
            initial_store_mm=0,
            storage_mm=30,
            source_ref="synthetic",
            root_zone_confirmed=True,
            drainage_verified=True,
            surface_ece_ds_m=1,
            leaching_fraction=0,
            supply=supply,
            goal="profit",
            currency="YER",
            energy_per_m3=0.1,
            cases=[case],
            days=[dict(et0_mm=5, effective_rain_mm=0) for _ in range(120)],
        ),
    )


def test_review_only_and_daily_calendar(post):
    out = post(example())
    assert out["decision"] == "HOLD" and out["display_only"] and not out["ranked"]
    row = out["comparison"][0]
    assert row["status"] == "CONDITIONAL" and row["water"]["peak_m3"] == pytest.approx(
        5 * 1.15 * 10 / 0.85
    )
    assert len(row["water"]["monthly_m3"]) == 4
    assert row["economics"]["margin"] == pytest.approx(900 - 0.1 * row["water"]["gross_m3"])


def test_reference_yield_never_cancels_an_establishment_limit(post):
    payload = example()
    payload.update(ec_dsm=6.4)
    payload["scenario"]["surface_ece_ds_m"] = 5
    row = post(payload)["comparison"][0]
    assert row["relative_yield_salinity_only_pct"] == pytest.approx(97.16)
    assert row["status"] == "EXCLUDED" and "germination" in row["limits"]


@pytest.mark.parametrize(
    "change,status",
    [
        ({"seasonal_m3": 0}, "EXCLUDED"),
        ({"hours_per_day": 0}, "EXCLUDED"),
        ({"sar": None}, "UNKNOWN"),
        ({"boron_mg_l": None}, "UNKNOWN"),
        ({"chloride_mg_l": 55}, "EXCLUDED"),
        ({"network_m3_h": 1}, "EXCLUDED"),
    ],
)
def test_profit_cannot_replace_water(post, change, status):
    p = example()
    p["scenario"]["supply"].update(change)
    out = post(p)
    assert out["comparison"][0]["status"] == status and not out["comparison_order"]


def test_incomplete_or_conflicting_input(post):
    p = example()
    p["scenario"]["days"].pop()
    assert post(p)["comparison"][0]["status"] == "UNKNOWN"
    p = example()
    p["scenario"]["cases"][0]["variety_id"] = "barley_bakkur"
    assert post(p)["comparison"][0]["status"] == "CONFLICT"
    for bad in (-1, True, "NaN"):
        p = example()
        p["scenario"]["days"][0]["et0_mm"] = bad
        post(p, 422)


def test_zones_are_screened_individually(post):
    p = example()
    p["scenario"]["zones"] = [
        dict(zone_id="A", polygon=[[0, 0], [1, 0], [1, 1], [0, 1]], ph=7, ece_ds_m=1),
        dict(zone_id="B", polygon=[[1, 0], [2, 0], [2, 1], [1, 1]], ph=7, ece_ds_m=12),
    ]
    out = post(p)
    assert [z["status"] for z in out["zones"]] == ["CONDITIONAL", "EXCLUDED"]
    assert out["comparison"][0]["status"] == "EXCLUDED"
    p["scenario"]["zones"][1]["polygon"] = deepcopy(p["scenario"]["zones"][0]["polygon"])
    post(p, 422)


def test_pump_examples_and_carry_over():
    from core.variety_suitability import daily_budget

    for area, flow, hours, eff, deficit, maximum in [
        (100, 120, 12, 0.85, 5618.823529, 20.4),
        (2, 15, 8, 0.75, 40, 1.5),
    ]:
        out = daily_budget([6], [0], [flow * hours], area, eff, 0, 0, 0, 1e6, "2026-10-01")
        assert out["peak_deficit_m3"] == pytest.approx(deficit)
        assert out["feasible_ha"] == pytest.approx(maximum)
    out = daily_budget([0, 5, 5], [9, 0, 0], [0, 0, 50], 1, 1, 0, 5, 0, 50, "2026-10-01")
    assert out["gross_m3"] == 50 and out["peak_deficit_m3"] == 0


@pytest.mark.parametrize("value", [None, -50, 99])
def test_temperature_required(post, value):
    p = example()
    p["temp_mean_c"] = value
    assert not post(p)["comparison_order"]


def test_bad_drainage_and_high_sar_independently_block(post):
    p = example()
    s = p["scenario"]
    s["drainage_verified"] = False
    assert not post(p)["comparison_order"]
    s["drainage_verified"] = True
    s["supply"].update(sar=50, ecw_ds_m=6)
    s["cases"][0]["max_ecw_ds_m"] = 7
    assert not post(p)["comparison_order"]


def test_missing_climate_does_not_hide_hard_violations(post):
    p = example()
    s = p["scenario"]
    s["days"].pop()
    s["supply"]["boron_mg_l"] = 10
    s["root_zone_confirmed"] = False
    p["ph"] = 13
    row = post(p)["comparison"][0]
    assert set(row["limits"]) >= {"boron_mg_l", "governing_soil"}


def test_inconsistent_rain(post):
    p = example()
    p.update(irrigated=False, season_rain_mm=0)
    s = p["scenario"]
    s["supply"] = None
    for d in s["days"]:
        d["effective_rain_mm"] = 6
    post(p, 422)


def test_separate_price_water_and_return_goals_and_outage(post):
    p = example()
    s = p["scenario"]
    s["cases"].append({**s["cases"][0], "variety_id": "wheat_local_highland", "sales_per_ha": 2500})
    assert post(p)["comparison_order"] == [1, 0]
    s["goal"] = "return_per_m3"
    assert post(p)["comparison_order"] == [1, 0]
    s["cases"][0]["seasonal_ky"] = 1
    s["days"][50]["pumping_hours"] = 0
    out = post(p)
    assert not out["comparison_order"]
    assert out["comparison"][0]["water"]["relative_yield_water_only_pct"] < 100


def test_orchard_requires_each_year_and_never_promotes_a_bad_frost_year(post):
    p = example()
    s = p["scenario"]
    s["goal"] = "npv"
    s["days"] *= 2
    years = [
        dict(
            year=2026 + i,
            chill_hours=180,
            required_heat_met=True,
            frost_at_bloom=False,
            water_sufficient=True,
            net_cash_flow=70,
        )
        for i in range(2)
    ]
    s["cases"][0].update(
        crop="grape",
        variety_id="grape_razqi",
        orchard=dict(
            rootstock_compatible=True,
            pollination_compatible=True,
            required_chill_hours=150,
            climate_source="synthetic",
            years=years,
            establishment_cost=100,
            discount_rate=0,
        ),
    )
    out = post(p)
    assert out["comparison_order"] == [0] and out["comparison"][0]["orchard"]["npv"] == 40
    years[1]["frost_at_bloom"] = True
    assert not post(p)["comparison_order"]
    years[1]["year"] = 2029
    assert post(p)["comparison"][0]["status"] == "CONFLICT"


def test_legacy_zero_component_is_not_a_crop_knockout(post):
    for ec, expected in [(6, "HOLD"), (6.4, "HOLD"), (10, "HOLD"), (10.01, "REJECT")]:
        result = post(dict(ph=7, ec_dsm=ec, irrigated=True, temp_mean_c=20, crops=["wheat"]))
        assert result["ranked"][0]["decision"] == expected
        assert result["ranked"][0]["factors"]["salinity"] == 0


def test_profit_mix_respects_peak_and_remaining_quota(post):
    p = example()
    s = p["scenario"]
    s["mix_blocks"] = 4
    s["cases"].append({**s["cases"][0], "variety_id": "wheat_local_highland", "sales_per_ha": 2500})
    s["supply"]["seasonal_m3"] = 3100
    out = post(p)
    assert not out["comparison_order"]
    mix = out["mix"]
    assert mix["case_ha"] == [0, 0.5]
    assert mix["gross_m3"] <= 3100 and mix["unplanted_ha"] == 0.5
    s["cases"][1]["risk_review"] = "blocked"
    assert post(p)["mix"]["case_ha"] == [0.5, 0]
    s["days"][40]["pumping_hours"] = 0
    assert post(p)["mix"]["unplanted_ha"] == 1


@pytest.mark.parametrize(
    "crop,ph,decision",
    [("date_palm", 8.7, "REJECT"), ("sorghum", 5.3, "REJECT"), ("wheat", 5.5, "HOLD")],
)
def test_governing_card_ph_precedes_weighted_ranking(post, crop, ph, decision):
    row = post(dict(ph=ph, ec_dsm=1, temp_mean_c=20, irrigated=True, crops=[crop]))["ranked"][0]
    assert row["decision"] == decision


def test_exact_quota_not_lost_to_floating_point(post):
    p = example()
    s = p["scenario"]
    s["mix_blocks"] = 4
    s["supply"].update(efficiency=0.75, seasonal_m3=6895)
    result = post(p)
    assert result["comparison_order"] == [0] and result["mix"]["case_ha"] == [1]


def test_no_revenue_or_energy_claim_for_an_unserved_crop(post):
    p = example()
    p["scenario"]["supply"]["seasonal_m3"] = 0
    assert post(p)["comparison"][0]["economics"] is None


def _row(post, **changes):
    """One wheat case with dotted changes, e.g. ``{"scenario.supply.sar": 9}``."""
    payload = example()
    for path, value in changes.items():
        *parents, last = path.split("__")
        node = payload
        for key in parents:
            node = node[int(key)] if key.isdigit() else node[key]
        node[last] = value
    out = post(payload)
    return out, out["comparison"][0]


@pytest.mark.parametrize(
    "changes,reason",
    [
        (
            {"scenario__supply__ecw_ds_m": 3.5, "scenario__cases__0__max_ecw_ds_m": 9},
            "severe_ecw_review",
        ),
        ({"scenario__supply__sar": 19, "scenario__supply__ecw_ds_m": 2}, "sodicity_review"),
        ({"scenario__supply__sar": 12, "scenario__supply__ecw_ds_m": 2}, "infiltration_review"),
        ({"scenario__leaching_fraction": 0.2, "scenario__drainage_verified": None}, "drainage"),
        ({"scenario__start_date": "2026-06-01"}, "planting_window"),
        ({"scenario__root_zone_confirmed": False}, "root_zone_measurements"),
        ({"scenario__root_zone_confirmed": False}, "yield_curve"),
        ({"scenario__cases__0__risk_review": "unknown"}, "stage_risk"),
    ],
)
def test_each_unresolved_input_holds_the_case(post, changes, reason):
    out, row = _row(post, **changes)
    assert reason in row["missing"] and row["status"] != "CONDITIONAL"
    assert not out["comparison_order"]


def test_severe_infiltration_and_zero_reference_yield_exclude(post):
    out, row = _row(post, scenario__supply__sar=20, scenario__supply__ecw_ds_m=0.3)
    assert "infiltration" in row["limits"] and not out["comparison_order"]
    out, row = _row(post, ec_dsm=30)
    assert row["relative_yield_salinity_only_pct"] == 0
    assert "salinity_zero_reference" in row["limits"] and not out["comparison_order"]


def test_mix_gives_no_land_to_an_unknown_or_disputed_case(post):
    for change in ({"risk_review": "unknown"}, {"risk_review": "conflict"}):
        payload = example()
        payload["scenario"]["mix_blocks"] = 4
        payload["scenario"]["cases"][0].update(change)
        assert post(payload)["mix"] is None


def test_mix_is_bounded_by_the_network_not_only_by_the_pump(post):
    payload = example()
    payload["scenario"]["mix_blocks"] = 4
    assert post(payload)["mix"]["case_ha"] == [1]
    peak = post(example())["comparison"][0]["water"]["peak_m3"]
    payload["scenario"]["supply"]["network_m3_h"] = peak / 12 / 2  # half the peak day
    assert 0 < post(payload)["mix"]["case_ha"][0] <= 0.5


def test_crop_age_starts_at_one_and_leaching_is_pumped():
    from core.engines.fao56 import kc_for_age
    from core.season_phenology import crop_kc_profile
    from core.variety_suitability import daily_budget

    profile = crop_kc_profile("wheat")
    ages = [kc_for_age(profile, i)[0] for i in range(1, profile.total_season_days + 1)]
    payload = example()
    from api.api_models import CropSuitabilityRequest
    from core.variety_suitability import _water

    req = CropSuitabilityRequest.model_validate(payload)
    water = _water(req.scenario, req.scenario.cases[0], True, [], [])
    assert water["etc_mm"] == pytest.approx(5 * sum(ages))
    assert water["daily_m3"][0] == pytest.approx(5 * ages[0] * 10 / 0.85)
    plain, leached = (
        daily_budget([10], [0], [1e6], 1, 0.8, 0, 0, share, 1e6, "2026-11-01")["gross_m3"]
        for share in (0, 0.2)
    )
    assert leached == pytest.approx(plain / 0.8)


def test_daily_gaps_within_tolerance_do_not_break_the_ranking(post):
    """Each day's rounding gap is accepted. Their sum over the season must not remove the
    economics of a case that still counts as served."""
    peak = post(example())["comparison"][0]["water"]["peak_m3"]
    out, row = _row(post, scenario__supply__flow_m3_h=(peak - 9e-9) / 12)
    assert row["status"] == "CONDITIONAL" and row["economics"]
    assert out["comparison_order"] == [0]


def _orchard(flows, **changes):
    from types import SimpleNamespace

    from core.variety_suitability import Orchard
    from core.variety_suitability import _orchard as judge

    orchard = Orchard(
        rootstock_compatible=True,
        pollination_compatible=True,
        required_chill_hours=changes.pop("required", 300),
        climate_source="synthetic",
        establishment_cost=100,
        discount_rate=0,
        years=[
            dict(
                year=2026 + i,
                chill_hours=1000,
                required_heat_met=True,
                frost_at_bloom=False,
                water_sufficient=True,
                net_cash_flow=flow,
            )
            for i, flow in enumerate(flows)
        ],
    )
    from datetime import date

    scenario = SimpleNamespace(currency="YER", start_date=date(2026, 1, 1))
    conflicts = []
    card = {"thermal": {"chilling_hours_required": 300}}
    out = judge(scenario, SimpleNamespace(orchard=orchard), card, [], [], conflicts)
    return out, conflicts


def test_an_orchard_is_paid_back_only_if_it_stays_so():
    assert _orchard([200, -500])[0]["discounted_payback_years"] is None
    assert _orchard([200, -150, 80])[0]["discounted_payback_years"] == 3
    assert _orchard([60, 60, 10])[0]["discounted_payback_years"] == 2


def test_a_chill_need_below_the_card_is_a_conflict():
    assert "chill_requirement" in _orchard([200, 200], required=100)[1]
    assert not _orchard([200, 200])[1]


def test_npv_is_not_compared_across_horizons():
    from types import SimpleNamespace

    from core import variety_suitability as v

    def case(years):
        return SimpleNamespace(
            crop="grape", orchard=SimpleNamespace(years=[0] * years, discount_rate=0.1)
        )

    scenario = SimpleNamespace(supply=None, cases=[case(10), case(20)], goal="npv", mix_blocks=None)
    row = dict(status="CONDITIONAL", water=None, orchard={"npv": 1}, zones=[])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(v, "_evaluate", lambda *a: dict(row))
        with pytest.raises(ValueError, match="incomparable_npv"):
            v.compare_planting(
                scenario, SimpleNamespace(irrigated=True, season_rain_mm=None), {"grape": {}}, {}
            )
