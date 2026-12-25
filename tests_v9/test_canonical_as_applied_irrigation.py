import sys
from dataclasses import asdict
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

API = Path(__file__).resolve().parents[1] / "services" / "sahool-platform" / "api"
sys.path.insert(0, str(API))

from canonical_as_applied_irrigation import (  # noqa: E402
    as_applied_truth_to_water_ledger_event,
    build_as_applied_observation,
    build_authorized_irrigation_plan,
    build_canonical_as_applied_irrigation_truth,
    build_execution_receipt,
)

H = "a" * 64
NOW = datetime(2026, 7, 13, 12, 0, tzinfo=UTC)


def plan():
    return build_authorized_irrigation_plan(
        tenant_id="tenant-1",
        field_id="field-1",
        season_id="season-1",
        machine_id="machine-1",
        controller_id="controller-1",
        decision_id="decision-1",
        authorization_id="auth-1",
        execution_plan_id="exec-1",
        planned_start_at=NOW - timedelta(minutes=20),
        planned_end_at=NOW - timedelta(minutes=5),
        # 50 L/s for the 18 receipt-bracketed minutes = 54 m3 over 10 ha = 0.54 mm.
        # (The fixture used to claim 300 runtime-minutes inside that 18-minute
        # running->completed window with a 900 m3 plan — W-WATER-02.)
        planned_depth_mm=0.54,
        planned_volume_m3=54,
        planned_area_ha=10,
        irrigation_capability_digest=H,
        commissioning_certification_digest="b" * 64,
        decision_content_digest="c" * 64,
    )


def receipts(state="completed"):
    return [
        build_execution_receipt(
            tenant_id="tenant-1",
            field_id="field-1",
            machine_id="machine-1",
            controller_id="controller-1",
            execution_plan_id="exec-1",
            receipt_id="r1",
            state="running",
            sequence_number=1,
            observed_at=NOW - timedelta(minutes=20),
            controller_command_digest=H,
            payload_digest="d" * 64,
        ),
        build_execution_receipt(
            tenant_id="tenant-1",
            field_id="field-1",
            machine_id="machine-1",
            controller_id="controller-1",
            execution_plan_id="exec-1",
            receipt_id="r2",
            state=state,
            sequence_number=2,
            observed_at=NOW - timedelta(minutes=2),
            controller_command_digest=H,
            payload_digest="e" * 64,
        ),
    ]


def observations(flow=50.0, runtime=18.0, last_position=100.0):
    specs = [
        ("flow", flow, "lps", 1, 10),
        ("pressure", 2.5, "bar", 2, 9),
        ("runtime", runtime, "minutes", 3, 8),
        ("position", 0.0, "percent", 4, 7),
        ("position", last_position, "percent", 5, 1),
    ]
    return [
        build_as_applied_observation(
            tenant_id="tenant-1",
            field_id="field-1",
            machine_id="machine-1",
            controller_id="controller-1",
            execution_plan_id="exec-1",
            observation_type=kind,
            sequence_number=seq,
            observed_at=NOW - timedelta(minutes=minutes),
            value=value,
            unit=unit,
            source_message_id=f"m-{seq}",
            payload_digest=str(seq) * 64,
        )
        for kind, value, unit, seq, minutes in specs
    ]


def test_verified_as_applied_truth_and_ledger_event():
    truth = build_canonical_as_applied_irrigation_truth(
        plan=plan(), receipts=receipts(), observations=observations(), now=NOW
    )
    assert truth.status == "verified"
    assert truth.water_ledger_eligible is True
    assert round(truth.actual_volume_m3, 3) == 54
    assert round(truth.actual_depth_mm, 3) == 0.54
    assert truth.source_lineage["authorization_id"] == "auth-1"
    assert len(truth.as_applied_digest) == 64
    event = as_applied_truth_to_water_ledger_event(truth)
    assert event["status"] == "available"
    assert event["source"] == "measured_as_applied_truth"
    assert len(event["ledger_event_digest"]) == 64


def test_missing_terminal_receipt_blocks():
    truth = build_canonical_as_applied_irrigation_truth(
        plan=plan(), receipts=receipts()[:1], observations=observations(), now=NOW
    )
    assert "TERMINAL_EXECUTION_RECEIPT_REQUIRED" in truth.blocking_reasons
    assert truth.water_ledger_eligible is False


def test_failed_receipt_blocks():
    truth = build_canonical_as_applied_irrigation_truth(
        plan=plan(), receipts=receipts("failed"), observations=observations(), now=NOW
    )
    assert "EXECUTION_FAILED" in truth.blocking_reasons


def test_large_volume_variance_blocks_ledger():
    truth = build_canonical_as_applied_irrigation_truth(
        plan=plan(), receipts=receipts(), observations=observations(flow=25), now=NOW
    )
    assert "AS_APPLIED_VOLUME_VARIANCE_EXCEEDS_TOLERANCE" in truth.blocking_reasons
    assert as_applied_truth_to_water_ledger_event(truth)["status"] == "blocked"


def test_insufficient_position_coverage_blocks():
    truth = build_canonical_as_applied_irrigation_truth(
        plan=plan(), receipts=receipts(), observations=observations(last_position=50), now=NOW
    )
    assert "POSITION_COVERAGE_BELOW_ACCEPTANCE_THRESHOLD" in truth.blocking_reasons


def test_stale_telemetry_blocks():
    truth = build_canonical_as_applied_irrigation_truth(
        plan=plan(),
        receipts=receipts(),
        observations=observations(),
        now=NOW + timedelta(hours=2),
        maximum_telemetry_age_minutes=30,
    )
    assert "AS_APPLIED_TELEMETRY_STALE" in truth.blocking_reasons


def test_identity_mismatch_blocks():
    bad = observations()
    bad[0] = build_as_applied_observation(
        tenant_id="tenant-2",
        field_id="field-1",
        machine_id="machine-1",
        controller_id="controller-1",
        execution_plan_id="exec-1",
        observation_type="flow",
        sequence_number=1,
        observed_at=NOW - timedelta(minutes=10),
        value=50,
        unit="lps",
        source_message_id="bad",
        payload_digest="f" * 64,
    )
    truth = build_canonical_as_applied_irrigation_truth(
        plan=plan(), receipts=receipts(), observations=bad, now=NOW
    )
    assert "AS_APPLIED_OBSERVATION_IDENTITY_MISMATCH" in truth.blocking_reasons


pytestmark = pytest.mark.unit


# --- W-WATER-02: coherent measured evidence before ledger eligibility --------


def _obs(kind, value, seq, minutes_ago, *, unit=None):
    units = {"flow": "lps", "pressure": "bar", "runtime": "minutes", "position": "percent"}
    return build_as_applied_observation(
        tenant_id="tenant-1",
        field_id="field-1",
        machine_id="machine-1",
        controller_id="controller-1",
        execution_plan_id="exec-1",
        observation_type=kind,
        sequence_number=seq,
        observed_at=NOW - timedelta(minutes=minutes_ago),
        value=value,
        unit=unit or units[kind],
        source_message_id=f"m-{seq}",
        payload_digest=(str(seq) * 64)[:64],
    )


def _truth(observations_, receipts_=None, plan_=None):
    return build_canonical_as_applied_irrigation_truth(
        plan=plan_ or plan(),
        receipts=receipts() if receipts_ is None else receipts_,
        observations=observations_,
        now=NOW,
    )


def test_single_position_sample_is_not_verified_coverage():
    obs = observations()[:4]  # flow, pressure, runtime and ONE position sample
    truth = _truth(obs)
    assert truth.actual_area_ha is None and truth.actual_depth_mm is None
    assert "POSITION_COVERAGE_UNMEASURED" in truth.blocking_reasons
    assert truth.status == "blocked"
    assert truth.water_ledger_eligible is False
    assert as_applied_truth_to_water_ledger_event(truth)["status"] == "blocked"


def test_stale_flow_is_not_hidden_by_a_fresh_position_sample():
    obs = observations()
    obs[0] = _obs("flow", 50.0, 1, 3 * 24 * 60)  # three days old
    obs[1:] = [_obs("pressure", 2.5, 2, 9), *obs[2:]]
    truth = _truth(obs)
    assert "AS_APPLIED_FLOW_TELEMETRY_STALE" in truth.blocking_reasons
    assert "AS_APPLIED_TELEMETRY_STALE" in truth.blocking_reasons
    assert truth.water_ledger_eligible is False


def test_runtime_longer_than_receipt_window_blocks_even_when_volume_matches_plan():
    # 300 min x 50 L/s = 900 m3 agrees with a 900 m3 plan, but the running->completed
    # receipts bracket only 18 minutes: the runtime cannot have happened in this run.
    big_plan = build_authorized_irrigation_plan(
        **{
            **{k: getattr(plan(), k) for k in plan().to_dict() if k != "plan_digest"},
            "planned_depth_mm": 9,
            "planned_volume_m3": 900,
        }
    )
    truth = _truth(observations(runtime=300.0), plan_=big_plan)
    assert truth.volume_variance_percent == pytest.approx(0.0)
    assert "AS_APPLIED_RUNTIME_EXCEEDS_RECEIPT_WINDOW" in truth.blocking_reasons
    assert truth.water_ledger_eligible is False


def test_runtime_within_receipt_window_tolerance_still_verifies():
    # Receipt window is 18 min; a 19.5-minute counter (inside the 2-minute
    # tolerance) is clock granularity, not an impossible run.
    truth = _truth(observations(runtime=19.5))
    assert "AS_APPLIED_RUNTIME_EXCEEDS_RECEIPT_WINDOW" not in truth.blocking_reasons
    assert truth.status == "verified"


def test_terminal_receipt_without_start_receipt_cannot_bound_runtime():
    truth = _truth(observations(), receipts_=receipts()[1:])
    assert "EXECUTION_START_RECEIPT_REQUIRED" in truth.blocking_reasons
    assert truth.water_ledger_eligible is False


def test_only_a_valves_run_has_numbered_openings():
    signed = {
        name: value
        for name, value in asdict(plan()).items()
        if name not in ("plan_digest", "application_profile", "run_opening")
    }
    for profile, number, refused in (
        ("swept_controller", 1, "RUN_OPENING_NEEDS_A_VALVE"),
        ("fixed_block_valve", 0, "RUN_OPENING_INVALID"),
        ("fixed_block_valve", True, "RUN_OPENING_INVALID"),
    ):
        with pytest.raises(ValueError, match=refused):
            build_authorized_irrigation_plan(
                **signed, application_profile=profile, run_opening=number
            )


def test_ledger_event_refuses_a_verified_truth_without_depth():
    import dataclasses

    verified = _truth(observations())
    assert verified.status == "verified"
    hollow = dataclasses.replace(verified, actual_depth_mm=None)
    event = as_applied_truth_to_water_ledger_event(hollow)
    assert event == {
        "status": "blocked",
        "blocking_reasons": ["AS_APPLIED_DEPTH_OR_VOLUME_UNDETERMINED"],
    }
