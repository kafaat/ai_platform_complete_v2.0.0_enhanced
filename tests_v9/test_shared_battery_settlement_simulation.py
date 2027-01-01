"""Offline arithmetic/replay only; never an owner approval, real BMS, or settlement."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from api import irrigation_authoritative_reservation as authority
from api.canonical_energy_microgrid_capability import (
    reproduce_shared_battery_recommendation,
)
from test_energy_horizon_budget import _long_reference_product, _shared_requests

from shared import owner_calls

NOW = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
SCOPE = {
    "tenant_id": "synthetic-tenant",
    "project_id": "synthetic-farm180",
    "energy_system_id": "shared-source",
    "battery_id": "synthetic-battery",
    "field_id": "synthetic-field",
    "season_id": "synthetic-season",
    "physical_identity_digest": "b" * 64,
}


def _seal(value):
    value.pop("evidence_digest", None)
    value["evidence_digest"] = authority._energy_hold_digest(value)
    return value


@pytest.fixture
def approved_demand():
    result, _, weather = _long_reference_product(now=NOW)
    payload = result.to_dict()
    requests = _shared_requests(weather)
    expiry = (NOW + timedelta(hours=4)).isoformat()
    snapshot = _seal(
        {
            "schema_version": "shared_battery_demand_simulation.v1",
            "qualification_scope": "synthetic_simulation_only",
            "scope": dict(SCOPE),
            "approved_at": (NOW - timedelta(minutes=2)).isoformat(),
            "valid_until": expiry,
            "energy_capability_digest": payload["capability_digest"],
            "approved_request_ids": [r["request_id"] for r in requests],
            "approvals": [
                {
                    "approval_id": "sim-approval-" + r["request_id"],
                    "status": "approved",
                    "scope": dict(SCOPE),
                    "approved_at": (NOW - timedelta(minutes=1)).isoformat(),
                    "valid_until": expiry,
                    "request": r,
                    "request_digest": authority._energy_hold_digest(r),
                }
                for r in requests
            ],
        }
    )
    return payload, snapshot


@pytest.mark.unit
def test_complete_synthetic_approval_replays_joint_optimum(approved_demand):
    payload, snapshot = approved_demand
    before = deepcopy((payload, snapshot))
    result = authority.simulate_shared_battery_approved_demand(
        scope=SCOPE, payload=payload, snapshot=snapshot, now=NOW
    )
    assert result["status"] == "pass_scoped"
    assert result["owner_authorization_proven"] is result["operational_eligible"] is False
    assert result["execution_allowed"] is False
    assert result["approved_request_count"] == 2
    assert result["reservation_allowed"] is False
    assert result["plan"]["projected_battery_energy_kwh"] == 88.333334
    assert result["plan"]["projected_unscheduled_request_ids"] == []
    assert result["plan"]["status"] == "simulated"
    assert result["plan"]["reservation_allowed"] is False
    assert "plan_digest" not in result["plan"]
    assert "actions" not in result["plan"]
    assert (payload, snapshot) == before
    # Permuting approval rows changes snapshot hash, not the canonical plan.
    snapshot["approvals"].reverse()
    _seal(snapshot)
    assert (
        authority.simulate_shared_battery_approved_demand(
            scope=SCOPE, payload=payload, snapshot=snapshot, now=NOW
        )["plan"]
        == result["plan"]
    )


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("digest_source", ["simulation", "canonical"])
async def test_direct_synthetic_projection_is_rejected_by_hold_port(
    approved_demand, monkeypatch, digest_source
):
    payload, snapshot = approved_demand
    projection = authority.simulate_shared_battery_approved_demand(
        scope=SCOPE, payload=payload, snapshot=snapshot, now=NOW
    )["plan"]
    owner_requests = [approval["request"] for approval in snapshot["approvals"]]
    canonical = reproduce_shared_battery_recommendation(payload, owner_requests, now=NOW)
    assert canonical["status"] == "available"
    assert projection != canonical
    assert projection["schema_version"] != canonical["schema_version"]
    assert projection["simulation_plan_digest"] != canonical["plan_digest"]

    # Even if the surrounding read-side evidence were valid and the canonical
    # digest known, the pure synthetic projection is not an acceptable plan.
    # No database is used in this contract test; any owner append would fail it.
    async def current_owner(*args, **kwargs):
        return (
            SCOPE,
            {},
            {"canonical_observation": payload["evidence"]["battery_observation"]},
            payload,
            NOW,
        )

    def owner_db_forbidden(*args, **kwargs):
        pytest.fail("synthetic projection reached owner operation")

    monkeypatch.setattr(authority, "_shared_battery_current_owner", current_owner)
    monkeypatch.setattr(owner_calls, "owner_db", owner_db_forbidden)
    supplied_digest = (
        projection["simulation_plan_digest"]
        if digest_source == "simulation"
        else canonical["plan_digest"]
    )
    with pytest.raises(
        authority.SharedBatteryReservationUnavailable,
        match="energy_hold_reproduced_plan_mismatch",
    ):
        await authority.reserve_shared_battery_energy(
            None,
            tenant_id=SCOPE["tenant_id"],
            project_id=SCOPE["project_id"],
            energy_system_id=SCOPE["energy_system_id"],
            battery_id=SCOPE["battery_id"],
            field_id=SCOPE["field_id"],
            season_id=SCOPE["season_id"],
            energy_capability_digest=payload["capability_digest"],
            battery_observation_digest=payload["evidence"]["battery_observation_digest"],
            plan_digest=supplied_digest,
            idempotency_key="synthetic-must-not-hold",
            requested_kwh=projection["projected_battery_energy_kwh"],
            valid_until=NOW + timedelta(hours=4),
            plan=projection,
            owner_requests=owner_requests,
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    "case",
    [
        "missing_approval",
        "duplicate_approval",
        "rejected",
        "foreign_field",
        "foreign_request",
        "request_changed",
        "outside_approval_window",
        "stale",
        "wrong_capability",
        "real_claim",
        "unsealed",
    ],
)
def test_invalid_synthetic_approval_blocks(approved_demand, case):
    payload, snapshot = approved_demand
    if case == "missing_approval":
        snapshot["approvals"].pop()
    elif case == "duplicate_approval":
        snapshot["approvals"][1] = snapshot["approvals"][0]
    elif case == "rejected":
        snapshot["approvals"][0]["status"] = "pending"
    elif case == "foreign_field":
        snapshot["approvals"][0]["scope"]["field_id"] = "foreign"
    elif case == "foreign_request":
        approval = snapshot["approvals"][0]
        approval["request"]["project_id"] = "foreign"
        approval["request_digest"] = authority._energy_hold_digest(approval["request"])
    elif case == "request_changed":
        snapshot["approvals"][0]["request"]["priority"] = 99
    elif case == "outside_approval_window":
        snapshot["approvals"][0]["valid_until"] = (NOW + timedelta(minutes=30)).isoformat()
    elif case == "stale":
        snapshot["valid_until"] = NOW.isoformat()
    elif case == "wrong_capability":
        snapshot["energy_capability_digest"] = "e" * 64
    elif case == "real_claim":
        snapshot["qualification_scope"] = "field_validated"
    elif case == "unsealed":
        snapshot["evidence_digest"] = "e" * 64
    if case != "unsealed":
        _seal(snapshot)
    with pytest.raises(authority.SharedBatteryReservationUnavailable):
        authority.simulate_shared_battery_approved_demand(
            scope=SCOPE, payload=payload, snapshot=snapshot, now=NOW
        )


def _hold(key, start, charge):
    receipt = {
        **SCOPE,
        "schema_version": "shared_battery_reservation.v1",
        "status": "held",
        "execution_allowed": False,
        "recommendation_only": True,
        "idempotency_key": key,
        "battery_observation_digest": "a" * 64,
        "reserved_micro_kwh": charge,
        "reserved_kwh": charge / 1_000_000,
        "minimum_off_minutes": 0,
        "created_at": start.isoformat(),
        "valid_until": (start + timedelta(minutes=60)).isoformat(),
        "actions": [
            {
                "field_id": SCOPE["field_id"],
                "season_id": SCOPE["season_id"],
                "request_id": "request-" + key,
                "runtime_minutes": 30,
                "hour": start.isoformat(),
                "required_load_ids": ["pump"],
                "expected_total_power_kw": 2 * charge / 1_000_000,
                "battery_energy_kwh": charge / 1_000_000,
            }
        ],
    }
    receipt["reservation_digest"] = authority._energy_hold_digest(receipt)
    return receipt


def _measurement(hold, key, units, sample):
    return _seal(
        {
            "schema_version": "shared_battery_measurement_simulation.v1",
            "qualification_scope": "synthetic_simulation_only",
            "scope": dict(SCOPE),
            "idempotency_key": key,
            "measurement_id": "sim-measurement-" + key,
            "meter_sample_digest": sample,
            "status": "final",
            "quantity": "ac_discharge_micro_kwh",
            "reservation_digest": hold["reservation_digest"],
            "battery_observation_digest": hold["battery_observation_digest"],
            "interval_start": hold["created_at"],
            "interval_end": hold["valid_until"],
            "finalized_at": hold["valid_until"],
            "measured_micro_kwh": units,
        }
    )


@pytest.fixture
def measurements():
    h1 = _hold("one", NOW - timedelta(hours=4), 1_000_001)
    h2 = _hold("two", NOW - timedelta(hours=2), 2_000_000)
    h3 = _hold("three", NOW, 3_000_000)  # active, no final measurement possible
    ledger = {"one": h1, "two": h2, "three": h3}
    return ledger, [
        _measurement(h1, "one", 400_001, "1" * 64),
        _measurement(h2, "two", 0, "2" * 64),
    ]


@pytest.mark.unit
def test_measured_projection_has_no_release_and_does_not_modify_lifetime_charge(
    measurements,
):
    ledger, readings = measurements
    before = deepcopy((ledger, readings))
    result = authority.simulate_shared_battery_measured_settlement(
        scope=SCOPE, ledger=ledger, final_measurements=readings, now=NOW
    )
    assert result["lifetime_charged_micro_kwh"] == 6_000_001
    assert result["synthetic_measured_micro_kwh"] == 400_001
    assert result["unresolved_charged_micro_kwh"] == 3_000_000
    assert result["hypothetical_unused_micro_kwh"] == 2_600_000
    assert result["hypothetical_retained_micro_kwh"] == 3_400_001
    assert result["applied_release_micro_kwh"] == 0
    assert result["owner_authorization_proven"] is result["policy_approved"] is False
    assert result["execution_allowed"] is result["operational_eligible"] is False
    assert (ledger, readings) == before
    assert authority._energy_hold_validate_ledger(ledger, SCOPE) == 6_000_001
    assert (
        authority.simulate_shared_battery_measured_settlement(
            scope=SCOPE, ledger=ledger, final_measurements=readings, now=NOW
        )
        == result
    )


@pytest.mark.unit
def test_missing_measurements_keep_every_hold_charged(measurements):
    ledger, _ = measurements
    result = authority.simulate_shared_battery_measured_settlement(
        scope=SCOPE, ledger=ledger, final_measurements=[], now=NOW
    )
    assert result["unresolved_charged_micro_kwh"] == 6_000_001
    assert result["hypothetical_unused_micro_kwh"] == result["applied_release_micro_kwh"] == 0
    assert result["lifetime_charged_micro_kwh"] == 6_000_001


@pytest.mark.unit
@pytest.mark.parametrize(
    "case",
    [
        "wrong_scope",
        "wrong_reservation",
        "wrong_observation",
        "partial_interval",
        "unfinished",
        "overrun",
        "negative",
        "float",
        "boolean",
        "duplicate_sample",
        "duplicate_id",
        "duplicate_hold",
        "active",
        "overlap",
        "real_claim",
        "quantity",
        "tampered",
    ],
)
def test_invalid_measurement_cannot_project_credit(measurements, case):
    ledger, readings = measurements
    reading = readings[0]
    if case == "wrong_scope":
        reading["scope"]["battery_id"] = "foreign"
    elif case == "wrong_reservation":
        reading["reservation_digest"] = "9" * 64
    elif case == "wrong_observation":
        reading["battery_observation_digest"] = "9" * 64
    elif case == "partial_interval":
        reading["interval_end"] = (NOW - timedelta(hours=3, minutes=1)).isoformat()
    elif case == "unfinished":
        reading["status"] = "partial"
    elif case == "overrun":
        reading["measured_micro_kwh"] = 1_000_002
    elif case == "negative":
        reading["measured_micro_kwh"] = -1
    elif case == "float":
        reading["measured_micro_kwh"] = 1.0
    elif case == "boolean":
        reading["measured_micro_kwh"] = False
    elif case == "duplicate_sample":
        reading["meter_sample_digest"] = readings[1]["meter_sample_digest"]
    elif case == "duplicate_id":
        reading["measurement_id"] = readings[1]["measurement_id"]
    elif case == "duplicate_hold":
        readings.append(deepcopy(reading))
    elif case == "active":
        readings.append(_measurement(ledger["three"], "three", 0, "3" * 64))
    elif case == "overlap":
        ledger["three"] = _hold("three", NOW - timedelta(hours=2), 3_000_000)
    elif case == "real_claim":
        reading["qualification_scope"] = "field_validated"
    elif case == "quantity":
        reading["quantity"] = "net_energy_micro_kwh"
    elif case == "tampered":
        reading["measured_micro_kwh"] = 0
    if case != "tampered":
        _seal(reading)
    before = deepcopy((ledger, readings))
    with pytest.raises(authority.SharedBatteryReservationUnavailable):
        authority.simulate_shared_battery_measured_settlement(
            scope=SCOPE, ledger=ledger, final_measurements=readings, now=NOW
        )
    assert (ledger, readings) == before


@pytest.mark.unit
@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "overlap",
        "reversed_actions",
        "short_rest",
        "previous_hold_rest",
        "next_hold_rest",
        "duplicate_request",
        "missing_power",
        "boolean_power",
        "numeric_text",
        "zero_power",
        "understated_energy",
    ],
)
def test_settlement_rechecks_action_constraints_before_credit(case):
    start = NOW - timedelta(hours=6)
    first = _hold("first", start, 2_000_000)
    first["valid_until"] = (start + timedelta(hours=3)).isoformat()
    first["minimum_off_minutes"] = 90
    action = first["actions"][0]
    action.update(expected_total_power_kw=2, battery_energy_kwh=1)
    later = dict(action, request_id="later", hour=(start + timedelta(hours=2)).isoformat())
    first["actions"].append(later)
    second = _hold("second", start + timedelta(hours=4), 1_000_000)
    if case == "overlap":
        later["hour"] = action["hour"]
    elif case == "reversed_actions":
        first["actions"].reverse()
    elif case == "short_rest":
        later["hour"] = (start + timedelta(minutes=119)).isoformat()
    elif case == "previous_hold_rest":
        second = _hold("second", start + timedelta(minutes=239), 1_000_000)
    elif case == "next_hold_rest":
        second["minimum_off_minutes"] = 91
    elif case == "duplicate_request":
        second["actions"][0]["request_id"] = action["request_id"]
    elif case == "missing_power":
        del action["expected_total_power_kw"]
    elif case == "boolean_power":
        action["expected_total_power_kw"] = True
    elif case == "numeric_text":
        action["expected_total_power_kw"] = "2"
    elif case == "zero_power":
        action["expected_total_power_kw"] = 0
    elif case == "understated_energy":
        action["expected_total_power_kw"] = 2.000001  # Half a micro-kWh must round up.

    # Re-seal both layers; ledger map order is irrelevant, action order is binding.
    ledger = {"second": second, "first": first}
    for hold in ledger.values():
        del hold["reservation_digest"]
        hold["reservation_digest"] = authority._energy_hold_digest(hold)
    readings = [
        _measurement(first, "first", 0, "1" * 64),
        _measurement(second, "second", 0, "2" * 64),
    ]
    before = deepcopy((ledger, readings))
    if case == "valid":
        result = authority.simulate_shared_battery_measured_settlement(
            scope=SCOPE, ledger=ledger, final_measurements=readings, now=NOW
        )
        assert result["hypothetical_unused_micro_kwh"] == 3_000_000
        assert result["applied_release_micro_kwh"] == 0
    else:
        with pytest.raises(authority.SharedBatteryReservationUnavailable):
            authority.simulate_shared_battery_measured_settlement(
                scope=SCOPE, ledger=ledger, final_measurements=readings, now=NOW
            )
    assert (ledger, readings) == before


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("scope", "scope_required"),
        ("incomplete", "complete_request_set_required"),
        ("extra_approval", "complete_request_set_required"),
        ("duplicate_id", "complete_request_set_required"),
        ("repeated_request", "approval_invalid"),
        ("different_request", "approval_invalid"),
        ("missing_expiry", "invalid_input"),
        ("unavailable_load", "replay_unavailable"),
    ],
)
def test_synthetic_demand_refuses_invalid_manifest_before_returning_a_plan(
    approved_demand, case, reason
):
    payload, snapshot = approved_demand
    scope = dict(SCOPE)
    approval = snapshot["approvals"][0]
    if case == "scope":
        scope.pop("physical_identity_digest")
    elif case == "incomplete":
        snapshot["approvals"].pop()
    elif case == "extra_approval":
        snapshot["approvals"].append(deepcopy(approval))
    elif case == "duplicate_id":
        snapshot["approved_request_ids"][1] = snapshot["approved_request_ids"][0]
    elif case == "repeated_request":
        # A distinct approval identifier does not authorize a request twice.
        snapshot["approvals"][1] = {**deepcopy(approval), "approval_id": "another-approval"}
    elif case == "different_request":
        snapshot["approved_request_ids"][0] = "foreign"
    elif case == "missing_expiry":
        del snapshot["valid_until"]
    elif case == "unavailable_load":
        approval["request"]["required_load_ids"] = ["missing-pump"]
        approval["request_digest"] = authority._energy_hold_digest(approval["request"])
    _seal(snapshot)
    with pytest.raises(
        authority.SharedBatteryReservationUnavailable, match=f"^energy_simulation_{reason}$"
    ):
        authority.simulate_shared_battery_approved_demand(
            scope=scope, payload=payload, snapshot=snapshot, now=NOW
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("ledger", "ledger_required"),
        ("too_many", "measurement_count_invalid"),
        ("late_hold", "hold_interval_invalid"),
        ("missing_start", "invalid_input"),
    ],
)
def test_settlement_refuses_malformed_input_before_credit(measurements, case, reason):
    ledger, readings = measurements
    if case == "ledger":
        ledger = []
    elif case == "too_many":
        readings *= 2
    else:
        hold = ledger["one"]
        if case == "late_hold":
            hold["created_at"] = (NOW - timedelta(hours=3, minutes=59)).isoformat()
        else:
            del hold["created_at"]
        hold.pop("reservation_digest")
        hold["reservation_digest"] = authority._energy_hold_digest(hold)
    before = deepcopy((ledger, readings))
    with pytest.raises(
        authority.SharedBatteryReservationUnavailable, match=f"^energy_simulation_{reason}$"
    ):
        authority.simulate_shared_battery_measured_settlement(
            scope=SCOPE, ledger=ledger, final_measurements=readings, now=NOW
        )
    assert (ledger, readings) == before
