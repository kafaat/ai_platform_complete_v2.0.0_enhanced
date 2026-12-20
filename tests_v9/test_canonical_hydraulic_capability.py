import pytest
from api.canonical_hydraulic_capability import (
    build_canonical_hydraulic_capability,
    hydraulic_capability_to_mpc_constraints,
)


def _well():
    return {
        "status": "verified",
        "operational_eligible": True,
        "well_id": "well-1",
        "maximum_flow_lps": 60.0,
        "capability_digest": "a" * 64,
    }


def _pump():
    return {
        "pump_id": "pump-1",
        "certification_status": "certified",
        "motor_efficiency": 0.92,
        "curve_digest": "b" * 64,
        "curve_points": [
            {"flow_lps": 10.0, "head_m": 90.0, "efficiency": 0.68},
            {"flow_lps": 30.0, "head_m": 75.0, "efficiency": 0.78},
            {"flow_lps": 50.0, "head_m": 55.0, "efficiency": 0.72},
            {"flow_lps": 65.0, "head_m": 35.0, "efficiency": 0.60},
        ],
    }


def _segments():
    return [
        {
            "segment_id": "seg-1",
            "length_m": 900.0,
            "internal_diameter_mm": 200.0,
            "absolute_roughness_mm": 0.01,
            "minor_loss_k": 3.0,
            "pressure_rating_bar": 10.0,
            "maximum_velocity_m_s": 2.5,
            "certification_status": "certified",
            "segment_digest": "c" * 64,
        }
    ]


def test_builds_verified_hydraulic_capability():
    out = build_canonical_hydraulic_capability(
        tenant_id="t1",
        project_id="p1",
        well_capability=_well(),
        pump=_pump(),
        segments=_segments(),
        target={
            "target_asset_id": "pivot-1",
            "required_inlet_pressure_bar": 2.0,
            "elevation_gain_m": 8.0,
            "requested_flow_lps": 30.0,
            "terrain_profile_digest": "d" * 64,
        },
    )
    assert out.status == "verified"
    assert out.maximum_deliverable_flow_lps >= 30.0
    assert out.terminal_pressure_bar >= 2.0
    assert len(out.capability_digest) == 64
    constraints = hydraulic_capability_to_mpc_constraints(out)
    assert constraints["status"] == "available"


def test_blocks_uncertified_curve():
    pump = _pump()
    pump["certification_status"] = "draft"
    out = build_canonical_hydraulic_capability(
        tenant_id="t1",
        project_id="p1",
        well_capability=_well(),
        pump=pump,
        segments=_segments(),
        target={
            "target_asset_id": "x",
            "required_inlet_pressure_bar": 2.0,
            "elevation_gain_m": 0.0,
        },
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "certified_pump_curve_required"


def test_blocks_requested_flow_above_capability():
    out = build_canonical_hydraulic_capability(
        tenant_id="t1",
        project_id="p1",
        well_capability=_well(),
        pump=_pump(),
        segments=_segments(),
        target={
            "target_asset_id": "pivot-1",
            "required_inlet_pressure_bar": 5.0,
            "elevation_gain_m": 20.0,
            "requested_flow_lps": 60.0,
        },
    )
    assert out.status == "blocked"
    assert "REQUESTED_FLOW_EXCEEDS_HYDRAULIC_CAPABILITY" in out.blocking_reasons


pytestmark = pytest.mark.unit


def _evaluate(*, pump=None, segment=None, requested=30.0, well=None):
    return build_canonical_hydraulic_capability(
        tenant_id="t1",
        project_id="p1",
        well_capability=well or _well(),
        pump=pump or _pump(),
        segments=[segment or _segments()[0]],
        target={
            "target_asset_id": "pivot-1",
            "required_inlet_pressure_bar": 2.0,
            "elevation_gain_m": 8.0,
            "requested_flow_lps": requested,
        },
    )


@pytest.mark.parametrize(
    "change",
    [
        {"flow_lps": 10.0},
        {"flow_lps": float("inf")},
        {"head_m": None},
        {"head_m": 95.0},
        {"efficiency": 1.2},
        {"efficiency": False},
        {"efficiency": None},
    ],
)
def test_bad_curve_cannot_be_interpolated_around_or_masked_by_fallback(change):
    pump = _pump()
    pump["pump_efficiency"] = 0.7
    pump["curve_points"][1].update(change)
    result = _evaluate(pump=pump)
    assert hydraulic_capability_to_mpc_constraints(result)["status"] == "blocked"


@pytest.mark.parametrize("bad", [True, float("nan"), -1, "10"])
def test_bad_minor_loss_is_not_zero_or_a_pressure_gain(bad):
    assert _evaluate(segment=_segments()[0] | {"minor_loss_k": bad})["status"] == "blocked"


@pytest.mark.parametrize("bad", [False, float("inf"), "30", 10**400])
def test_invalid_request_never_defaults_to_maximum_capacity(bad):
    assert _evaluate(requested=bad)["status"] == "blocked"


def test_reversed_curve_interpolates_in_lps_and_metres_and_has_finite_energy():
    pump = _pump()
    pump["curve_points"].reverse()
    result = _evaluate(pump=pump, requested=20)
    assert result.operational_eligible
    assert result.pump_head_m == pytest.approx(82.5)
    assert result.pump_efficiency == pytest.approx(0.73)
    assert result.electrical_power_kw == pytest.approx(
        998.2 * 9.80665 * 0.02 * 82.5 / (0.73 * 0.92 * 1000)
    )
    assert result.specific_energy_kwh_m3 == pytest.approx(result.electrical_power_kw / 72)


def test_certified_scalar_efficiency_requires_entire_curve_to_omit_efficiency():
    pump = _pump()
    for point in pump["curve_points"]:
        del point["efficiency"]
    pump["pump_efficiency"] = 0.69
    assert _evaluate(pump=pump).pump_efficiency == 0.69


def test_pre_validation_capabilities_must_be_requalified():
    saved = _evaluate().to_dict()
    saved["product_version"] = "hydraulic-capability/1.1.0"
    assert hydraulic_capability_to_mpc_constraints(saved)["status"] == "blocked"


@pytest.mark.parametrize(
    "change", [{"operational_eligible": "false"}, {"tenant_id": "foreign"}, {"project_id": "other"}]
)
def test_well_rejects_foreign_or_unverified_exports(change):
    assert _evaluate(well=_well() | change)["status"] == "blocked"


def test_explicit_asset_scope_must_match():
    assert _evaluate(segment=_segments()[0] | {"project_id": "p2"})["status"] == "blocked"
    assert _evaluate(pump=_pump() | {"tenant_id": None})["status"] == "blocked"
    cap = _evaluate(well=_well() | {"tenant_id": "t1", "project_id": "p1"})
    assert cap.operational_eligible
    assert (
        hydraulic_capability_to_mpc_constraints(cap.to_dict() | {"operational_eligible": "false"})[
            "status"
        ]
        == "blocked"
    )
