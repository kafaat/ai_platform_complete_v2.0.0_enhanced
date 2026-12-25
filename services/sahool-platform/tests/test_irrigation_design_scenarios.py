"""Wave 2. Synthetic scenarios, never an approval or a measured well capacity."""

import json
import math

import pytest
from api.irrigation_engineering_workspace import (
    InteractiveIrrigationCalculationRequest,
    ReservoirBoosterNetworkRequest,
    calculate_interactive_irrigation_engineering,
    calculate_reservoir_booster_network,
)
from pydantic import ValidationError

pytestmark = pytest.mark.unit

DRAINAGE = dict(
    source_ref="survey:field-A",
    k_above_m_day=0.4,
    k_below_m_day=1.0,
    equivalent_depth_m=1.5,
    midpoint_head_m=0.5,
    recharge_mm_day=4,
)
RECIPE = dict(
    recipe_ref="recipe:trial",
    nitrogen_kg=16,
    injection_fraction=0.5,
    max_concentration_mg_l=60,
)
PUMP = dict(
    source_ref="test:step-B",
    duration_min=120,
    static_level_m=10,
    pumping_level_m=15,
    discharge_m3_h=75,
)


def interactive_request(*, system="drip", demand=None, **options):
    return InteractiveIrrigationCalculationRequest(
        specification=dict(
            tenant_id="tenant-A",
            field_id="field-A",
            system_id="system-A",
            name="trial",
            system_type=system,
            length_m=200,
            irrigated_area_ha=4,
            application_efficiency=0.9,
            design_flow_lps=20,
        ),
        water_demand=demand or dict(mode="manual", manual_net_depth_mm=10),
        **options,
    )


def interactive(**options):
    return calculate_interactive_irrigation_engineering(interactive_request(**options))


def test_drainage_is_an_evidence_bound_planning_estimate_independent_of_water_demand():
    baseline = interactive()
    result = interactive(drainage_design=DRAINAGE)
    data = result.hydraulics["drainage_design"]
    assert data["spacing_m"] == pytest.approx(math.sqrt(6.4 / 0.004))
    assert data["status"] == "planning_estimate"
    assert data["inputs"] == DRAINAGE
    assert data["execution_authorized"] is False
    assert result.calculations == baseline.calculations
    assert result.water_demand == baseline.water_demand
    # Captured for this same request on main @37a6a095, before optional diagnostics.
    assert (
        baseline.content_digest
        == "7e7d4d8bda1668b5644140e7dd2e531f77693fb65d0de7d256fdf0f30e2624bd"
    )
    assert "drainage_design" not in baseline.hydraulics
    other = interactive(drainage_design={**DRAINAGE, "source_ref": "survey:another"})
    assert len({r.content_digest for r in (baseline, result, other)}) == 3


def test_window_uses_unrounded_water_without_changing_irrigation_or_recommending_a_dose():
    baseline = interactive()
    result = interactive(fertigation_scenario=RECIPE, drainage_design=DRAINAGE)
    data = result.water_demand["fertigation_scenario"]
    assert data["injection_water_m3"] == pytest.approx(200 / 0.9)
    assert data["concentration_mg_l"] == pytest.approx(72)
    assert data["whole_irrigation_average_mg_l"] == pytest.approx(36)
    assert data["exceeds_declared_limit"] is True
    assert data["execution_authorized"] is False
    assert data["recipe_ref"] == RECIPE["recipe_ref"]
    assert "dose_now_kg_n" not in data
    assert result.calculations == baseline.calculations
    assert result.feasibility == baseline.feasibility
    assert result.content_digest != interactive(drainage_design=DRAINAGE).content_digest
    assert (
        result.content_digest
        != interactive(
            drainage_design=DRAINAGE, fertigation_scenario={**RECIPE, "recipe_ref": "recipe:B"}
        ).content_digest
    )


def test_missing_concentration_limit_is_never_an_implicit_pass():
    recipe = {**RECIPE, "max_concentration_mg_l": None}
    data = interactive(fertigation_scenario=recipe).water_demand["fertigation_scenario"]
    assert data["exceeds_declared_limit"] is None
    assert data["execution_authorized"] is False


@pytest.mark.parametrize(
    "kwargs,reason",
    [
        ({"system": "center_pivot"}, "unsupported_system"),
        (
            {"demand": {"mode": "sahool", "soil": {"depletion_mm": 0}}},
            "no_water_need",
        ),
    ],
)
def test_never_invent_water_or_apply_drip_assumptions_to_a_pivot(kwargs, reason):
    baseline = interactive(**kwargs)
    result = interactive(**kwargs, fertigation_scenario=RECIPE)
    data = result.water_demand["fertigation_scenario"]
    assert data["reason"] == reason
    assert data["status"] == "not_evaluated"
    assert data["concentration_mg_l"] is None
    assert data["execution_authorized"] is False
    assert result.calculations == baseline.calculations


@pytest.mark.parametrize(
    "changes",
    [
        {"recipe_ref": "  "},
        {"nitrogen_kg": True},
        {"nitrogen_kg": float("inf")},
        {"nitrogen_kg": -1},
        {"nitrogen_kg": 1e308},
        {"injection_fraction": 0},
        {"injection_fraction": 1.01},
        {"injection_fraction": 5e-324},
        {"max_concentration_mg_l": 0},
        {"execution_authorized": True},
    ],
)
def test_invalid_or_unrepresentable_nutrients_never_reach_output(changes):
    with pytest.raises(ValueError):
        interactive(fertigation_scenario={**RECIPE, **changes})


@pytest.mark.parametrize(
    "changes", [{"source_ref": ""}, {"recharge_mm_day": False}, {"equivalent_depth_m": None}]
)
def test_bad_drainage_input_cannot_be_substituted(changes):
    with pytest.raises(ValidationError):
        interactive(drainage_design={**DRAINAGE, **changes})


def network_request(measurement):
    return ReservoirBoosterNetworkRequest(
        tenant_id="tenant-A",
        field_id="field-A",
        required_gross_volume_m3=100,
        wells=[
            dict(well_id="well:A", available_flow_m3_h=11),
            dict(well_id="well:B", available_flow_m3_h=21, pumping_test=measurement),
        ],
        reservoir=dict(
            reservoir_id="r",
            capacity_m3=500,
            current_volume_m3=400,
            minimum_operating_volume_m3=100,
        ),
        booster=dict(pump_id="p", design_flow_m3_h=80),
        segments=[
            dict(
                segment_id="line",
                from_node="r",
                to_node="end",
                length_m=50,
                internal_diameter_mm=200,
            )
        ],
    )


def network(measurement):
    return calculate_reservoir_booster_network(network_request(measurement))


def test_untested_well_has_no_result_and_test_does_not_change_supply():
    baseline = network(None)
    result = network(PUMP)
    reports = result.reservoir_balance["pumping_tests"]
    assert list(reports) == ["well:B"]
    assert reports["well:B"]["drawdown_m"] == 5
    assert reports["well:B"]["specific_capacity_m3_h_per_m"] == 15
    assert reports["well:B"]["sustainable_yield_m3_h"] is None
    assert reports["well:B"]["source_ref"] == PUMP["source_ref"]
    assert result.reservoir_balance["well_inflow_m3_h"] == 32
    assert result.booster == baseline.booster
    assert result.content_digest != baseline.content_digest


@pytest.mark.parametrize(
    "changes",
    [
        {"static_level_m": True},
        {"discharge_m3_h": True},
        {"duration_min": 0},
        {"pumping_level_m": 9},
        {"source_ref": ""},
    ],
)
def test_invalid_well_measurements_are_rejected(changes):
    with pytest.raises(ValidationError):
        network({**PUMP, **changes})


@pytest.fixture
def client():
    # Keep the actual permission and tenant checks. Only the identity provider is local.
    from api.platform_runtime import get_current_user
    from api.routers.irrigation_engineering import router
    from core.canonical_schemas import UserSchema
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: UserSchema(
        user_id="42", tenant_id="tenant-A", role="owner", name_ar="اختبار"
    )
    with TestClient(app) as session:
        yield session


def test_http_survey_response_and_tenant_boundary(client):
    url = "/api/v1/irrigation/engineering/interactive-calculate"
    body = interactive_request(drainage_design=DRAINAGE, fertigation_scenario=RECIPE).model_dump(
        mode="json"
    )
    response = client.post(url, json=body)
    assert response.status_code == 200
    assert response.json()["hydraulics"]["drainage_design"]["spacing_m"] == 40
    assert response.json()["water_demand"]["fertigation_scenario"][
        "concentration_mg_l"
    ] == pytest.approx(72)
    body["specification"]["tenant_id"] = "tenant-B"
    assert client.post(url, json=body).status_code == 403
    body["specification"]["tenant_id"] = "tenant-A"
    body["fertigation_scenario"]["injection_fraction"] = 0
    assert client.post(url, json=body).status_code == 422


def test_http_network_response_and_tenant_boundary(client):
    url = "/api/v1/irrigation/engineering/network-calculate"
    body = network_request(PUMP).model_dump(mode="json")
    response = client.post(url, json=body)
    assert response.status_code == 200
    tests = response.json()["reservoir_balance"]["pumping_tests"]
    assert list(tests) == ["well:B"]
    assert tests["well:B"]["specific_capacity_m3_h_per_m"] == 15
    body["tenant_id"] = "tenant-B"
    assert client.post(url, json=body).status_code == 403
    body["tenant_id"] = "tenant-A"
    body["wells"][1]["pumping_test"]["duration_min"] = False
    assert client.post(url, json=body).status_code == 422


@pytest.mark.parametrize(
    "path",
    [
        "specification.application_efficiency",
        "specification.irrigated_area_ha",
        "water_demand.manual_net_depth_mm",
        "water_demand.crop.kc",
        "water_demand.soil.depletion_mm",
        "water_demand.soil.taw_mm",
        "water_demand.weather.et0_mm_day",
        "water_demand.weather.forecast_days",
        "water_demand.weather.effective_rain_mm",
    ],
)
def test_boolean_is_not_a_measurement_of_the_water_carrying_nutrients(path):
    body = interactive_request(fertigation_scenario=RECIPE).model_dump(mode="json")
    parent = body
    *keys, field = path.split(".")
    for key in keys:
        parent = parent[key]
    parent[field] = True
    with pytest.raises(ValidationError):
        InteractiveIrrigationCalculationRequest.model_validate(body)


def _changed(body, path, raw):
    """The body as JSON text with ``raw`` at ``path``: 1e400 and NaN have no JSON encoder."""
    parent = body
    *keys, field = path.split(".")
    for key in keys:
        parent = parent[int(key) if key.isdigit() else key]
    parent[field] = "@raw@"
    return json.dumps(body).replace('"@raw@"', raw)


INTERACTIVE_URL = "/api/v1/irrigation/engineering/interactive-calculate"
NETWORK_URL = "/api/v1/irrigation/engineering/network-calculate"


_FLOWS = [
    (INTERACTIVE_URL, "specification.design_flow_lps"),
    (NETWORK_URL, "booster.design_flow_m3_h"),
]
_DIAMETERS = [
    (INTERACTIVE_URL, "specification.mainline_internal_diameter_mm"),
    (NETWORK_URL, "segments.0.internal_diameter_mm"),
]


@pytest.mark.parametrize(
    "url, path, raw",
    [
        (*where, raw)
        for where in (*_FLOWS, *_DIAMETERS)
        for raw in ("1e300", "NaN", "Infinity", "1e400")
    ]
    # A bore so small that its power is zero: a division by zero.
    + [(*where, raw) for where in _DIAMETERS for raw in ("1e-70", "1e-300")],
)
def test_a_number_no_pipe_can_have_is_refused_not_a_server_error(client, url, path, raw):
    if url == INTERACTIVE_URL:
        body = interactive_request().model_dump(mode="json")
        body["specification"].update(
            design_flow_lps=5, mainline_internal_diameter_mm=100, mainline_length_m=100
        )
    else:
        body = network_request(PUMP).model_dump(mode="json")
    answer = client.post(
        url, content=_changed(body, path, raw), headers={"Content-Type": "application/json"}
    )
    assert answer.status_code == 422, answer.text


@pytest.mark.parametrize("raw", ["1e300", "1e-70"])
def test_the_plain_calculator_refuses_such_a_bore_too(client, raw):
    asked = interactive_request().model_dump(mode="json")
    body = {"specification": asked["specification"], "water_demand": {"net_depth_mm": 10}}
    body["specification"].update(
        design_flow_lps=5, mainline_internal_diameter_mm=100, mainline_length_m=100
    )
    url = "/api/v1/irrigation/engineering/calculate"
    assert client.post(url, json=body).status_code == 200
    answer = client.post(
        url,
        content=_changed(body, "specification.mainline_internal_diameter_mm", raw),
        headers={"Content-Type": "application/json"},
    )
    assert answer.status_code == 422, answer.text
