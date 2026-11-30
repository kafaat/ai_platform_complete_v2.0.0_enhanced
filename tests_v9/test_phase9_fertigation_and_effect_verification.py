"""Phase 9 autonomy: no fertigation command with an invented dose, and no
"effect verified" from an acknowledgement or a synthesized one.

Measured on main: ``/v1/phase9/autonomy/plan`` with ``action_type=fertigation``
built a ``fertigation_controller``/``apply_fertilizer`` command at a default
25 kg/ha with no compatibility, water-analysis or injector check; the reported
``max_fertilizer_kg_ha`` was never enforced; ``/iot/dispatch/simulate`` in real
mode queued it with ``physical_effect=True``. The cycle synthesized device acks
for every command and recorded ``effect_verified`` with empty telemetry, writing
``operation_completed``/``effect_status`` feature-store labels from it; an ack
alone, or an ack plus one pressure value, was ``effect_verified``.
"""

from __future__ import annotations

import pytest

from shared.autonomous_farm_os_phase9 import (
    build_actuator_commands,
    evaluate_autonomy_safety_gate,
    plan_closed_loop_execution,
    run_command_verification_loop,
    run_phase9_autonomy_cycle,
    verify_execution_effect,
)
from shared.iot_execution_runtime import build_dispatch_envelopes, dispatch_envelopes

pytestmark = pytest.mark.unit

FIELD = "22222222-2222-4222-8222-222222222222"
REGISTRY = {FIELD: {"protocol": "mqtt", "target_id": "inj-1"}}
REAL = {"mqtt": {"enabled": True, "mode": "real"}}


def _rec(action_type: str, **decision) -> dict:
    return {
        "recommendation_id": "r1",
        "tenant_id": "11111111-1111-4111-8111-111111111111",
        "field_id": FIELD,
        "status": "approved",
        "action_type": action_type,
        "decision": {"operator_approved": True, **decision},
        "evidence": {},
    }


def _irrigation_plan() -> dict:
    return plan_closed_loop_execution(_rec("irrigation", water_mm=12), actuator_registry=REGISTRY)


@pytest.mark.parametrize("action", ["fertigation", "fertilization", "nitrogen", "Fertigation"])
def test_fertilizer_actions_are_blocked_at_the_gate_with_no_command(action):
    plan = plan_closed_loop_execution(_rec(action), actuator_registry=REGISTRY)
    assert plan["status"] == "safety_blocked"
    assert "fertigation_not_enabled" in plan["safety_gate"]["reasons"]
    assert plan["commands"] == []


def test_fertilizer_action_named_only_in_the_decision_is_blocked():
    rec = _rec("advisory", rate_kg_ha=40)
    rec["action_type"] = None
    rec["decision"]["action_type"] = "fertigation"
    gate = evaluate_autonomy_safety_gate(rec)
    assert gate["permitted"] is False and "fertigation_not_enabled" in gate["reasons"]


def test_command_builder_refuses_fertilizer_instead_of_a_default_rate():
    with pytest.raises(ValueError, match="fertigation_not_enabled"):
        build_actuator_commands(_rec("fertigation"), actuator_registry=REGISTRY)


def test_hand_built_fertigation_plan_is_never_dispatched_even_in_real_mode():
    plan = _irrigation_plan()
    cmd = dict(plan["commands"][0])
    cmd.update(
        actuator_type="fertigation_controller",
        command={"operation": "apply_fertilizer", "rate_kg_ha": 25.0},
        command_id="cmd_fert",
    )
    plan["commands"] = [cmd]
    prep = build_dispatch_envelopes(plan, adapter_config=REAL, physical_actuation_enabled=True)
    assert prep["ready"] is False
    assert prep["envelopes"] == []
    assert "fertigation_not_enabled:cmd_fert" in prep["diagnostics"]
    # An envelope handed straight to dispatch is blocked too.
    env = {
        "envelope_id": "e1",
        "command_id": "cmd_fert",
        "protocol": "mqtt",
        "target_id": "inj-1",
        "command": {"operation": "apply_fertilizer", "rate_kg_ha": 25.0},
        "mode": "real",
        "physical_enabled": True,
    }
    result = dispatch_envelopes([env])["results"][0]
    assert result["status"] == "blocked" and result["physical_effect"] is False
    assert result["reason"] == "fertigation_not_enabled"


def test_irrigation_still_plans_and_queues_in_explicit_real_mode():
    plan = _irrigation_plan()
    assert plan["status"] == "dispatch_ready"
    assert plan["commands"][0]["command"]["water_mm"] == 12.0
    prep = build_dispatch_envelopes(plan, adapter_config=REAL, physical_actuation_enabled=True)
    result = dispatch_envelopes(prep["envelopes"])["results"][0]
    assert result["status"] == "queued" and result["physical_effect"] is True


def test_ack_alone_is_not_effect_verified():
    plan = _irrigation_plan()
    cid = plan["commands"][0]["command_id"]
    out = verify_execution_effect(plan, telemetry={"acknowledged_command_ids": [cid]})
    assert out["status"] == "telemetry_confirmed"
    assert out["operation_completed"] is True
    assert "acknowledgement_without_measured_application" in out["unverified_reasons"]
    flagged = verify_execution_effect(
        plan, telemetry={"acknowledged_command_ids": [cid], "applied": {"simulated": True}}
    )
    assert flagged["status"] == "telemetry_confirmed"


def test_ack_with_measured_application_is_effect_verified():
    plan = _irrigation_plan()
    cid = plan["commands"][0]["command_id"]
    out = verify_execution_effect(
        plan, telemetry={"acknowledged_command_ids": [cid], "applied": {"water_mm": 11.6}}
    )
    assert out["status"] == "effect_verified"


def _fert_plan() -> dict:
    plan = _irrigation_plan()
    cmd = dict(plan["commands"][0])
    cmd.update(
        actuator_type="fertigation_controller",
        command={"operation": "apply_fertilizer", "rate_kg_ha": 25.0},
    )
    plan["commands"] = [cmd]
    return plan


def test_fertilizer_command_with_ack_and_reported_rate_is_delivery_unverified():
    plan = _fert_plan()
    cid = plan["commands"][0]["command_id"]
    out = verify_execution_effect(
        plan, telemetry={"acknowledged_command_ids": [cid], "applied": {"rate_kg_ha": 25.0}}
    )
    assert out["status"] == "delivery_unverified"
    assert "fertilizer_distribution_not_measured" in out["unverified_reasons"]
    measured = verify_execution_effect(
        plan,
        telemetry={
            "acknowledged_command_ids": [cid],
            "applied": {"rate_kg_ha": 25.0},
            "distribution_evidence": {
                "method": "downstream_ec_sampling",
                "measured_rate_kg_ha": 23.8,
            },
        },
    )
    assert measured["status"] == "effect_verified"


def test_loop_ack_plus_pressure_is_not_effect_verified_flow_is():
    plan = _irrigation_plan()
    cid = plan["commands"][0]["command_id"]
    loop = run_command_verification_loop(
        plan, telemetry_frames=[{"acknowledged_command_ids": [cid], "pressure": 1.2}]
    )
    assert loop["verification"]["status"] == "telemetry_confirmed"
    assert loop["replayed_state"]["status"] != "effect_verified"
    ok = run_command_verification_loop(
        plan, telemetry_frames=[{"acknowledged_command_ids": [cid], "flow_rate": 18.5}]
    )
    assert ok["verification"]["status"] == "effect_verified"
    assert ok["replayed_state"]["status"] == "effect_verified"


def test_loop_fertilizer_is_capped_at_delivery_unverified_without_distribution():
    plan = _fert_plan()
    cid = plan["commands"][0]["command_id"]
    loop = run_command_verification_loop(
        plan,
        telemetry_frames=[{"acknowledged_command_ids": [cid], "flow_rate": 18.5, "pressure": 2.0}],
    )
    assert loop["verification"]["status"] == "delivery_unverified"
    assert loop["replayed_state"]["status"] == "delivery_unverified"


def _runtime(rec: dict) -> dict:
    return {
        "runtime_id": "rt1",
        "canonical_state": {"state_id": "cfs_1", "field_id": FIELD, "state": {}},
        "digital_twin_view": {"field_id": FIELD, "limitations": []},
        "phase6_runtime_inputs": {"features": {"etc_mm": 5.0}},
        "recommendation_lifecycle": rec,
    }


def test_cycle_does_not_synthesize_acks_or_learning_labels():
    cyc = run_phase9_autonomy_cycle(
        canonical_runtime=_runtime(_rec("irrigation", water_mm=12)),
        telemetry={},
        actuator_registry=REGISTRY,
    )
    assert cyc["execution_plan"]["status"] == "dispatch_ready"
    assert cyc["verification"]["status"] == "awaiting_telemetry"
    assert cyc["verification"]["target_applied"] == {}
    assert cyc["learning_ready"] is False
    assert cyc["feature_store_batch"][0]["labels"] == {}
    assert cyc["replayed_state"]["status"] != "effect_verified"
    assert not any(
        e["event_type"] in {"ExecutionVerified", "ExecutionFailed"} for e in cyc["event_stream"]
    )


def test_cycle_with_real_measured_telemetry_still_verifies_and_labels():
    rec = _rec("irrigation", water_mm=12)
    cid = build_actuator_commands(rec, actuator_registry=REGISTRY)[0]["command_id"]
    cyc = run_phase9_autonomy_cycle(
        canonical_runtime=_runtime(rec),
        telemetry={"acknowledged_command_ids": [cid], "applied": {"water_mm": 11.8}},
        actuator_registry=REGISTRY,
    )
    assert cyc["verification"]["status"] == "effect_verified"
    assert cyc["learning_ready"] is True
    assert cyc["feature_store_batch"][0]["labels"]["effect_status"] == "effect_verified"


def test_cycle_for_fertigation_is_blocked_with_no_verification():
    cyc = run_phase9_autonomy_cycle(
        canonical_runtime=_runtime(_rec("fertigation")), telemetry={}, actuator_registry=REGISTRY
    )
    assert cyc["execution_plan"]["status"] == "safety_blocked"
    assert cyc["verification"] is None
    assert cyc["feature_store_batch"][0]["labels"] == {}


@pytest.mark.parametrize(
    "applied",
    [
        {"water_mm": 0},
        {"water_mm": 0.0, "flow_lps": 0},
        {"battery_pct": 87, "rssi": -60},
        {"water_mm": -3.0},
        {"water_mm": float("nan")},
    ],
)
def test_a_zero_or_unrelated_reading_is_not_a_measured_application(applied):
    plan = _irrigation_plan()
    cid = plan["commands"][0]["command_id"]
    out = verify_execution_effect(
        plan, telemetry={"acknowledged_command_ids": [cid], "applied": applied}
    )
    assert out["status"] == "telemetry_confirmed", (applied, out["status"])
    assert "acknowledgement_without_measured_application" in out["unverified_reasons"]


def test_an_operation_this_runtime_does_not_build_is_never_dispatched():
    plan = _irrigation_plan()
    cmd = dict(plan["commands"][0])
    cmd.update(
        actuator_type="pivot_or_valve",
        command={"operation": "inject_nutrient", "rate_kg_ha": 30},
    )
    plan = {**plan, "commands": [cmd]}
    prep = build_dispatch_envelopes(plan, adapter_config=REAL, physical_actuation_enabled=True)
    assert prep["envelopes"] == []
    assert any(
        d.startswith("operation_not_dispatchable:inject_nutrient") for d in prep["diagnostics"]
    )
    # An envelope handed straight to dispatch is blocked too, whatever the operation is called.
    env = {
        "envelope_id": "e2",
        "command_id": "cmd_x",
        "protocol": "mqtt",
        "target_id": "valve-1",
        "command": {"operation": "inject_nutrient", "rate_kg_ha": 30},
        "mode": "real",
        "physical_enabled": True,
    }
    result = dispatch_envelopes([env])["results"][0]
    assert result["status"] == "blocked" and result["physical_effect"] is False
    assert result["reason"] == "operation_not_dispatchable"


def test_the_operations_the_runtime_builds_are_still_dispatched():
    plan = _irrigation_plan()
    prep = build_dispatch_envelopes(plan, adapter_config=REAL, physical_actuation_enabled=True)
    assert len(prep["envelopes"]) == 1
    assert prep["envelopes"][0]["command"]["operation"] == "apply_irrigation"
