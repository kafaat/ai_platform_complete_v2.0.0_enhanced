import math

import pytest
from api.canonical_hydraulic_capability import (
    build_canonical_hydraulic_capability,
    hydraulic_capability_to_mpc_constraints,
)

pytestmark = pytest.mark.unit


def _build(segments, requested=20.0, *, fallback_efficiency=None):
    return build_canonical_hydraulic_capability(
        tenant_id="synthetic-tenant",
        project_id="farm180",
        well_capability={
            "status": "verified",
            "operational_eligible": True,
            "well_id": "w1",
            "maximum_flow_lps": 60.0,
        },
        pump={
            "pump_id": "p1",
            "certification_status": "certified",
            "motor_efficiency": 0.92,
            "pump_efficiency": fallback_efficiency,
            "curve_points": [
                {"flow_lps": 10.0, "head_m": 90.0, "efficiency": 0.68},
                {"flow_lps": 65.0, "head_m": 70.0, "efficiency": 0.72},
            ],
        },
        segments=segments,
        target={
            "target_asset_id": "pivot-1",
            "required_inlet_pressure_bar": 2.0,
            "elevation_gain_m": 0.0,
            "requested_flow_lps": requested,
        },
    )


def _pipe(diameter, velocity):
    return {
        "length_m": 10.0,
        "internal_diameter_mm": diameter,
        "absolute_roughness_mm": 0.01,
        "minor_loss_k": 0.0,
        "pressure_rating_bar": 16.0,
        "maximum_velocity_m_s": velocity,
        "certification_status": "certified",
    }


def test_published_mpc_cap_includes_pipe_velocity():
    result = _build([_pipe(200.0, 1.0)])
    assert result.operational_eligible
    limit = math.pi * 0.2**2 / 4 * 1000
    assert result.maximum_deliverable_flow_lps == pytest.approx(limit, abs=1e-6)
    constraints = hydraulic_capability_to_mpc_constraints(result)
    assert constraints["maximum_deliverable_flow_lps"] == pytest.approx(limit, abs=1e-6)


def test_unequal_pipes_use_their_own_limits():
    result = _build([_pipe(200.0, 1.0), _pipe(100.0, 4.0)])
    assert result.operational_eligible
    assert result.maximum_deliverable_flow_lps == pytest.approx(
        math.pi * 0.2**2 / 4 * 1000, abs=1e-6
    )


def test_request_above_pipe_capacity_cannot_be_authorized():
    result = _build([_pipe(200.0, 1.0)], requested=40.0)
    assert not result.operational_eligible
    assert "MAINLINE_VELOCITY_TOO_HIGH" in result.blocking_reasons
    assert result.maximum_deliverable_flow_lps < 40.0
    assert hydraulic_capability_to_mpc_constraints(result)["status"] == "blocked"


def test_missing_commissioned_velocity_limit_blocks():
    segment = _pipe(200.0, 1.0)
    del segment["maximum_velocity_m_s"]
    result = _build([segment])
    assert result == {"status": "blocked", "reason": "certified_mainline_velocity_limit_required"}


def test_velocity_envelope_below_pump_operating_range_blocks():
    result = _build([_pipe(100.0, 0.5)])
    assert result == {
        "status": "blocked",
        "reason": "mainline_velocity_limit_outside_pump_operating_range",
    }


@pytest.mark.parametrize("reverse", [False, True])
def test_distinct_pipe_caps_select_the_lowest_in_either_order(reverse):
    pipes = [_pipe(200.0, 1.0), _pipe(100.0, 3.0)]
    if reverse:
        pipes.reverse()
    limit = math.pi * 0.1**2 / 4 * 3 * 1000
    result = _build(pipes)
    assert result.operational_eligible
    assert result.maximum_deliverable_flow_lps == pytest.approx(limit, abs=1e-6)


@pytest.mark.parametrize("requested", [0.0, 5.0])
def test_request_below_certified_pump_minimum_blocks_even_with_fallback_efficiency(requested):
    assert _build([_pipe(200.0, 1.0)], requested=requested, fallback_efficiency=0.70) == {
        "status": "blocked",
        "reason": "requested_flow_below_pump_operating_range",
    }


@pytest.mark.parametrize("version", ["hydraulic-capability/1.0.0", None])
def test_mpc_constraints_require_requalification_of_stale_or_unversioned_products(version):
    capability = _build([_pipe(200.0, 1.0)]).to_dict()
    capability["maximum_deliverable_flow_lps"] = 60.0
    if version is None:
        del capability["product_version"]
    else:
        capability["product_version"] = version
    assert hydraulic_capability_to_mpc_constraints(capability) == {
        "status": "blocked",
        "reason": "canonical_hydraulic_capability_requalification_required",
        "blocking_reasons": ["hydraulic_capability_product_version_mismatch"],
    }
