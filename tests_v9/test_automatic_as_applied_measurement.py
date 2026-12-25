"""APPLIED-IRRIGATION-NEVER-MEASURED-01 — the pure contract of automatic as-applied measurement.

A fixed-block (valve) run is bounded by device-confirmed acks; its volume is measured (meter
delta), derived (flow x confirmed interval) or provisional (estimate, never booked). Units are
explicit, resets and same-instant conflicts are never read as consumption, and meter vs flow
disagreement keeps the meter and names the conflict. Live PostgreSQL behaviour (producer, RLS,
replay, late arrival, ledger, next decision) is in test_automatic_as_applied_producer_live_pg.py.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
if str(_PLATFORM) not in sys.path:
    sys.path.insert(0, str(_PLATFORM))

from api import canonical_as_applied_irrigation as aa  # noqa: E402

T0 = datetime(2026, 12, 20, 6, 0, tzinfo=UTC)
D = "d" * 64
TENANT = "00000000-0000-0000-0000-0000000000a1"
MACHINE = "00000000-0000-0000-0000-0000000000b1"
CONTROLLER = "00000000-0000-0000-0000-0000000000c1"


def _plan(volume=100.0, area=2.0):
    return aa.build_authorized_irrigation_plan(
        tenant_id=TENANT,
        field_id="f1",
        season_id="s1",
        machine_id=MACHINE,
        controller_id=CONTROLLER,
        decision_id="dec",
        authorization_id="auth",
        execution_plan_id="plan-1",
        planned_start_at=T0,
        planned_end_at=T0 + timedelta(minutes=30),
        planned_depth_mm=volume / (area * 10.0),
        planned_volume_m3=volume,
        planned_area_ha=area,
        irrigation_capability_digest=D,
        commissioning_certification_digest=D,
        decision_content_digest=D,
    )


def _receipt(state, minutes, seq):
    return aa.build_execution_receipt(
        tenant_id=TENANT,
        field_id="f1",
        machine_id=MACHINE,
        controller_id=CONTROLLER,
        execution_plan_id="plan-1",
        receipt_id=f"r{seq}",
        state=state,
        sequence_number=seq,
        observed_at=T0 + timedelta(minutes=minutes),
        controller_command_digest=D,
        payload_digest=D,
    )


def _obs(kind, minutes, value, seq, unit=None, device=None):
    return aa.build_as_applied_observation(
        tenant_id=TENANT,
        field_id="f1",
        machine_id=MACHINE,
        controller_id=CONTROLLER,
        execution_plan_id="plan-1",
        observation_type=kind,
        sequence_number=seq,
        observed_at=T0 + timedelta(minutes=minutes),
        value=value,
        unit=unit or ("m3" if kind == aa.METER_OBSERVATION_TYPE else "lps"),
        source_message_id=f"plan-1|{device or 'wm1'}|s|{seq}",
        payload_digest=D,
    )


CONFIRMED = [_receipt("running", 0, 1), _receipt("completed", 30, 2)]
NOW = T0 + timedelta(hours=1)


def _truth(receipts=CONFIRMED, observations=(), plan=None):
    return aa.build_fixed_block_as_applied_truth(
        plan=plan or _plan(), receipts=list(receipts), observations=list(observations), now=NOW
    )


def _meter(start, end, extra=()):
    return [
        _obs(aa.METER_OBSERVATION_TYPE, -5, start, 10),
        *extra,
        _obs(aa.METER_OBSERVATION_TYPE, 35, end, 19),
    ]


def test_meter_reading_is_measured_and_ledger_eligible():
    truth = _truth(observations=_meter(1000.0, 1090.0))
    assert truth.volume_quality == aa.VOLUME_QUALITY_MEASURED
    assert truth.status == "verified" and truth.water_ledger_eligible
    assert truth.actual_volume_m3 == pytest.approx(90.0)
    assert truth.actual_depth_mm == pytest.approx(4.5)  # 90 m3 over 2 ha
    event = aa.as_applied_truth_to_water_ledger_event(truth)
    assert event["status"] == "available" and event["volume_quality"] == "measured_meter"


def test_flow_times_confirmed_interval_is_derived():
    flows = [_obs("flow", m, 50.0, 30 + m) for m in (5, 10, 20, 25)]
    truth = _truth(observations=flows)
    assert truth.volume_quality == aa.VOLUME_QUALITY_DERIVED
    assert truth.actual_volume_m3 == pytest.approx(50.0 * 30 * 0.06)  # 90 m3
    assert truth.water_ledger_eligible


def test_flow_outside_the_confirmed_interval_is_not_evidence():
    truth = _truth(observations=[_obs("flow", 45, 50.0, 40)])
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL


def test_no_telemetry_is_provisional_never_measured_never_booked():
    truth = _truth()
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    assert truth.actual_volume_m3 is None and truth.actual_depth_mm is None
    assert truth.provisional_volume_m3 == pytest.approx(100.0)
    assert truth.status == "blocked" and not truth.water_ledger_eligible
    assert "AS_APPLIED_VOLUME_NOT_MEASURED" in truth.blocking_reasons
    assert aa.as_applied_truth_to_water_ledger_event(truth)["status"] == "blocked"


def test_unconfirmed_close_makes_even_a_meter_provisional():
    # The firmware's duration auto-close is a mesh broadcast: no MQTT ack bounds the run.
    truth = _truth(receipts=[_receipt("running", 0, 1)], observations=_meter(1000.0, 1090.0))
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    assert "CLOSE_NOT_DEVICE_CONFIRMED" in truth.blocking_reasons


def test_unconfirmed_open_is_provisional():
    truth = _truth(receipts=[_receipt("completed", 30, 2)], observations=_meter(1.0, 91.0))
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    assert "OPEN_NOT_DEVICE_CONFIRMED" in truth.blocking_reasons


def test_ledger_event_refuses_an_estimate_even_if_marked_verified():
    truth = _truth(observations=_meter(1000.0, 1090.0))
    forged = aa.CanonicalAsAppliedIrrigationTruth(
        **{**truth.to_dict(), "volume_quality": aa.VOLUME_QUALITY_PROVISIONAL}
    )
    assert aa.as_applied_truth_to_water_ledger_event(forged) == {
        "status": "blocked",
        "blocking_reasons": ["AS_APPLIED_VOLUME_NOT_MEASURED"],
    }


def test_meter_reset_is_never_negative_and_marks_the_interval_unreliable():
    reset = _obs(aa.METER_OBSERVATION_TYPE, 10, 3.0, 12)  # 1000 -> 3: rollover/replacement
    truth = _truth(observations=_meter(1000.0, 40.0, extra=[reset]))
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    meter = truth.measurement["meter"]
    assert meter["reliable"] is False and meter["volume_m3"] is None
    assert meter["resets"] == [
        {"at": (T0 + timedelta(minutes=10)).isoformat(), "from_m3": 1000.0, "to_m3": 3.0}
    ]
    assert "METER_RESET_IN_INTERVAL" in truth.limitations
    # With flow present the run falls back to derived, still naming the reset.
    flows = [_obs("flow", m, 50.0, 30 + m) for m in (5, 10, 20, 25)]
    fallback = _truth(observations=[*_meter(1000.0, 40.0, extra=[reset]), *flows])
    assert fallback.volume_quality == aa.VOLUME_QUALITY_DERIVED
    assert "METER_RESET_IN_INTERVAL" in fallback.limitations


def test_reset_outside_the_interval_does_not_matter():
    early = [_obs(aa.METER_OBSERVATION_TYPE, -60, 5000.0, 5)]  # then 1000 at -5: an old reset
    truth = _truth(observations=[*early, *_meter(1000.0, 1090.0)])
    assert truth.volume_quality == aa.VOLUME_QUALITY_MEASURED
    assert truth.actual_volume_m3 == pytest.approx(90.0)


def test_conflicting_readings_at_one_instant_are_not_read_as_consumption():
    a = _obs(aa.METER_OBSERVATION_TYPE, 15, 1040.0, 13)
    b = _obs(aa.METER_OBSERVATION_TYPE, 15, 1070.0, 14)
    truth = _truth(observations=_meter(1000.0, 1090.0, extra=[a, b]))
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    assert "METER_READINGS_CONFLICT_SAME_INSTANT" in truth.limitations


def test_meter_wins_over_flow_time_and_the_conflict_is_named_not_averaged():
    flows = [_obs("flow", m, 20.0, 30 + m) for m in (5, 10, 20, 25)]  # 36 m3 by flow x time
    truth = _truth(observations=[*_meter(1000.0, 1090.0), *flows])
    assert truth.volume_quality == aa.VOLUME_QUALITY_MEASURED
    assert truth.actual_volume_m3 == pytest.approx(90.0)  # not (90+36)/2
    conflict = truth.measurement["conflict"]
    assert conflict["kind"] == "METER_FLOW_TIME_CONFLICT"
    assert conflict["resolution"] == "meter_wins"
    assert "METER_FLOW_TIME_CONFLICT_METER_WINS" in truth.limitations


def test_agreeing_meter_and_flow_record_no_conflict():
    flows = [_obs("flow", m, 50.0, 30 + m) for m in (5, 10, 20, 25)]  # 90 m3
    truth = _truth(observations=[*_meter(1000.0, 1092.0), *flows])
    assert truth.measurement["conflict"] is None


def test_overrun_is_recorded_and_surfaced_not_blocked():
    truth = _truth(observations=_meter(1000.0, 1150.0))  # 150 m3 against 100 planned
    assert truth.status == "verified" and truth.actual_volume_m3 == pytest.approx(150.0)
    assert truth.measurement["overrun_m3"] == pytest.approx(50.0)
    assert "OVERRUN_ABOVE_PLAN" in truth.limitations


@pytest.mark.parametrize(
    ("value", "unit", "m3"),
    [
        (2.0, "m3", 2.0),
        (2500.0, "L", 2.5),
        (2500.0, "litre", 2.5),
        (100.0, "gal_us", 0.3785411784),
        (100.0, "gal_imp", 0.454609),
    ],
)
def test_meter_units_are_explicit(value, unit, m3):
    assert aa.meter_volume_to_m3(value, unit) == pytest.approx(m3)


@pytest.mark.parametrize(
    ("value", "unit", "lps"),
    [
        (2.0, "lps", 2.0),
        (2.0, "L/s", 2.0),
        (36.0, "m3/h", 10.0),
        (60.0, "gpm_us", 3.785411784),
        (60.0, "gpm_imp", 4.54609),
    ],
)
def test_flow_units_are_explicit(value, unit, lps):
    assert aa.flow_rate_to_lps(value, unit) == pytest.approx(lps)


@pytest.mark.parametrize(
    ("unit", "reason"),
    [
        ("gal", "METER_VOLUME_UNIT_AMBIGUOUS:gal"),
        ("ft3", "METER_VOLUME_UNIT_UNKNOWN:ft3"),
        ("", "METER_VOLUME_UNIT_UNKNOWN:-"),
    ],
)
def test_unknown_or_ambiguous_volume_unit_is_refused(unit, reason):
    with pytest.raises(ValueError, match=reason):
        aa.meter_volume_to_m3(1.0, unit)


def test_unknown_flow_unit_is_refused():
    with pytest.raises(ValueError, match="FLOW_RATE_UNIT_AMBIGUOUS:gpm"):
        aa.flow_rate_to_lps(1.0, "gpm")
    with pytest.raises(ValueError, match="FLOW_RATE_UNIT_UNKNOWN:cfs"):
        aa.flow_rate_to_lps(1.0, "cfs")


def test_meter_observation_unit_is_m3_only():
    with pytest.raises(ValueError, match="AS_APPLIED_OBSERVATION_UNIT_MISMATCH"):
        _obs(aa.METER_OBSERVATION_TYPE, 0, 1.0, 1, unit="L")


def test_quality_is_digest_bound():
    measured = _truth(observations=_meter(1000.0, 1090.0))
    again = _truth(observations=_meter(1000.0, 1090.0))
    flows = [_obs("flow", m, 50.0, 30 + m) for m in (5, 10, 20, 25)]
    derived = _truth(observations=flows)  # also 90 m3, but derived
    assert measured.as_applied_digest == again.as_applied_digest
    assert derived.actual_volume_m3 == pytest.approx(measured.actual_volume_m3)
    assert derived.as_applied_digest != measured.as_applied_digest


def test_swept_controller_truth_names_its_quality():
    # The M2.11 contract is unchanged; its flow x runtime volume is labelled derived.
    plan = _plan(volume=60.0, area=5.0)
    receipts = [_receipt("running", 0, 1), _receipt("completed", 22, 2)]
    observations = [
        _obs("flow", 5, 50.0, 3),
        _obs("pressure", 6, 2.5, 4, unit="bar"),
        _obs("runtime", 7, 20.0, 5, unit="minutes"),
        _obs("position", 8, 0.0, 6, unit="percent"),
        _obs("position", 9, 100.0, 7, unit="percent"),
    ]
    truth = aa.build_canonical_as_applied_irrigation_truth(
        plan=plan, receipts=receipts, observations=observations, now=T0 + timedelta(minutes=25)
    )
    assert truth.status == "verified"
    assert truth.volume_quality == aa.VOLUME_QUALITY_DERIVED


# ── review of #2010: one series per meter, tight and exclusive brackets, real flow coverage ──


def test_two_meters_are_never_merged_into_one_series():
    # Review L1: meter A 1000 before, meter B 5000 after read as 4000 m3 measured.
    truth = _truth(
        observations=[
            _obs(aa.METER_OBSERVATION_TYPE, -5, 1000.0, 10, device="wmA"),
            _obs(aa.METER_OBSERVATION_TYPE, 35, 5000.0, 11, device="wmB"),
        ]
    )
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    assert truth.actual_volume_m3 is None
    assert "METER_SERIES_AMBIGUOUS" in truth.limitations


def test_a_bracket_hours_away_is_not_a_measurement():
    # Review P8: readings ~6 h either side of a 30-minute run bracket other water.
    truth = _truth(
        observations=[
            _obs(aa.METER_OBSERVATION_TYPE, -355, 0.0, 10),
            _obs(aa.METER_OBSERVATION_TYPE, 385, 900.0, 11),
        ]
    )
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    assert {"METER_START_READING_REQUIRED", "METER_END_READING_REQUIRED"} <= set(truth.limitations)


def test_a_bracket_spanning_another_run_is_not_booked_twice():
    # Review P2/L2: readings at -5 and 75 span run A (0-30) and run B (40-70).
    obs = [
        _obs(aa.METER_OBSERVATION_TYPE, -5, 1000.0, 10),
        _obs(aa.METER_OBSERVATION_TYPE, 75, 1200.0, 11),
    ]
    run_b = [_receipt("running", 40, 31), _receipt("completed", 70, 32)]
    a = aa.build_fixed_block_as_applied_truth(
        plan=_plan(),
        receipts=CONFIRMED,
        observations=obs,
        now=NOW + timedelta(hours=2),
        other_run_intervals=[(T0 + timedelta(minutes=40), T0 + timedelta(minutes=70))],
    )
    b = aa.build_fixed_block_as_applied_truth(
        plan=_plan(),
        receipts=run_b,
        observations=obs,
        now=NOW + timedelta(hours=2),
        other_run_intervals=[(T0, T0 + timedelta(minutes=30))],
    )
    assert a.volume_quality == b.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL


def test_a_reading_between_two_runs_splits_the_water_once():
    # A reading between A's close and B's open ends A and starts B: the total is counted once.
    obs = [
        _obs(aa.METER_OBSERVATION_TYPE, -5, 1000.0, 10),
        _obs(aa.METER_OBSERVATION_TYPE, 35, 1090.0, 11),
        _obs(aa.METER_OBSERVATION_TYPE, 75, 1200.0, 12),
    ]
    a = aa.build_fixed_block_as_applied_truth(
        plan=_plan(),
        receipts=CONFIRMED,
        observations=obs,
        now=NOW + timedelta(hours=2),
        other_run_intervals=[(T0 + timedelta(minutes=40), T0 + timedelta(minutes=70))],
    )
    b = aa.build_fixed_block_as_applied_truth(
        plan=_plan(),
        receipts=[_receipt("running", 40, 31), _receipt("completed", 70, 32)],
        observations=obs,
        now=NOW + timedelta(hours=2),
        other_run_intervals=[(T0, T0 + timedelta(minutes=30))],
    )
    assert a.volume_quality == b.volume_quality == aa.VOLUME_QUALITY_MEASURED
    assert a.actual_volume_m3 + b.actual_volume_m3 == pytest.approx(200.0)


def test_one_flow_sample_is_not_derived():
    # Review P6: one sample at the open, extrapolated over 30 minutes.
    truth = _truth(observations=[_obs("flow", 0, 50.0, 51)])
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    assert "FLOW_SAMPLES_INSUFFICIENT" in truth.limitations


def test_flow_samples_bunched_at_one_end_are_not_derived():
    truth = _truth(observations=[_obs("flow", m, 50.0, 60 + m) for m in (1, 2, 3)])
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    assert "FLOW_SAMPLES_INSUFFICIENT" in truth.limitations


def test_flow_from_two_devices_is_ambiguous():
    flows = [
        _obs("flow", m, 50.0, 61 + m, device="fA" if m < 15 else "fB") for m in (5, 10, 20, 25)
    ]
    truth = _truth(observations=flows)
    assert "FLOW_SERIES_AMBIGUOUS" in truth.limitations
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL


@pytest.mark.parametrize(
    ("meter_m3", "flow_m3", "conflict"),
    [(100.0, 117.5, True), (117.5, 100.0, False), (100.0, 85.0, False), (100.0, 84.0, True)],
)
def test_conflict_is_measured_against_the_meter(meter_m3, flow_m3, conflict):
    lps = flow_m3 / (30 * 0.06)
    obs = [
        _obs(aa.METER_OBSERVATION_TYPE, -1, 0.0, 41),
        _obs(aa.METER_OBSERVATION_TYPE, 31, meter_m3, 42),
        *[_obs("flow", m, lps, 43 + m) for m in (5, 10, 20, 25)],
    ]
    truth = _truth(observations=obs)
    assert truth.actual_volume_m3 == pytest.approx(meter_m3)
    assert (truth.measurement["conflict"] is not None) is conflict


def test_valve_profile_is_digest_bound_and_swept_digest_unchanged():
    swept = _plan()
    valve = aa.build_authorized_irrigation_plan(
        **{
            k: v
            for k, v in swept.to_dict().items()
            if k not in {"plan_digest", "application_profile"}
        },
        application_profile=aa.PROFILE_FIXED_BLOCK_VALVE,
    )
    assert valve.plan_digest != swept.plan_digest
    assert swept.application_profile == aa.PROFILE_SWEPT_CONTROLLER
    with pytest.raises(ValueError, match="APPLICATION_PROFILE_INVALID"):
        aa.build_authorized_irrigation_plan(
            **{
                k: v
                for k, v in swept.to_dict().items()
                if k not in {"plan_digest", "application_profile"}
            },
            application_profile="pivot",
        )


def test_a_bracket_inside_the_tolerance_that_spans_a_short_run_is_unreliable():
    # Run B (32-36) sits between A's close (30) and A's end reading (39): A's delta holds B's water.
    obs = [
        _obs(aa.METER_OBSERVATION_TYPE, -2, 1000.0, 10),
        _obs(aa.METER_OBSERVATION_TYPE, 39, 1100.0, 11),
    ]
    truth = aa.build_fixed_block_as_applied_truth(
        plan=_plan(),
        receipts=CONFIRMED,
        observations=obs,
        now=NOW,
        other_run_intervals=[(T0 + timedelta(minutes=32), T0 + timedelta(minutes=36))],
    )
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    assert "METER_BRACKET_SPANS_ANOTHER_RUN" in truth.limitations


def test_a_meter_reading_with_no_identified_device_is_not_a_measurement():
    # Review P1: two readings with no device identity may come from two meters.
    def bare(minutes, value, seq):
        return aa.build_as_applied_observation(
            tenant_id=TENANT,
            field_id="f1",
            machine_id=MACHINE,
            controller_id=CONTROLLER,
            execution_plan_id="plan-1",
            observation_type=aa.METER_OBSERVATION_TYPE,
            sequence_number=seq,
            observed_at=T0 + timedelta(minutes=minutes),
            value=value,
            unit="m3",
            source_message_id=f"m{seq}",
            payload_digest=D,
        )

    truth = _truth(observations=[bare(-5, 100.0, 11), bare(35, 5000.0, 12)])
    assert truth.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    assert "METER_SERIES_UNIDENTIFIED" in truth.limitations


def test_flow_needs_two_samples_in_each_half_of_the_interval():
    # Review c02/P4: two samples at the two ends of the first half are not the whole run.
    first_half = _truth(observations=[_obs("flow", m, 50.0, 70 + m) for m in (1, 14)])
    assert first_half.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    one_per_half = _truth(observations=[_obs("flow", m, 50.0, 70 + m) for m in (1, 16)])
    assert one_per_half.volume_quality == aa.VOLUME_QUALITY_PROVISIONAL
    both = _truth(observations=[_obs("flow", m, 50.0, 70 + m) for m in (1, 14, 16, 29)])
    assert both.volume_quality == aa.VOLUME_QUALITY_DERIVED


def test_a_zero_meter_against_measured_flow_is_a_named_conflict():
    # K16: the meter did not move while flow was measured: unbounded gap, named, meter kept.
    flows = [_obs("flow", m, 50.0, 80 + m) for m in (5, 10, 20, 25)]
    truth = _truth(observations=[*_meter(1000.0, 1000.0), *flows])
    assert truth.volume_quality == aa.VOLUME_QUALITY_MEASURED
    assert truth.actual_volume_m3 == pytest.approx(0.0)
    conflict = truth.measurement["conflict"]
    assert conflict is not None and conflict["relative_gap_to_meter"] is None
    assert "METER_FLOW_TIME_CONFLICT_METER_WINS" in truth.limitations
    # The reading is kept, but it proves no zero: the run is held, not booked as 0 mm.
    assert (truth.status, conflict["resolution"]) == ("blocked", "held")
    assert truth.blocking_reasons == ["METER_ZERO_WHILE_FLOW_MEASURED"]
    assert aa.as_applied_truth_to_water_ledger_event(truth)["status"] == "blocked"


@pytest.mark.parametrize(
    "rates", [(0.0, 50.0, 50.0, 50.0), (50.0, 50.0, 50.0, 0.0), (0.0, 0.0, 50.0, 0.0)]
)
def test_a_still_meter_is_held_when_only_some_flow_samples_show_water(rates):
    flows = [
        _obs("flow", minute, rate, 80 + minute)
        for minute, rate in zip((5, 10, 20, 25), rates, strict=True)
    ]
    truth = _truth(observations=[*_meter(1000.0, 1000.0), *flows])
    assert truth.actual_volume_m3 == pytest.approx(0.0)
    assert (truth.status, truth.blocking_reasons) == ("blocked", ["METER_ZERO_WHILE_FLOW_MEASURED"])
    assert aa.as_applied_truth_to_water_ledger_event(truth)["status"] == "blocked"


def test_a_still_meter_without_flow_is_a_true_zero():
    flows = [_obs("flow", minute, 0.0, 80 + minute) for minute in (5, 10, 20, 25)]
    truth = _truth(observations=[*_meter(1000.0, 1000.0), *flows])
    assert truth.actual_volume_m3 == pytest.approx(0.0)
    assert truth.blocking_reasons == []


def test_command_open_intervals_pair_acks_and_skip_the_own_plan():
    import api.irrigation_closed_loop_runtime as rt

    def cmd(verb, minute, payload=None):
        return {
            "command": verb,
            "payload": payload or {},
            "device_acked_at": T0 + timedelta(minutes=minute),
        }

    commands = [
        cmd("open", 0, {"execution_plan_id": "own", "duration_sec": 1800}),
        cmd("close", 30, {"execution_plan_id": "own"}),
        cmd("open", 32, {"execution_plan_id": "b", "duration_sec": 1800}),
        cmd("close", 62, {"execution_plan_id": "b"}),
        cmd("open", 100, {"duration_sec": 120}),  # manual, closed by its own timer
        cmd("open", 200),  # no duration: the device's fail-safe maximum
    ]
    assert rt.command_open_intervals(commands, own_plan_id="own") == [
        (T0 + timedelta(minutes=32), T0 + timedelta(minutes=62)),
        (T0 + timedelta(minutes=100), T0 + timedelta(minutes=102)),
        (T0 + timedelta(minutes=200), T0 + timedelta(minutes=230)),
    ]


# ── the scheduled settlement: what decision-service must say before a run is registered ──
def _state(**over):
    state = {
        "operation_type": "irrigation",
        "execution_plan_id": "plan-1",
        "decision_id": "dec",
        "decision_value_digest": D,
        "field_id": "f1",
        "season_id": "s1",
        "planned_start": T0.isoformat(),
        "planned_end": (T0 + timedelta(minutes=30)).isoformat(),
        "target_zone_ids": ["f1"],
        "constraints": {"max_irrigation_mm": 5, "max_amount_mm": 4.5},
        "dispatch_authorization_id": "auth",
        "authorized_at": T0.isoformat(),
        "execution_request": {
            "execution_request_id": "exec-1",
            "target_id": "valve-1",
            "command_payload": {},
        },
    }
    return state | over


_COMMAND = {"command_id": "exec-1", "device_id": "valve-1", "field_id": "f1"}


def test_plan_inputs_take_the_tightest_approved_depth_and_ignore_expiry():
    import api.irrigation_closed_loop_runtime as rt

    out = rt.dispatched_plan_inputs(_state(review_state="rejected", expired=True), _COMMAND)
    assert out["planned_depth_mm"] == 4.5
    assert (out["field_id"], out["season_id"], out["authorization_id"]) == ("f1", "s1", "auth")


def test_the_command_is_recognised_by_its_idempotency_key():
    import api.irrigation_closed_loop_runtime as rt

    for payload in ({"payload": {"idempotency_key": "k1"}}, {"idempotency_key": "k1"}):
        request = _state()["execution_request"] | {"command_payload": payload}
        state = _state(execution_request=request)
        assert rt.dispatched_plan_inputs(state, _COMMAND | {"command_id": "k1"})
        with pytest.raises(rt._Unsettleable, match="COMMAND_IS_NOT_THE_PLANS_DISPATCH"):
            rt.dispatched_plan_inputs(state, _COMMAND)


@pytest.mark.parametrize(
    ("over", "command", "reason"),
    [
        ({"operation_type": "spraying"}, {}, "PLAN_IS_NOT_IRRIGATION"),
        ({"dispatch_authorization_id": None}, {}, "PLAN_HAS_NO_AUTHORIZED_DISPATCH"),
        ({"execution_request": None}, {}, "PLAN_HAS_NO_AUTHORIZED_DISPATCH"),
        ({}, {"command_id": "exec-2"}, "COMMAND_IS_NOT_THE_PLANS_DISPATCH"),
        ({}, {"device_id": "valve-2"}, "COMMAND_IS_NOT_THE_PLANS_DISPATCH"),
        ({}, {"field_id": "f2"}, "DECISION_FIELD_UNKNOWN_OR_DIFFERENT"),
        ({"field_id": None}, {}, "DECISION_FIELD_UNKNOWN_OR_DIFFERENT"),
        ({"season_id": None}, {}, "DECISION_SEASON_UNKNOWN"),
        ({"planned_end": None}, {}, "PLAN_WINDOW_UNKNOWN"),
        ({"target_zone_ids": ["f1", "zone-7"]}, {}, "PLAN_ZONE_AREA_UNKNOWN"),
        ({"decision_value_digest": None}, {}, "PLAN_DECISION_VERSION_UNKNOWN"),
        ({"constraints": {}}, {}, "PLAN_APPROVES_NO_DEPTH"),
        ({"constraints": {"max_irrigation_mm": 0}}, {}, "PLAN_APPROVES_NO_DEPTH"),
        ({"constraints": {"max_irrigation_mm": True}}, {}, "PLAN_APPROVES_NO_DEPTH"),
    ],
)
def test_a_plan_missing_a_recorded_fact_is_refused_by_name(over, command, reason):
    import api.irrigation_closed_loop_runtime as rt

    with pytest.raises(rt._Unsettleable) as refused:
        rt.dispatched_plan_inputs(_state(**over), _COMMAND | command)
    assert str(refused.value) == reason


def _sealed(**over):
    openings = [
        {
            "run_opening": number,
            "execution_request_id": f"exec-{number}",
            "target_id": "valve-1",
            "command_payload": {"payload": {"idempotency_key": f"run:auth:{number}"}},
        }
        for number in (1, 2, 3)
    ]
    state = _state(
        operation_type="automatic_irrigation",
        execution_request=openings[0],
        automatic_run={"openings": openings},
        constraints={"planned_volume_m3": 90.0, "opening_count": 3, "irrigated_area_ha": 2.0},
    )
    return state | over


_SECOND = _COMMAND | {"command_id": "run:auth:2", "run_opening": "2"}


def test_an_opening_of_a_sealed_run_takes_its_equal_share_of_the_signed_volume():
    import api.irrigation_closed_loop_runtime as rt

    out = rt.dispatched_plan_inputs(_sealed(), _SECOND)
    assert (out["run_opening"], out["planned_volume_m3"], out["planned_area_ha"]) == (2, 30.0, 2.0)
    assert out["planned_depth_mm"] == 1.5


@pytest.mark.parametrize(
    ("over", "command", "reason"),
    [
        ({}, {"run_opening": None}, "COMMAND_NAMES_NO_OPENING_OF_THE_RUN"),
        ({}, {"run_opening": "3"}, "COMMAND_IS_NOT_THE_PLANS_DISPATCH"),
        ({}, {"run_opening": "4"}, "PLAN_HAS_NO_AUTHORIZED_DISPATCH"),
        ({}, {"device_id": "valve-2"}, "COMMAND_IS_NOT_THE_PLANS_DISPATCH"),
        ({"automatic_run": None}, {}, "PLAN_HAS_NO_AUTHORIZED_DISPATCH"),
        ({"operation_type": "irrigation"}, {}, "PLAN_IS_NOT_AN_AUTOMATIC_RUN"),
        ({"constraints": {"max_irrigation_mm": 5}}, {}, "PLAN_APPROVES_NO_VOLUME"),
        (
            {"constraints": {"planned_volume_m3": 90, "opening_count": 3, "irrigated_area_ha": 0}},
            {},
            "PLAN_APPROVES_NO_VOLUME",
        ),
        (
            {
                "constraints": {
                    "planned_volume_m3": True,
                    "opening_count": 3,
                    "irrigated_area_ha": 2.0,
                }
            },
            {},
            "PLAN_APPROVES_NO_VOLUME",
        ),
    ],
)
def test_an_opening_that_is_not_the_sealed_runs_is_refused_by_name(over, command, reason):
    import api.irrigation_closed_loop_runtime as rt

    with pytest.raises(rt._Unsettleable) as refused:
        rt.dispatched_plan_inputs(_sealed(**over), _SECOND | command)
    assert str(refused.value) == reason


def _delivery():
    plan = _plan()
    truth = _truth(observations=_meter(1000, 1090), plan=plan)
    event = aa.as_applied_truth_to_water_ledger_event(truth)
    return plan, {
        **event,
        "status": "reconciled",
        "ledger_booked": True,
        "reconciled": True,
        "water_ledger_event_digest": event["ledger_event_digest"],
        "execution_plan_digest": plan.plan_digest,
        "authorization_digest": plan.plan_digest,
        "truth": truth.to_dict(),
    }


def test_automatic_delivery_retains_measured_depth_and_unknown_response():
    from api.irrigation_closed_loop_learning import build_automatic_delivery_evidence

    plan, booking = _delivery()
    evidence = build_automatic_delivery_evidence(plan=plan, reconciliation=booking)
    assert evidence.applied_volume_m3 == pytest.approx(90)
    assert evidence.actual_depth_mm == pytest.approx(4.5)
    assert evidence.planned_depth_mm == pytest.approx(5)
    assert evidence.outcome_status == "degraded"
    assert evidence.expected_depletion_after_mm is None
    assert evidence.depletion_after_mm is None
    assert evidence.yield_t_ha is None
    assert "NO_INDEPENDENT_POST_IRRIGATION_MEASUREMENT" in evidence.reason_codes


def _opening(number, m3, observations=None, **booking):
    """The delivery of one opening of a sealed run."""
    from dataclasses import replace

    plan, booked = _delivery()
    plan = replace(plan, run_opening=number, plan_digest=f"{number:064x}")
    metered = _meter(1000, 1000 + m3) if observations is None else observations
    truth = _truth(observations=metered, plan=plan)
    event = aa.as_applied_truth_to_water_ledger_event(truth)
    return plan, {
        **booked,
        **event,
        "status": "reconciled",
        "water_ledger_event_digest": event["ledger_event_digest"],
        "execution_plan_digest": plan.plan_digest,
        "authorization_digest": plan.plan_digest,
        "truth": truth.to_dict(),
        **booking,
    }


def test_a_sealed_run_is_the_sum_of_its_openings():
    from api.irrigation_closed_loop_learning import build_automatic_run_evidence

    openings = [
        _opening(1, 90, depletion_before_mm=20.0, applied_balance_depletion_mm=16.4),
        # As the ledger books it: on the same day each opening finds the same balance.
        _opening(2, 60, depletion_before_mm=20.0, applied_balance_depletion_mm=17.6),
    ]
    whole, booking = build_automatic_run_evidence(
        openings, signed_openings=4, end_reason="field_rained_since"
    )
    assert (whole.applied_volume_m3, whole.planned_depth_mm) == (150, 20)
    assert whole.actual_depth_mm == pytest.approx(7.5) == booking["applied_depth_mm"]
    assert booking["applied_volume_m3"] == 150, "the record holds every opening, not the last"
    assert (whole.depletion_before_mm, whole.depletion_after_mm) == (20.0, pytest.approx(14.0))
    assert whole.expected_depletion_after_mm is None
    assert whole.reason_codes == [
        "NO_INDEPENDENT_POST_IRRIGATION_MEASUREMENT",
        "RUN_ENDED_EARLY:field_rained_since",
    ]
    # Over midnight: the second day found the first day's water and the crop's use in its balance.
    night = [
        _opening(
            1, 90, depletion_before_mm=before, applied_balance_depletion_mm=after, ledger_date=day
        )
        for before, after, day in [(6.0, 4.0, "2026-12-24")]
    ] + [
        _opening(
            n, 60, depletion_before_mm=5.5, applied_balance_depletion_mm=after, ledger_date=day
        )
        for n, after, day in [(2, 4.5, "2026-12-25"), (3, 4.0, "2026-12-25")]
    ]
    whole, _ = build_automatic_run_evidence(night, signed_openings=3, end_reason="completed")
    assert (whole.depletion_before_mm, whole.depletion_after_mm) == (6.0, pytest.approx(3.0))
    full = [
        _opening(n, 60, depletion_before_mm=5.0, applied_balance_depletion_mm=1.0) for n in (1, 2)
    ]
    whole, _ = build_automatic_run_evidence(full, signed_openings=2, end_reason="completed")
    assert whole.depletion_after_mm == 0, "more water than the soil lacked is not a negative lack"
    done, _ = build_automatic_run_evidence(openings, signed_openings=2, end_reason="completed")
    assert done.reason_codes == ["NO_INDEPENDENT_POST_IRRIGATION_MEASUREMENT"]
    assert done.outcome_evidence_digest != whole.outcome_evidence_digest
    turned, _ = build_automatic_run_evidence(
        openings[::-1], signed_openings=2, end_reason="completed"
    )
    assert turned.source_digests != done.source_digests
    flows = [_obs("flow", minute, 50.0, 40 + minute) for minute in (5, 10, 20, 25)]
    mixed, booking = build_automatic_run_evidence(
        [openings[0], _opening(2, None, flows)], signed_openings=2, end_reason="completed"
    )
    assert mixed.volume_quality == booking["volume_quality"] == "derived_flow_time"
    # One opening without a balance: the run's is unknown, not the one the others give.
    assert mixed.depletion_after_mm is None


@pytest.mark.parametrize(
    "openings,signed",
    [
        ([(1, 90, {}), (1, 60, {})], 4),
        ([(1, 90, {}), (None, 60, {})], 4),
        ([(1, 90, {}), (2, 60, {})], 1),
        ([(1, 90, {})], True),
        ([(1, 90, {}), (2, 60, {"status": "persisted"})], 2),
    ],
    ids=["one-twice", "not-an-opening", "more-than-signed", "not-a-number", "one-not-booked"],
)
def test_a_sealed_run_that_does_not_add_up_is_refused(openings, signed):
    from api.irrigation_closed_loop_learning import build_automatic_run_evidence

    made = [_opening(number or 0, m3, **booking) for number, m3, booking in openings]
    if openings[-1][0] is None:
        from dataclasses import replace

        made[-1] = (replace(made[-1][0], run_opening=None), made[-1][1])
    with pytest.raises(ValueError, match="AUTOMATIC_COMPLETION_EVIDENCE_MISMATCH"):
        build_automatic_run_evidence(made, signed_openings=signed, end_reason="field_rained_since")


def test_a_sealed_run_without_water_says_so():
    from api.irrigation_closed_loop_learning import build_automatic_run_evidence

    dry, _ = build_automatic_run_evidence(
        [_opening(1, 0), _opening(2, 0)], signed_openings=2, end_reason="completed"
    )
    assert dry.actual_depth_mm == 0
    assert "NO_MEASURED_WATER_APPLIED" in dry.reason_codes


_SUBJECT = ["tenant_id", "field_id", "season_id", "decision_id"]


@pytest.mark.parametrize("who", [*_SUBJECT, "execution_plan_id", "authorization_id", "content"])
def test_openings_of_two_subjects_are_not_one_run(who, monkeypatch):
    """Each proved by itself: only the one named thing differs."""
    from dataclasses import replace

    import api.irrigation_closed_loop_learning as learning

    openings = [_opening(1, 90), _opening(2, 60)]
    proofs = {
        p.run_opening: learning.build_automatic_delivery_evidence(plan=p, reconciliation=b)
        for p, b in openings
    }
    monkeypatch.setattr(
        learning,
        "build_automatic_delivery_evidence",
        lambda *, plan, reconciliation: proofs[plan.run_opening],
    )
    learning.build_automatic_run_evidence(openings, signed_openings=2, end_reason="completed")
    if who == "content":  # one decision by its number, another by what it says
        other = proofs[2].source_digests | {"decision_content_digest": "f" * 64}
        proofs[2] = replace(proofs[2], source_digests=other)
    else:
        openings[1] = (replace(openings[1][0], **{who: "another"}), openings[1][1])
    with pytest.raises(ValueError, match="AUTOMATIC_COMPLETION_EVIDENCE_MISMATCH"):
        learning.build_automatic_run_evidence(openings, signed_openings=2, end_reason="completed")


def test_openings_of_two_decision_texts_are_not_one_run():
    """The second opening is proved by itself too, against another text of the same decision."""
    from dataclasses import replace

    from api.irrigation_closed_loop_learning import (
        build_automatic_delivery_evidence,
        build_automatic_run_evidence,
    )

    first, (plan, booking) = _opening(1, 90), _opening(2, 60)
    build_automatic_run_evidence(
        [first, (plan, booking)], signed_openings=2, end_reason="completed"
    )
    another = "0" * 64
    assert plan.decision_content_digest != another
    plan = replace(plan, decision_content_digest=another)
    truth = booking["truth"]
    lineage = truth["source_lineage"] | {"decision_content_digest": another}
    booking = booking | {"truth": truth | {"source_lineage": lineage}}
    build_automatic_delivery_evidence(plan=plan, reconciliation=booking)
    with pytest.raises(ValueError, match="AUTOMATIC_COMPLETION_EVIDENCE_MISMATCH"):
        build_automatic_run_evidence(
            [first, (plan, booking)], signed_openings=2, end_reason="completed"
        )


def test_a_completed_run_holds_every_signed_opening():
    from api.irrigation_closed_loop_learning import build_automatic_run_evidence

    openings = [_opening(1, 90), _opening(2, 60)]
    with pytest.raises(ValueError, match="AUTOMATIC_COMPLETION_EVIDENCE_MISMATCH"):
        build_automatic_run_evidence(openings, signed_openings=3, end_reason="completed")
    stopped, _ = build_automatic_run_evidence(openings, signed_openings=3, end_reason="closed_late")
    assert stopped.applied_volume_m3 == 150, "a stopped run keeps the water it used"


@pytest.mark.parametrize(
    "numbers,signed,end_reason",
    [
        ([1, 3], 2, "completed"),
        ([3], 2, "field_rained_since"),
        ([0], 2, "field_rained_since"),
        ([True], 2, "field_rained_since"),
        (["1", 2], 2, "completed"),
        ([1.0, 2], 2, "completed"),
    ],
)
def test_an_opening_that_was_not_signed_is_not_the_runs(numbers, signed, end_reason, monkeypatch):
    """As many openings as signed is not enough: they must be the signed ones."""
    from dataclasses import replace

    import api.irrigation_closed_loop_learning as learning

    openings = [_opening(n, 90 - n) for n in range(1, len(numbers) + 1)]
    learning.build_automatic_run_evidence(openings, signed_openings=2, end_reason="closed_late")
    proof = learning.build_automatic_delivery_evidence(
        plan=openings[0][0], reconciliation=openings[0][1]
    )
    monkeypatch.setattr(learning, "build_automatic_delivery_evidence", lambda **_: proof)
    openings = [(replace(p, run_opening=n), b) for n, (p, b) in zip(numbers, openings, strict=True)]
    with pytest.raises(ValueError, match="AUTOMATIC_COMPLETION_EVIDENCE_MISMATCH"):
        learning.build_automatic_run_evidence(
            openings, signed_openings=signed, end_reason=end_reason
        )


@pytest.mark.parametrize(
    "numbers,signed,end_reason,held",
    [
        (["1", "2"], 2, "completed", True),
        (["2"], 2, "field_rained_since", True),
        (["1"], 2, None, True),
        (["1", "3"], 2, "completed", False),
        (["3"], 2, "field_rained_since", False),
        (["?"], 2, "field_rained_since", False),
        (["01"], 2, "field_rained_since", False),
        (["1", "1"], 2, "field_rained_since", False),
        (["1"], 2, "completed", False),
        (["1"], True, "field_rained_since", False),
        ([], 2, "field_rained_since", False),
    ],
)
def test_the_openings_of_a_signed_run(numbers, signed, end_reason, held):
    from api.irrigation_closed_loop_learning import holds_signed_openings

    assert holds_signed_openings(numbers, signed=signed, end_reason=end_reason) is held


def test_a_run_without_openings_has_no_evidence():
    from api.irrigation_closed_loop_learning import build_automatic_run_evidence

    with pytest.raises(ValueError, match="AUTOMATIC_COMPLETION_EVIDENCE_MISMATCH"):
        build_automatic_run_evidence([], signed_openings=2, end_reason="completed")


@pytest.mark.parametrize(
    "change",
    [
        {"ledger_booked": False},
        {"status": "persisted"},
        {"volume_quality": "estimated_provisional"},
        {"applied_depth_mm": 5},
        {"applied_volume_m3": float("inf")},
        {"depletion_before_mm": -1},
        {"water_ledger_event_digest": "0" * 64},
        {"authorization_digest": "0" * 64},
        {"observed_at": NOW.isoformat()},
    ],
)
def test_automatic_delivery_refuses_unbooked_or_mismatched_evidence(change):
    from api.irrigation_closed_loop_learning import build_automatic_delivery_evidence

    plan, booking = _delivery()
    with pytest.raises(ValueError, match="AUTOMATIC_COMPLETION"):
        build_automatic_delivery_evidence(plan=plan, reconciliation=booking | change)


def test_no_duration_is_made_up_for_a_run_stored_without_its_end():
    """An older row has a start and no end; ``reconcile_irrigation_run`` stops at ``blocked``."""
    from api.irrigation_closed_loop_runtime import _plan_from_row

    row = {"id": "run-1", "planned_start_at": T0, "planned_end_at": None}
    assert _plan_from_row(row) == {"blocked": "AUTHORIZED_PLAN_TIME_WINDOW_REQUIRED"}
