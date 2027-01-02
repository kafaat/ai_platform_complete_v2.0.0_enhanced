from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_phase9_10_strengthening_migration_registered():
    manifest = Path("migrations/MANIFEST.txt").read_text(encoding="utf-8")
    assert "v106_phase9_10_runtime_strengthening.sql" in manifest
    sql = Path("migrations/v106_phase9_10_runtime_strengthening.sql").read_text(encoding="utf-8")
    assert "runtime_event_outbox" in sql
    assert "online_feature_values" in sql
    assert "FORCE ROW LEVEL SECURITY" in sql
    assert "WITH CHECK" in sql


def test_phase9_api_persists_feature_batch_and_event():
    src = Path("services/sahool-platform/api/phase9_autonomous_farm_os.py").read_text(
        encoding="utf-8"
    )
    assert "persist_phase9_feature_batch" in src
    assert "persist_runtime_event" in src
    assert "phase9.autonomy_cycle.completed" in src


def test_phase10_api_persists_learning_outputs_and_records():
    src = Path("services/sahool-platform/api/phase10_continuous_learning.py").read_text(
        encoding="utf-8"
    )
    assert "persist_phase10_learning_outputs" in src
    assert 'ds["records"] = req.records' in src
    assert "async def learning_cycle" in src


def test_runtime_store_sets_rls_context_before_tenant_writes():
    src = Path("services/sahool-platform/api/phase_runtime_store.py").read_text(encoding="utf-8")
    assert "set_config('app.tenant_id'" in src
    assert "runtime_event_outbox" in src
    assert "online_feature_values" in src


@pytest.mark.parametrize(
    "flag",
    ["manual_override", "offline", "emergency_stop", "overpressure", "power_loss", "dry_run"],
)
def test_stop_signals_block_planning_and_cannot_be_overridden_by_later_flow(flag):
    from shared.autonomous_farm_os_phase9 import (
        plan_closed_loop_execution,
        run_command_verification_loop,
    )

    rec = {
        "status": "approved",
        "action_type": "irrigation",
        "decision": {
            "action_type": "irrigation",
            "water_mm": 5,
            "operator_approved": True,
            "risk_score": 0.1,
        },
    }
    for value in (True, "false", 1, None):
        plan = plan_closed_loop_execution(rec, telemetry={flag: value})
        assert plan["status"] == "safety_blocked" and not plan["commands"]
    plan = plan_closed_loop_execution(rec, telemetry={flag: False})
    ack = {"acknowledged_command_ids": [plan["commands"][0]["command_id"]]}

    def verify(frames):
        return run_command_verification_loop(plan, telemetry_frames=frames)["verification"][
            "status"
        ]

    assert verify([{flag: True}, {**ack, "flow_rate": 2}]) == "failed"
    assert verify([{**ack, "flow_rate": True}]) != "effect_verified"
    assert verify([{**ack, "flow_rate": 2, "simulated": True}]) != "effect_verified"
    assert verify([{**ack, "flow_rate": 2}]) == "effect_verified"


def test_truthy_approval_and_invalid_risk_never_grant_eligibility():
    from shared.autonomous_farm_os_phase9 import evaluate_autonomy_safety_gate

    rec = {"status": "approved", "decision": {"operator_approved": "false"}}
    assert not evaluate_autonomy_safety_gate(rec)["permitted"]
    assert not evaluate_autonomy_safety_gate(
        rec, mode="full_autonomy", policy={"full_autonomy_enabled": "false"}
    )["permitted"]
    for value in (float("nan"), float("inf"), "0", True, -1):
        rec["decision"] = {"operator_approved": True, "risk_score": value}
        assert not evaluate_autonomy_safety_gate(rec)["permitted"]


@pytest.mark.parametrize(
    "signals",
    [
        {"alarm_codes": ["EMERGENCY_STOP"]},
        {"operating_state": "emergency_stop"},
        {"connection_status": "offline"},
        {"manual_override": True},
        {"fault": "stopped"},
    ],
)
def test_ack_during_controller_interlock_is_not_completion(signals):
    from shared.autonomous_farm_os_phase9 import (
        plan_closed_loop_execution,
        run_command_verification_loop,
        verify_execution_effect,
    )

    rec = {
        "status": "approved",
        "action_type": "irrigation",
        "decision": {"operator_approved": True, "water_mm": 5},
    }
    assert not plan_closed_loop_execution(rec, telemetry=signals)["commands"]
    plan = plan_closed_loop_execution(rec)
    frame = {
        **signals,
        "acknowledged_command_ids": [plan["commands"][0]["command_id"]],
        "flow_rate": 1,
        "applied": {"water_mm": 5},
    }
    loop = run_command_verification_loop(plan, telemetry_frames=[frame])["verification"]
    assert loop["ack_complete"]
    for result in [loop, verify_execution_effect(plan, telemetry=frame)]:
        assert result["status"] == "failed"
        assert result["fault"] and not result["operation_completed"]


@pytest.mark.parametrize("state", [None, False, "", "  "])
def test_invalid_operating_state_blocks_plan(state):
    from shared.autonomous_farm_os_phase9 import plan_closed_loop_execution

    rec = {
        "status": "approved",
        "action_type": "irrigation",
        "decision": {
            "action_type": "irrigation",
            "water_mm": 5,
            "operator_approved": True,
            "risk_score": 0.1,
        },
    }
    plan = plan_closed_loop_execution(rec, telemetry={"operating_state": state})
    assert plan["status"] == "safety_blocked" and not plan["commands"]
