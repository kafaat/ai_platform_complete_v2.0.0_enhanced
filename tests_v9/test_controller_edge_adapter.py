from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from api.controller_edge_adapter import (
    build_controller_capability_snapshot,
    build_controller_handshake,
    controller_capability_to_graph_input,
    normalize_controller_telemetry,
    prepare_controller_command_request,
)

NOW = datetime(2026, 7, 13, 12, tzinfo=UTC)


def handshake(mode="read_only", certified="certified"):
    return build_controller_handshake(
        tenant_id="t1",
        controller_id="c1",
        machine_id="m1",
        protocol="mqtt",
        provider="generic",
        model="x",
        firmware_version="1.2.3",
        integration_mode=mode,
        capabilities={"read_status": True, "read_position": True, "start_stop": True},
        certification_status=certified,
        identity_fingerprint="abcdef0123456789",
        observed_at=NOW,
    )


def telemetry(h, seq=1, observed=NOW, alarms=None):
    return normalize_controller_telemetry(
        handshake=h,
        payload={
            "connection_status": "online",
            "operating_state": "idle",
            "position_percent": 25,
            "speed_percent": 50,
            "pressure_bar": 2.1,
            "flow_lps": 40,
            "alarm_codes": alarms or [],
        },
        sequence_number=seq,
        observed_at=observed,
        received_at=NOW + timedelta(seconds=1),
        source_message_id=f"msg-{seq}",
    )


def test_verified_read_only_snapshot_and_graph_contract():
    h = handshake()
    t = telemetry(h)
    s = build_controller_capability_snapshot(
        handshake=h, telemetry=t, now=NOW + timedelta(seconds=2)
    )
    assert s.status == "verified" and s.operational_eligible
    assert "READ_ONLY_NO_COMMAND_EXECUTION" in s.limitations
    graph = controller_capability_to_graph_input(s)
    assert len(graph["capability_digest"]) == 64 and graph["telemetry_fresh"]
    assert graph["tenant_id"] == s.tenant_id
    assert graph["status"] == s.status
    assert graph["operational_eligible"] is s.operational_eligible


def test_replay_sequence_is_rejected():
    h = handshake()
    with pytest.raises(ValueError, match="REPLAY"):
        normalize_controller_telemetry(
            handshake=h,
            payload={},
            sequence_number=5,
            observed_at=NOW,
            received_at=NOW,
            source_message_id="m",
            previous_sequence_number=5,
        )


def test_stale_telemetry_blocks_capability():
    h = handshake()
    t = telemetry(h, observed=NOW - timedelta(minutes=10))
    s = build_controller_capability_snapshot(
        handshake=h, telemetry=t, now=NOW, maximum_age_seconds=300
    )
    assert not s.operational_eligible and "CONTROLLER_TELEMETRY_STALE" in s.blocking_reasons


def test_active_alarm_blocks_capability():
    h = handshake()
    t = telemetry(h, alarms=["LOW_PRESSURE"])
    s = build_controller_capability_snapshot(handshake=h, telemetry=t, now=NOW)
    assert "CONTROLLER_ACTIVE_ALARM" in s.blocking_reasons


def test_read_only_never_prepares_command():
    h = handshake()
    t = telemetry(h)
    s = build_controller_capability_snapshot(handshake=h, telemetry=t, now=NOW)
    with pytest.raises(PermissionError, match="FORBIDS"):
        prepare_controller_command_request(
            snapshot=s, command_type="start", parameters={}, decision_id="d1", authorization_id="a1"
        )


def test_authorized_mode_prepares_non_dispatchable_envelope():
    h = handshake(mode="human_approved_control")
    t = telemetry(h)
    s = build_controller_capability_snapshot(handshake=h, telemetry=t, now=NOW)
    req = prepare_controller_command_request(
        snapshot=s,
        command_type="start",
        parameters={"speed_percent": 50},
        decision_id="d1",
        authorization_id="a1",
    )
    assert req["dispatch_allowed"] is False and len(req["command_request_digest"]) == 64


def test_authorization_is_required():
    h = handshake(mode="guarded_automation")
    t = telemetry(h)
    s = build_controller_capability_snapshot(handshake=h, telemetry=t, now=NOW)
    with pytest.raises(PermissionError, match="AUTHORIZATION"):
        prepare_controller_command_request(
            snapshot=s, command_type="start", parameters={}, decision_id="d1", authorization_id=None
        )


pytestmark = pytest.mark.unit


def test_same_device_ids_do_not_allow_another_tenants_telemetry():
    h = handshake(mode="human_approved_control")
    other = replace(h, tenant_id="other-tenant")
    original = telemetry(h)
    foreign = telemetry(other)
    assert original.payload_digest != foreign.payload_digest
    snapshot = build_controller_capability_snapshot(handshake=h, telemetry=foreign, now=NOW)
    assert not snapshot.operational_eligible
    assert "CONTROLLER_TELEMETRY_IDENTITY_MISMATCH" in snapshot.blocking_reasons
    with pytest.raises(PermissionError):
        prepare_controller_command_request(
            snapshot=snapshot,
            command_type="start",
            parameters={},
            decision_id="d1",
            authorization_id="a1",
        )


def test_clock_rollback_does_not_make_future_telemetry_fresh():
    h = handshake()
    snapshot = build_controller_capability_snapshot(
        handshake=h, telemetry=telemetry(h), now=NOW - timedelta(seconds=1)
    )
    assert not snapshot.telemetry_fresh and not snapshot.operational_eligible
    assert "CONTROLLER_TELEMETRY_OBSERVED_IN_FUTURE" in snapshot.blocking_reasons


@pytest.mark.parametrize("maximum_age", [-1, True, float("inf")])
def test_invalid_freshness_window_is_rejected(maximum_age):
    h = handshake()
    with pytest.raises(ValueError, match="AGE_INVALID"):
        build_controller_capability_snapshot(
            handshake=h, telemetry=telemetry(h), now=NOW, maximum_age_seconds=maximum_age
        )


def test_outage_requires_fresh_telemetry_and_still_does_not_dispatch():
    h = handshake(mode="human_approved_control")
    old = telemetry(h)
    reconnect_at = NOW + timedelta(minutes=30)
    stale = build_controller_capability_snapshot(handshake=h, telemetry=old, now=reconnect_at)
    with pytest.raises(PermissionError):
        prepare_controller_command_request(
            snapshot=stale,
            command_type="start",
            parameters={},
            decision_id="d1",
            authorization_id="a1",
        )
    with pytest.raises(ValueError, match="REPLAY"):
        normalize_controller_telemetry(
            handshake=h,
            payload={},
            sequence_number=1,
            previous_sequence_number=1,
            observed_at=reconnect_at,
            received_at=reconnect_at,
            source_message_id="replayed",
        )
    fresh = normalize_controller_telemetry(
        handshake=h,
        payload={"connection_status": "online", "operating_state": "idle"},
        sequence_number=2,
        previous_sequence_number=1,
        observed_at=reconnect_at,
        received_at=reconnect_at,
        source_message_id="after-outage",
    )
    snapshot = build_controller_capability_snapshot(handshake=h, telemetry=fresh, now=reconnect_at)
    request = prepare_controller_command_request(
        snapshot=snapshot,
        command_type="start",
        parameters={},
        decision_id="reviewed-d2",
        authorization_id="a2",
    )
    assert request["dispatch_allowed"] is False


@pytest.mark.parametrize(
    "flag", ["emergency_stop", "manual_override", "overpressure", "power_loss", "dry_run"]
)
def test_interlock_blocks_preparation_and_survives_serialization(flag):
    h = handshake(mode="human_approved_control")
    reading = normalize_controller_telemetry(
        handshake=h,
        payload={"connection_status": "online", "operating_state": "idle", flag: True},
        sequence_number=2,
        observed_at=NOW,
        received_at=NOW,
        source_message_id="interlock",
    )
    reading.to_dict()["alarm_codes"].clear()
    assert reading.alarm_codes == (flag.upper(),)
    snapshot = build_controller_capability_snapshot(handshake=h, telemetry=reading, now=NOW)
    assert not snapshot.operational_eligible
    assert "CONTROLLER_ACTIVE_ALARM" in snapshot.blocking_reasons
    with pytest.raises(PermissionError, match="NOT_OPERATIONAL"):
        prepare_controller_command_request(
            snapshot=snapshot,
            command_type="start",
            parameters={},
            decision_id="d2",
            authorization_id="a2",
        )


@pytest.mark.parametrize("state", ["fault", "MANUAL_OVERRIDE", "emergency_stop", "power_loss"])
def test_local_state_blocks_even_without_alarm(state):
    h = handshake()
    reading = replace(telemetry(h), operating_state=state)
    snapshot = build_controller_capability_snapshot(handshake=h, telemetry=reading, now=NOW)
    assert "CONTROLLER_LOCAL_INTERLOCK" in snapshot.blocking_reasons


@pytest.mark.parametrize("bad", [0, 1, "false", None])
def test_malformed_interlock_is_not_treated_as_clear(bad):
    with pytest.raises(ValueError, match="EMERGENCY_STOP_INVALID"):
        normalize_controller_telemetry(
            handshake=handshake(),
            payload={"emergency_stop": bad},
            sequence_number=1,
            observed_at=NOW,
            received_at=NOW,
            source_message_id="bad",
        )


@pytest.mark.parametrize(
    "signal",
    [
        {"e_stop": True},
        {"estop": True},
        {"offline": True},
        {"fault": "overload"},
        {"operating_state": " OFFLINE "},
        {"simulated": True},
    ],
)
def test_normalization_cannot_clear_a_stop(signal):
    from shared.autonomous_farm_os_phase9 import plan_closed_loop_execution

    rec = {
        "status": "approved",
        "action_type": "irrigation",
        "decision": {"operator_approved": True, "water_mm": 5},
    }
    h = handshake("human_approved_control")
    healthy = {"connection_status": "online", "operating_state": "idle"}
    assert plan_closed_loop_execution(rec, telemetry=healthy)["commands"]
    payload = healthy | signal
    assert not plan_closed_loop_execution(rec, telemetry=payload)["commands"]
    reading = normalize_controller_telemetry(
        handshake=h,
        payload=payload,
        sequence_number=1,
        observed_at=NOW,
        received_at=NOW,
        source_message_id="stop",
    )
    assert not plan_closed_loop_execution(rec, telemetry=reading.to_dict())["commands"]
    snapshot = build_controller_capability_snapshot(handshake=h, telemetry=reading, now=NOW)
    assert not snapshot.operational_eligible


@pytest.mark.parametrize(
    "bad",
    [{"alarm_codes": None}, {"operating_state": None}, {"operating_state": " "}, {"estop": 0}],
)
def test_invalid_explicit_stop_evidence_is_rejected(bad):
    with pytest.raises(ValueError, match="INVALID"):
        normalize_controller_telemetry(
            handshake=handshake(),
            payload={"connection_status": "online", **bad},
            sequence_number=1,
            observed_at=NOW,
            received_at=NOW,
            source_message_id="corrupt",
        )


def test_unrepresentable_sensor_number_is_not_controller_evidence():
    h = handshake()
    result = normalize_controller_telemetry(
        handshake=h,
        payload={"flow_lps": 10**400, "pressure_bar": 2.1},
        sequence_number=1,
        observed_at=NOW,
        received_at=NOW,
        source_message_id="msg-overflow",
    )
    assert result.flow_lps is None
    assert result.pressure_bar == 2.1
    assert result.to_dict()["flow_lps"] is None
