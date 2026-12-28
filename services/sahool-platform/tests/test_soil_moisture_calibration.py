"""Calibrated soil moisture reaches the water balance (SM-01..SM-09), and only when approved."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from api.irrigation_closed_loop_runtime import plan_verified_chain_recompute
from api.water_ledger_auto import (
    AUTO_CREATED_BY,
    compute_daily_ledger_entry,
    ledger_chain_applied_water_status,
)
from api.water_ledger_inputs import (
    PRODUCT_TYPE,
    MeasuredStart,
    RainInput,
    Withdrawal,
    _calibration_gone,
    anchor_not_before,
    apply_calibration,
    balance_disagreement,
    calibrated_prior_depletion,
    calibration_problem,
    depletion_from_vwc,
    irrigation_response,
    measured_start,
    rain_reconcile_start,
    rebuild_ledger_row,
    rebuild_rain_chain,
    select_calibration,
)

pytestmark = pytest.mark.unit

READING = {
    "observation_id": "obs-1",
    "source_id": "probe-7",
    "value": 25.0,
    "depth_from_cm": 10,
    "depth_to_cm": 30,
    "observed_at": "2026-12-20T06:00:00+03:00",
}
# Loam-like root zone: FC 0.30, WP 0.15, TAW 90 mm (0.15 x 600 mm).
ZONE = {
    "field_capacity": 0.30,
    "wilting_point": 0.15,
    "taw_mm": 90.0,
    "raw_mm": 45.0,
    "root_depth_m": 0.6,
}


def _cal(slope=0.9, intercept=-2.0, **over):
    payload = {
        "slope": slope,
        "intercept": intercept,
        "unit": "vwc_pct",
        "rmse_vwc_pct": 1.7,
        "sample_count": 6,
        "reference_method": "gravimetric_105C",
        "source_ids": ["probe-7"],
        "depth_from_cm": 10,
        "depth_to_cm": 30,
        "valid_from": "2026-12-01T00:00:00+03:00",
        "valid_until": "2027-03-01T00:00:00+03:00",
        "approved_by": "agronomist-1",
    }
    payload.update(over.pop("payload", {}))
    return {
        "calibration_id": over.pop("calibration_id", "cal-1"),
        "product_type": PRODUCT_TYPE,
        "status": over.pop("status", "approved"),
        "payload": payload,
        **over,
    }


def test_the_raw_reading_is_kept_beside_the_corrected_one():
    out = apply_calibration(25.0, _cal())
    assert out["raw_vwc_pct"] == 25.0 and out["corrected_vwc_pct"] == 20.5
    assert out["uncertainty_vwc_pct"] == 1.7 and out["calibration_id"] == "cal-1"


def test_depletion_from_the_corrected_reading_with_its_uncertainty():
    out = depletion_from_vwc(
        20.5, field_capacity=0.30, wilting_point=0.15, taw_mm=90.0, rmse_vwc_pct=1.7
    )
    # 90 * (0.30 - 0.205) / 0.15 = 57.0 mm; sigma 90 * 0.017 / 0.15 = 10.2 mm
    assert (out["depletion_mm"], out["uncertainty_mm"]) == (57.0, 10.2)
    assert "sensor_point_taken_as_root_zone_mean" in out["notes"]


@pytest.mark.parametrize(
    ("theta", "rmse", "taw", "why"),
    [
        (-1.0, 1.0, 90.0, "calibrated_reading_invalid"),
        (101.0, 1.0, 90.0, "calibrated_reading_invalid"),
        (20.5, -1.0, 90.0, "calibrated_reading_invalid"),
        (20.5, 1.7e308, 90.0, "calibrated_depletion_nonfinite"),
        (0.0, 1.7, 1.7e308, "calibrated_depletion_nonfinite"),
    ],
)
def test_an_impossible_reading_or_an_endless_uncertainty_gives_no_depletion(theta, rmse, taw, why):
    assert depletion_from_vwc(
        theta, field_capacity=0.30, wilting_point=0.15, taw_mm=taw, rmse_vwc_pct=rmse
    ) == {"available": False, "reason": why}


@pytest.mark.parametrize(("rmse", "used"), [(100.0, True), (100.1, False), (1.7e308, False)])
def test_a_calibration_error_above_the_whole_range_anchors_no_balance(rmse, used):
    prior, trace = calibrated_prior_depletion(READING, [_cal(payload={"rmse_vwc_pct": rmse})], ZONE)
    assert (prior is not None) is used
    assert trace["used"] is used
    if not used:
        assert trace["reason"] == "calibration_rmse_out_of_range"


@pytest.mark.parametrize(
    ("chain", "sensor", "sigma"),
    [(-1.0, 12.0, 1.0), (20.0, -1.0, 1.0), (20.0, 10.0, -1.0), (20.0, 10.0, 1.7e308)],
)
def test_impossible_values_are_not_reported_as_agreeing(chain, sensor, sigma):
    assert balance_disagreement(chain, sensor, sigma, taw_mm=90.0) == {"compared": False}


@pytest.mark.parametrize(("sigma", "compared"), [(44.9, True), (45.0, False), (600.0, False)])
def test_a_probe_too_coarse_for_the_root_zone_neither_agrees_nor_disagrees(sigma, compared):
    """Two depletions are never further apart than the zone holds: 90 mm here."""
    out = balance_disagreement(90.0, 0.0, sigma, taw_mm=90.0)
    assert out["compared"] is compared
    assert irrigation_response(30.0, out)["checked"] is compared


def test_a_measured_start_without_error_is_a_start():
    start = replace(START, uncertainty_mm=0.0)
    row = {"decision": "auto:prior_depletion_from_calibrated_sensor;" + start.note()}
    assert measured_start(row) == start


def test_readings_beyond_the_hydraulic_limits_are_clipped_and_said():
    wet = depletion_from_vwc(
        35.0, field_capacity=0.30, wilting_point=0.15, taw_mm=90.0, rmse_vwc_pct=1
    )
    dry = depletion_from_vwc(
        10.0, field_capacity=0.30, wilting_point=0.15, taw_mm=90.0, rmse_vwc_pct=1
    )
    assert wet["depletion_mm"] == 0.0 and "reading_above_field_capacity" in wet["notes"]
    assert dry["depletion_mm"] == 90.0 and "reading_below_wilting_point" in dry["notes"]


@pytest.mark.parametrize(
    "record,reason",
    [
        (_cal(status="draft"), "calibration_not_approved"),
        (_cal(payload={"unit": "gwc_pct"}), "calibration_unit_not_volumetric"),
        (_cal(payload={"sample_count": 2}), "calibration_reference_samples_insufficient"),
        (_cal(payload={"approved_by": ""}), "calibration_approver_missing"),
        (_cal(payload={"slope": 3.0}), "calibration_slope_out_of_range"),
        (_cal(payload={"slope": 0.05}), "calibration_slope_out_of_range"),
        (
            _cal(payload={"valid_until": "2026-12-10T00:00:00+03:00"}),
            "calibration_expired_or_not_yet_valid",
        ),
        (_cal(payload={"source_ids": ["probe-9"]}), "calibration_other_sensor"),
        (_cal(payload={"depth_to_cm": 60}), "calibration_other_depth"),
    ],
)
def test_no_unapproved_expired_or_out_of_scope_calibration_is_applied(record, reason):
    assert select_calibration(READING, [record]) == (None, reason)
    dr, why = calibrated_prior_depletion(READING, [record], ZONE)
    assert dr is None and why == {"used": False, "reason": reason}


@pytest.mark.parametrize(
    "reading_over,payload_over,reason",
    [
        ({}, {"source_ids": "other-probe-7"}, "calibration_source_ids_invalid"),
        (
            {"depth_from_cm": None, "depth_to_cm": None},
            {"depth_from_cm": None, "depth_to_cm": None},
            "reading_depth_invalid",
        ),
        (
            {"depth_from_cm": 30, "depth_to_cm": 10},
            {"depth_from_cm": 30, "depth_to_cm": 10},
            "reading_depth_invalid",
        ),
        ({}, {"reference_method": "unverified"}, "calibration_reference_method_invalid"),
        ({}, {"depth_from_cm": True}, "calibration_depth_invalid"),
        ({}, {"source_ids": ["probe-7", ""]}, "calibration_source_ids_invalid"),
        ({}, {"approved_by": " "}, "calibration_approver_missing"),
        (
            {"observed_at": "2026-12-20T06:00:00"},
            {},
            "reading_time_unknown",
        ),
        # The payload names no probe either: blank must not match blank.
        ({"source_id": " "}, {"source_ids": ["probe-7", " "]}, "reading_source_unknown"),
        ({"source_id": None}, {}, "reading_source_unknown"),
        ({"source_id": 7}, {}, "reading_source_unknown"),
    ],
)
def test_malformed_owner_calibration_cannot_anchor(reading_over, payload_over, reason):
    reading = {**READING, **reading_over}
    prior, trace = calibrated_prior_depletion(reading, [_cal(payload=payload_over)], ZONE)
    assert prior is None
    assert trace == {"used": False, "reason": reason}


@pytest.mark.parametrize("depth_from,depth_to", [(50, 70), (60, 80), (100, 120)])
def test_calibrated_probe_outside_the_root_zone_is_not_a_root_zone_start(depth_from, depth_to):
    depth = {"depth_from_cm": depth_from, "depth_to_cm": depth_to}
    prior, trace = calibrated_prior_depletion({**READING, **depth}, [_cal(payload=depth)], ZONE)
    assert prior is None
    assert trace == {"used": False, "reason": "reading_outside_root_zone"}


def test_a_calibrated_probe_ending_at_the_root_boundary_is_only_a_point_diagnostic():
    depth = {"depth_from_cm": 40, "depth_to_cm": 60}
    prior, trace = calibrated_prior_depletion({**READING, **depth}, [_cal(payload=depth)], ZONE)
    assert prior == 57.0
    assert trace["uncertainty_mm"] == 10.2
    assert "sensor_point_taken_as_root_zone_mean" in trace["notes"]


def test_a_probe_without_owner_root_depth_is_not_anchored():
    zone = {k: v for k, v in ZONE.items() if k != "root_depth_m"}
    prior, trace = calibrated_prior_depletion(READING, [_cal()], zone)
    assert prior is None
    assert trace == {"used": False, "reason": "root_zone_depth_unknown"}


def test_no_calibration_no_value_and_no_invented_coefficients():
    assert calibrated_prior_depletion(READING, [], ZONE) == (
        None,
        {"used": False, "reason": "no_calibration"},
    )
    assert calibrated_prior_depletion(None, [_cal()], ZONE)[1]["reason"] == "no_sensor_reading"


def test_an_out_of_range_reading_is_refused_not_clamped():
    bad = {**READING, "value": 140.0}
    assert calibrated_prior_depletion(bad, [_cal()], ZONE)[1]["reason"] == "raw_reading_invalid"


def test_a_texture_fallback_zone_without_measured_hydraulics_is_not_anchored():
    zone = {"taw_mm": 90.0, "raw_mm": 45.0}  # no field capacity / wilting point
    assert (
        calibrated_prior_depletion(READING, [_cal()], zone)[1]["reason"]
        == "root_zone_hydraulics_unknown"
    )


def test_the_version_valid_at_the_readings_time_applies():
    old = _cal(calibration_id="cal-old", slope=1.0, intercept=0.0)
    new = _cal(calibration_id="cal-new", payload={"valid_from": "2026-12-15T00:00:00+03:00"})
    before = {**READING, "observed_at": "2026-12-10T06:00:00+03:00"}
    assert select_calibration(before, [old, new])[0]["calibration_id"] == "cal-old"
    assert select_calibration(READING, [old, new])[0]["calibration_id"] == "cal-new"


def _ledger(prior):
    return compute_daily_ledger_entry(
        prev_depletion_mm=prior,
        taw_mm=ZONE["taw_mm"],
        raw_mm=ZONE["raw_mm"],
        et0_mm=6.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
    )


def test_changing_the_approved_coefficients_changes_the_balance_and_the_decision():
    """SM-06: the decisive behavioural check, through the real daily ledger function."""
    dry, _ = calibrated_prior_depletion(READING, [_cal(slope=0.9, intercept=-2.0)], ZONE)
    wet, _ = calibrated_prior_depletion(READING, [_cal(slope=1.0, intercept=0.0)], ZONE)
    assert (dry, wet) == (57.0, 30.0)  # theta 20.5 % vs 25.0 %
    dry_day, wet_day = _ledger(dry), _ledger(wet)
    assert dry_day["depletion_mm"] == 63.0 and wet_day["depletion_mm"] == 36.0
    # RAW is 45 mm: the drier calibration crosses the irrigation threshold, the wetter does not.
    assert dry_day["depletion_mm"] > ZONE["raw_mm"] > wet_day["depletion_mm"]
    assert dry_day["deficit_mm"] != wet_day["deficit_mm"]


def test_a_device_index_maps_to_volumetric_content_through_its_field_calibration():
    """The gateway sends a dry/wet index (0-100), not theta: index 60 -> theta 26 %."""
    out = apply_calibration(60.0, _cal(slope=0.35, intercept=5.0))
    assert out["corrected_vwc_pct"] == 26.0


def test_a_balance_far_from_the_calibrated_probe_is_flagged_not_recalibrated():
    near = balance_disagreement(60.0, 57.0, 10.2, taw_mm=90.0)
    far = balance_disagreement(85.0, 57.0, 10.2, taw_mm=90.0)
    assert near["disagrees"] is False and far["disagrees"] is True and far["limit_mm"] == 20.4
    assert balance_disagreement(None, 57.0, 10.2, taw_mm=90.0) == {"compared": False}
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=57.0,
        taw_mm=90.0,
        raw_mm=45.0,
        et0_mm=6.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        prior_from_calibrated_sensor=True,
        calibrated_sensor_disagrees=True,
    )
    assert "calibrated_sensor_disagrees_with_balance" in entry["notes"]
    assert entry["decision"].startswith("auto:prior_depletion_from_calibrated_sensor;")


@pytest.mark.parametrize(
    "balance_mm,probe_mm,verdict",
    [
        # The balance booked 30 mm yesterday and ended at 20 mm depletion.
        (20.0, 24.0, "irrigation_response_as_expected"),
        (20.0, 50.0, "irrigation_response_less_than_booked"),  # probe still dry: water lost
        (20.0, 0.0, "irrigation_response_more_than_booked"),  # wetter than booked
    ],
)
def test_the_soil_response_to_yesterdays_irrigation_is_named(balance_mm, probe_mm, verdict):
    """SM-07: the calibrated probe's next-morning reading against the balance after watering."""
    out = irrigation_response(30.0, balance_disagreement(balance_mm, probe_mm, 5.0, taw_mm=90.0))
    assert out["checked"] and out["verdict"] == verdict
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=probe_mm,
        taw_mm=90.0,
        raw_mm=45.0,
        et0_mm=6.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        prior_from_calibrated_sensor=True,
        irrigation_response=out["verdict"],
    )
    assert verdict in entry["notes"]


def test_no_response_check_without_irrigation_or_without_a_comparison():
    compared = balance_disagreement(20.0, 50.0, 5.0, taw_mm=90.0)
    assert irrigation_response(0.0, compared) == {"checked": False}
    assert irrigation_response(None, compared) == {"checked": False}
    assert irrigation_response(30.0, {"compared": False}) == {"checked": False}


def test_an_unknown_verdict_is_not_written_into_the_ledger():
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=20.0,
        taw_mm=90.0,
        raw_mm=45.0,
        et0_mm=6.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        irrigation_response="anything_else",
    )
    assert not [n for n in entry["notes"] if n.startswith("irrigation_response")]


def test_the_disagreement_flag_names_the_gap_and_does_not_move_the_balance():
    """The flag is a note: the day starts from the probe whether or not it disagrees."""
    args = {
        "prev_depletion_mm": 57.0,
        "taw_mm": 90.0,
        "raw_mm": 45.0,
        "et0_mm": 6.0,
        "kc": 1.0,
        "rain_mm": 0.0,
        "irrigation_mm": 0.0,
        "prior_from_calibrated_sensor": True,
    }
    flagged = compute_daily_ledger_entry(calibrated_sensor_disagrees=True, **args)
    plain = compute_daily_ledger_entry(calibrated_sensor_disagrees=False, **args)
    for key in ("depletion_mm", "deficit_mm", "confidence"):
        assert flagged[key] == plain[key], key


@pytest.mark.parametrize("rmse", [None, -0.01, -1.7])
def test_an_error_that_is_no_error_is_refused_by_name(rmse):
    """A negative error would read as a calibration better than a perfect one."""
    wrong = _cal(payload={"rmse_vwc_pct": rmse})
    assert calibration_problem(wrong) == "calibration_rmse_missing"
    record, why = select_calibration(READING, [wrong])
    assert record is None and why == "calibration_rmse_missing"
    assert calibration_problem(_cal(payload={"rmse_vwc_pct": 0.0})) is None


def test_a_naive_validity_is_a_named_refusal_not_a_crash():
    """F5: a naive valid_from made the comparison with the reading raise every day."""
    naive = _cal(payload={"valid_from": "2026-12-01T00:00:00"})
    assert calibration_problem(naive) == "calibration_validity_needs_timezone"
    record, why = select_calibration(READING, [naive])
    assert record is None and why == "calibration_validity_needs_timezone"
    # A good version beside it still applies.
    record, why = select_calibration(READING, [naive, _cal(calibration_id="cal-2")])
    assert record["calibration_id"] == "cal-2"


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_a_tie_on_valid_from_goes_to_the_latest_approval_then_to_the_id(order):
    early = _cal(calibration_id="cal-b", payload={"approved_at": "2026-12-02T08:00:00+00:00"})
    late = _cal(calibration_id="cal-a", payload={"approved_at": "2026-12-03T08:00:00+00:00"})
    pair = [early, late]
    record, _ = select_calibration(READING, [pair[i] for i in order])
    assert record["calibration_id"] == "cal-a"
    same_a = _cal(calibration_id="cal-a")
    same_b = _cal(calibration_id="cal-b")
    pair = [same_a, same_b]
    record, _ = select_calibration(READING, [pair[i] for i in order])
    assert record["calibration_id"] == "cal-b"


def _water(mm, reported_by=None, created_by="water-balance-auto", rain_mm=0.0):
    return {
        "irrigation_mm": mm,
        "irrigation_reported_by": reported_by,
        "irrigation_source": None,
        "created_by": created_by,
        "rain_mm": rain_mm,
        "decision": "auto:daily_balance",
    }


def _valves(open_runs=0, runs_mm=0.0, last_stop=None):
    return {
        "open_runs": open_runs,
        "runs_mm": runs_mm,
        "last_stop": last_stop,
        "open_run": "valve_run:open" if open_runs else None,
        "last_run": "valve_run:last" if last_stop is not None else None,
        "no_volume_runs": 0,
        "unbooked_earlier_runs": 0,
    }


_LOST = {**_valves(last_stop=9), "unbooked_earlier_runs": 1}


def _measured(name="a", mm=10.0, stopped_at=8, booked=True, corrected=False):
    return {
        "run": f"as_applied_run:{name}",
        "reporter": f"as_applied:{name}",
        "booked_mm": mm,
        "stopped_at": stopped_at,
        "booked": booked,
        "corrected": corrected,
    }


END, TIME = (None, "irrigation_end_unknown"), (None, "irrigation_time_unknown")
A, B = _measured("a"), _measured("b", mm=5.0, stopped_at=12)


@pytest.mark.parametrize(
    "water,valves,measured,expected",
    [
        # No irrigation yesterday: any reading of the day.
        (_water(0.0), _valves(), [], (None, None)),
        (_water(None), _valves(), [], (None, None)),
        (None, _valves(), [], (None, None)),
        (_water(0.0, "farmer-1"), _valves(), [], (None, None)),
        # The worker's own figure, all of it from valve runs with known stops.
        (_water(30.0), _valves(runs_mm=30.0, last_stop=9), [], (9, None)),
        # A valve run of unknown volume: nothing was booked for it, its stop still counts.
        (_water(0.0), _valves(last_stop=9), [], (9, None)),
        # One measured run; two, whichever of them the reporter names.
        (_water(10.0, "as_applied:a"), _valves(), [A], (8, None)),
        (_water(15.0, "as_applied:b"), _valves(), [A, B], (12, None)),
        (_water(15.0, "as_applied:a"), _valves(), [B, A], (12, None)),
        # The last stop of either record.
        (_water(10.0, "as_applied:a"), _valves(last_stop=14), [A], (14, None)),
        (_water(10.0, "as_applied:a"), _valves(last_stop=7), [A], (8, None)),
        # A run without a stop time: the end of the water is unknown.
        (_water(30.0), _valves(open_runs=1, runs_mm=30.0, last_stop=9), [], END),
        (
            _water(10.0, "as_applied:a"),
            _valves(),
            [A, _measured("b", mm=0, stopped_at=None, booked=False)],
            END,
        ),
        # A run whose water did not enter the ledger, or was disputed after it did.
        (
            _water(10.0, "as_applied:a"),
            _valves(),
            [A, _measured("b", mm=0, booked=False)],
            (None, "irrigation_not_booked"),
        ),
        (
            _water(10.0, "as_applied:a"),
            _valves(),
            [_measured("a", corrected=True)],
            (None, "irrigation_corrected_after_booking"),
        ),
        # A person's report, alone or over runs that would explain the amount.
        (_water(30.0, "farmer-1"), _valves(), [], TIME),
        (_water(30.0, "farmer-1"), _valves(runs_mm=30.0, last_stop=9), [], TIME),
        (_water(10.0, "farmer-1"), _valves(), [A], TIME),
        (_water(15.0, "farmer-1"), _valves(), [A], TIME),
        # A person's own entry for the day.
        (_water(30.0, None, "farmer-1"), _valves(runs_mm=30.0, last_stop=9), [], TIME),
        # The prefix alone is not a link to a booking.
        (_water(10.0, "as_applied:z"), _valves(), [A], TIME),
        # Water with no run, more than the runs booked, less, or counted in both records.
        (_water(30.0), _valves(), [], TIME),
        (_water(35.0), _valves(runs_mm=30.0, last_stop=9), [], TIME),
        (_water(15.0, "as_applied:a"), _valves(), [A], TIME),
        (_water(5.0, "as_applied:a"), _valves(), [A], TIME),
        (_water(10.01, "as_applied:a"), _valves(), [A], TIME),  # the figures are to 0.01 mm
        (None, _valves(), [A], TIME),
        (_water(float("nan")), _valves(), [], TIME),
        (_water(10.0, "as_applied:a"), _valves(runs_mm=10.0, last_stop=7), [A], TIME),
        # A booking that does not say what it added.
        (_water(10.0, "as_applied:a"), _valves(), [A, _measured("b", mm=None)], TIME),
    ],
)
def test_the_anchor_must_follow_the_last_run_that_accounts_for_the_booked_water(
    water, valves, measured, expected
):
    window = anchor_not_before(water=water, valve_runs=valves, measured_runs=measured)
    assert (window.not_before, window.why_not) == expected


@pytest.mark.parametrize(
    "case,refusal",
    [
        ({"valve_runs": _valves(open_runs=1)}, "irrigation_end_unknown:valve_run:open"),
        (
            {"measured_runs": [A, _measured("b", stopped_at=None)]},
            "irrigation_end_unknown:as_applied_run:b",
        ),
        (
            {"measured_runs": [A, _measured("b", booked=False)]},
            "irrigation_not_booked:as_applied_run:b",
        ),
        (
            {"measured_runs": [A, _measured("b", corrected=True)]},
            "irrigation_corrected_after_booking:as_applied_run:b",
        ),
        (
            {"measured_runs": [A, _measured("b", mm=None)]},
            "irrigation_time_unknown:as_applied_run:b",
        ),
        (
            {"farm_irrigation": "farm_operation:op 1;x"},  # ``;`` separates notes
            "irrigation_time_unknown:farm_operation:op_1_x",
        ),
        ({"water": _water(5.0)}, "irrigation_time_unknown"),
        ({"water": _water(0.0, rain_mm=0.2)}, "rain_time_unknown"),
        ({"water": _water(0.0, rain_mm=0.0)}, ""),
        ({"water": _water(0.0, rain_mm=None)}, ""),
    ],
)
def test_a_refusal_names_the_run_behind_it(case, refusal):
    args = {"water": _water(0.0), "valve_runs": _valves(), "measured_runs": [], **case}
    window = anchor_not_before(**args)
    assert window.refusal == refusal and bool(window.why_not) == bool(refusal)


@pytest.mark.parametrize(
    "case,unbooked",
    [
        ({"valve_runs": _valves(open_runs=1)}, True),
        ({"measured_runs": [_measured("b", booked=False)]}, True),
        ({"measured_runs": [_measured("b", stopped_at=None)]}, True),
        ({"measured_runs": [_measured("b", corrected=True)]}, True),
        ({"measured_runs": [_measured("b", mm=None)]}, True),
        ({"valve_runs": _valves(runs_mm=12.0)}, True),  # a run the row does not have
        ({"water": _water(12.0)}, False),  # a figure the runs do not explain: the row has it
        ({"valve_runs": {**_valves(last_stop=9), "no_volume_runs": 1}}, True),
        ({"valve_runs": _valves(last_stop=9)}, False),
        ({"farm_irrigation": "farm_operation:x"}, True),
        (
            {
                "farm_irrigation": "farm_operation:x",
                "water": {**_water(12.0, "farmer-1"), "irrigation_source": "farm_ledger"},
            },
            False,
        ),
        ({"water": _water(0.0, rain_mm=20.0)}, False),
        # Another day's run that no figure holds, or one without a volume: lacking whatever the
        # reason that comes first.
        ({"valve_runs": _LOST}, True),
        ({"valve_runs": _LOST, "water": _water(0.0, rain_mm=20.0)}, True),
        ({"valve_runs": _LOST, "water": _water(12.0)}, True),
        ({"valve_runs": {**_LOST, "runs_mm": 12.0}, "water": _water(12.0, "farmer-1")}, True),
        (
            {
                "valve_runs": _LOST,
                "farm_irrigation": "farm_operation:x",
                "water": {**_water(12.0, "farmer-1"), "irrigation_source": "farm_ledger"},
            },
            True,
        ),
    ],
)
def test_the_window_says_whether_the_days_row_lacks_the_water(case, unbooked):
    args = {"water": _water(0.0), "valve_runs": _valves(), "measured_runs": [], **case}
    assert anchor_not_before(**args).unbooked is unbooked


@pytest.mark.parametrize(
    "case,expected",
    [
        # Booked water that a run of the lost table may explain refuses nothing ...
        ({"water": _water(10.0, "as_applied:a"), "measured_runs": None}, (None, None)),
        ({"water": _water(30.0), "valve_runs": None}, (None, None)),
        (
            {"water": _water(15.0, "as_applied:a"), "valve_runs": None, "measured_runs": [A]},
            (8, None),
        ),
        # ... and what no further run could change still refuses.
        ({"water": _water(5.0, "as_applied:a"), "valve_runs": None, "measured_runs": [A]}, TIME),
        ({"valve_runs": _valves(runs_mm=5.0), "measured_runs": None}, TIME),
        ({"valve_runs": _valves(open_runs=1), "measured_runs": None}, END),
        ({"water": _water(9.0, "farmer-1"), "valve_runs": None}, TIME),
        ({"water": _water(9.0, None, "farmer-1"), "measured_runs": None}, TIME),
        ({"water": _water(float("nan")), "measured_runs": None}, TIME),
        ({"water": _water(9.0, rain_mm=20.0), "valve_runs": None}, (None, "rain_time_unknown")),
        ({"measured_runs": None, "farm_irrigation": "farm_operation:x"}, TIME),
    ],
)
def test_runs_that_could_not_be_read_are_unknown_not_absent(case, expected):
    args = {"water": _water(0.0), "valve_runs": _valves(), "measured_runs": [], **case}
    window = anchor_not_before(**args)
    assert (window.not_before, window.why_not) == expected


def test_the_run_that_stopped_last_is_named_with_its_stop():
    window = anchor_not_before(
        water=_water(15.0, "as_applied:a"), valve_runs=_valves(last_stop=9), measured_runs=[B, A]
    )
    assert (window.not_before, window.run) == (12, "as_applied_run:b")
    assert window.refusal == ""


def test_two_sums_in_another_order_are_the_same_water():
    """0.1 + 0.2 is not 0.3 in floating point: rounding alone must not refuse the anchor."""
    window = anchor_not_before(
        water=_water(0.1 + 0.2), valve_runs=_valves(runs_mm=0.3, last_stop=9), measured_runs=[]
    )
    assert (window.not_before, window.why_not) == (9, None)


# ── a stored day that starts from a measurement keeps it when it is rebuilt ──
DAY = date(2026, 12, 20)
READ_AT = datetime(2026, 12, 19, 17, 0, tzinfo=UTC)  # 20:00 in Aden, the day before
START = MeasuredStart(57.0, 10.2, READ_AT, "obs-1")


def _entry(k, *, start, etc=5.0, rain=0.0, irrigation=0.0, anchored=False, taw=90.0, **row):
    """Day ``k`` as the worker stores it: its own entry function, then the row's columns."""
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=start,
        taw_mm=taw,
        raw_mm=45.0,
        et0_mm=etc,
        kc=1.0,
        rain_mm=rain,
        irrigation_mm=irrigation,
        prior_from_calibrated_sensor=anchored,
        calibrated_sensor_notes=[replace(START, depletion_mm=start).note()] if anchored else [],
    )
    return {
        "ledger_date": DAY + timedelta(days=k),
        "depletion_mm": entry["depletion_mm"],
        "decision": entry["decision"],
        "created_by": AUTO_CREATED_BY,
        "rain_source": "forecast",
        "rain_mm": rain,
        "rain_provenance": None,
        "etc_mm": etc,
        "irrigation_mm": irrigation,
        "taw_mm": taw,
        "raw_mm": 45.0,
        **row,
    }


def _archive(**days):
    return {
        DAY + timedelta(days=int(k[1:].replace("m", "-"))): RainInput(mm, "reanalysis", {"v": 1})
        for k, mm in days.items()
    }


def _rebuild(rows, observed, **kw):
    updates, carry = rebuild_rain_chain(
        rows, observed, DAY + timedelta(days=3), AUTO_CREATED_BY, **kw
    )
    return {u["ledger_date"]: u for u in updates}, carry


def test_the_archives_rain_is_applied_to_the_measured_start():
    rows = [_entry(-1, start=5.0), _entry(0, start=57.0, anchored=True), _entry(1, start=62.0)]
    updates, carry = _rebuild(rows, _archive(d0=10.0))
    row = updates[DAY]
    assert row["depletion_mm"] == pytest.approx(57.0 + 5.0 - 9.84, abs=0.01)
    assert measured_start({"decision": row["decision"]}).depletion_mm == 57.0
    assert carry == pytest.approx(row["depletion_mm"] + 5.0)  # and carried forward from there


@pytest.mark.parametrize("start,irrigation,stored", [(20.0, 60.0, 0.0), (88.0, 0.0, 90.0)])
def test_a_clamped_row_is_rebuilt_from_the_stored_start_not_from_its_balance(
    start, irrigation, stored
):
    """At 0 or at TAW the balance no longer says where the day began; the note does."""
    row = _entry(0, start=start, irrigation=irrigation, anchored=True)
    assert row["depletion_mm"] == stored
    row["irrigation_mm"] = 10.0  # the booking changed before the rebuild
    fixed = rebuild_ledger_row(
        row,
        start_depletion_mm=3.0,
        rain_mm=0.0,
        rain_source="reanalysis",
        taw_mm=90.0,
        raw_mm=45.0,
    )
    assert fixed["depletion_mm"] == start + 5.0 - 10.0


@pytest.mark.parametrize(
    "note",
    [
        "",
        ";calibrated_start",
        ";calibrated_start:a measured start",
        ";calibrated_start:x:1.0:obs-1:2026-12-19T17:00:00+00:00",
        ";calibrated_start:nan:1.0:obs-1:2026-12-19T17:00:00+00:00",
        ";calibrated_start:inf:1.0:obs-1:2026-12-19T17:00:00+00:00",
        ";calibrated_start:57.0:nan:obs-1:2026-12-19T17:00:00+00:00",
        ";calibrated_start:57.0:inf:obs-1:2026-12-19T17:00:00+00:00",
        ";calibrated_start:-1.0:1.0:obs-1:2026-12-19T17:00:00+00:00",
        ";calibrated_start:57.0:-1.0:obs-1:2026-12-19T17:00:00+00:00",
        ";calibrated_start:57.0:1.0:obs-1:2026-12-19T17:00:00",  # no time zone
        ";calibrated_start:57.0:1.0:obs-1:2026-12-19T17:00:00+00",  # cut short
        ";calibrated_start:57.0:1.0:obs-1",
        ";calibrated_start:57.0:1.0::2026-12-19T17:00:00+00:00",  # which reading?
        ";calibrated_start:57.0:1.0:obs%:2026-12-19T17:00:00+00:00",  # not an encoded id
        # the format before the observation was stored
        ";calibrated_start:57.0:1.0:2026-12-19T17:00:00+00:00",
    ],
)
def test_an_anchored_row_without_a_readable_start_is_not_rebuilt(note):
    decision = "auto:prior_depletion_from_calibrated_sensor" + note
    rows = [_entry(-2, start=5.0), _entry(-1, start=5.0), _entry(0, start=57.0, decision=decision)]
    assert measured_start(rows[2]) is None
    updates, _ = _rebuild(rows, _archive(d0=10.0, dm1=0.0))
    assert set(updates) == {DAY - timedelta(days=1)}


@pytest.mark.parametrize(
    "observation_id", ["sob_0f", "lab:7;calibrated_start:1", "100%", "a b/é:حقل", "%3A", "a@b@"]
)
def test_the_observation_behind_the_start_is_read_back_whatever_its_id(observation_id):
    """``observation_id`` is free text (v155); ``:`` and ``;`` are the notes' own separators."""
    start = replace(START, observation_id=observation_id)
    row = _entry(0, start=57.0, decision="auto:prior_depletion_from_calibrated_sensor;")
    row["decision"] += start.note()
    assert measured_start(row) == start
    assert ";" not in start.note() and start.note().count(":") == START.note().count(":")
    # The calibration's id is as free, and a note from before it was stored still reads.
    named = replace(start, calibration_id=f"smc@{observation_id}")
    row["decision"] = "auto:prior_depletion_from_calibrated_sensor;" + named.note()
    assert measured_start(row) == named and named.note().count(":") == START.note().count(":")
    assert start.calibration_id == ""


@pytest.mark.parametrize(
    "named,reading,records,why",
    [
        ("cal-1", READING, [_cal()], None),
        # The reading is gone: the calibration answers for itself, and a deleted one cannot.
        ("cal-1", None, [_cal()], None),
        ("cal-1", None, [_cal(calibration_id="cal-2")], "no_calibration"),
        (
            "cal-1",
            None,
            [_cal(status="rejected"), _cal(calibration_id="cal-2")],
            "calibration_not_approved",
        ),
        # A named calibration must still cover the reading, not only be approved.
        ("cal-1", READING, [_cal(payload={"source_ids": ["probe-8"]})], "calibration_other_sensor"),
        ("cal-1", READING, [_cal(payload={"depth_to_cm": 20})], "calibration_other_depth"),
        (
            "cal-1",
            READING,
            [_cal(payload={"valid_until": "2026-12-19T00:00:00+03:00"})],
            "calibration_expired_or_not_yet_valid",
        ),
        # A note from before the id was stored: any that covers the reading; without it, unasked.
        ("", READING, [_cal(calibration_id="cal-2")], None),
        ("", READING, [_cal(status="rejected")], "calibration_not_approved"),
        ("", None, [_cal(status="rejected")], None),
        ("", None, [], None),
    ],
)
def test_which_calibration_answers_for_a_stored_start(named, reading, records, why):
    found = _calibration_gone(replace(START, calibration_id=named), reading, records)
    assert found == why


def test_the_archives_rain_for_the_day_keeps_what_the_probe_said_about_the_day_before():
    """N-1 was watered and is not touched: the comparison with it stands, and its rain is known."""
    rows = [
        _entry(-1, start=13.0, irrigation=8.0, rain_source="reanalysis"),
        _entry(0, start=57.0, anchored=True),
    ]
    updates, _ = _rebuild(rows, _archive(d0=10.0))
    assert updates[DAY]["decision"].removeprefix("auto:").split(";") == [
        "prior_depletion_from_calibrated_sensor",
        START.note(),
        "calibrated_sensor_disagrees_with_balance",
        "irrigation_response_less_than_booked",
    ]


@pytest.mark.parametrize("uncertainty_mm,compared", [(25.0, True), (45.0, False)])
def test_a_rebuilt_day_compares_against_the_root_zones_whole_water(uncertainty_mm, compared):
    """TAW is 90 mm and RAW 45: a limit of 50 mm still compares, one of 90 mm says nothing."""
    decision = "auto:prior_depletion_from_calibrated_sensor;"
    decision += replace(START, uncertainty_mm=uncertainty_mm).note()
    rows = [
        _entry(-1, start=3.0, irrigation=8.0, rain_source="reanalysis"),
        _entry(0, start=57.0, decision=decision),
    ]
    assert START.depletion_mm - rows[0]["depletion_mm"] > 50.0
    updates, _ = _rebuild(rows, _archive(d0=10.0))
    assert ("calibrated_sensor_disagrees_with_balance" in updates[DAY]["decision"]) is compared
    assert ("irrigation_response_" in updates[DAY]["decision"]) is compared


def test_late_rain_on_the_readings_day_withdraws_the_anchor_and_says_so():
    rows = [_entry(-2, start=35.0), _entry(-1, start=40.0), _entry(0, start=57.0, anchored=True)]
    updates, carry = _rebuild(rows, _archive(dm1=20.0, d0=0.0))
    before = updates[DAY - timedelta(days=1)]["depletion_mm"]
    row = updates[DAY]
    assert row["depletion_mm"] == pytest.approx(before + 5.0) and carry == row["depletion_mm"]
    assert "calibrated_sensor_anchor_withdrawn:57.0:rain_time_unknown" in row["decision"]
    assert "prior_depletion_from_calibrated_sensor" not in row["decision"]
    assert "calibrated_start" not in row["decision"]
    # The day before now has that rain in its balance: nothing is missing from this one.
    assert "irrigation_unknown_inherited" not in row["decision"]


#: N-1 as computed (15.0 mm), then what was written on its row since, and the pass's reason.
_EDITED = {"irrigation_mm": 12.0, "irrigation_reported_by": "farmer-1"}


@pytest.mark.parametrize(
    "written,withdrawal,missing",
    [
        (_EDITED, Withdrawal("irrigation_time_unknown"), True),
        ({"rain_mm": 20.0, "rain_source": None}, None, True),  # the row itself says it
        # The same water, and the balance computed from it (a booking rebuilds its day).
        ({**_EDITED, "depletion_mm": 3.0}, Withdrawal("irrigation_time_unknown"), False),
        ({"rain_mm": 20.0, "rain_source": None, "depletion_mm": 0.0}, None, False),
        # Water the row does not have at all.
        ({}, Withdrawal("irrigation_not_booked:as_applied_run:a", True), True),
        ({}, Withdrawal("no_sensor_reading:reading_not_after_irrigation_stop:r", True), True),
        ({}, Withdrawal("no_sensor_reading:reading_not_after_irrigation_stop:r"), False),
        # A balance nobody can compute again is not known to hold it.
        ({**_EDITED, "taw_mm": None}, Withdrawal("irrigation_time_unknown"), True),
        # An edit of any size, beyond the rounding of a stored balance.
        ({"irrigation_mm": 0.05}, Withdrawal("irrigation_time_unknown"), True),
        ({"etc_mm": 5.004}, Withdrawal("irrigation_time_unknown"), False),
        # Withdrawn for the reading itself: only water known to be missing is said.
        ({}, Withdrawal("no_sensor_reading:reading_superseded", True), True),
        (_EDITED, Withdrawal("no_sensor_reading:reading_superseded"), False),
    ],
)
def test_a_withdrawn_day_is_an_upper_bound_when_its_start_lacks_the_water(
    written, withdrawal, missing
):
    rows = [
        _entry(-2, start=5.0),
        _entry(-1, start=10.0, **written),
        _entry(0, start=57.0, anchored=True),
    ]
    updates, _ = _rebuild(rows, {}, withdrawn={DAY: withdrawal} if withdrawal else None)
    row = updates[DAY]
    assert row["depletion_mm"] == rows[1]["depletion_mm"] + 5.0
    assert "calibrated_sensor_anchor_withdrawn:57.0:" in row["decision"]
    assert row["applied_water_status"] == ("inherited_unknown" if missing else "recorded")
    assert row["confidence"] == (0.4 if missing else 0.7)


def _withdraw(rows, observed=None, why="irrigation_time_unknown", unbooked=False):
    updates, _ = _rebuild(rows, observed or {}, withdrawn={DAY: Withdrawal(why, unbooked)})
    return updates[DAY]


def test_the_balance_of_the_day_before_is_computed_again_from_its_own_start():
    """Not from an older day's, and not from what its start was before this pass."""
    anchored = _entry(0, start=57.0, anchored=True)
    booked = {"irrigation_mm": 12.0, "depletion_mm": 3.0}  # 10 + 5 - 12: only from 10 mm
    # N-1 follows a missing day: what it started from is not stored, so 3.0 proves nothing.
    after_a_gap = [
        _entry(-4, start=5.0),
        _entry(-3, start=10.0),
        _entry(-1, start=10.0, **booked),
        anchored,
    ]
    assert _withdraw(after_a_gap)["applied_water_status"] == "inherited_unknown"
    # The first row the pass reads: nothing before it, so the same answer.
    assert _withdraw(after_a_gap[2:])["applied_water_status"] == "inherited_unknown"
    # N-2 changes in this pass (the archive has 10 mm): N-1 is rebuilt from the new N-2.
    rebuilt = [_entry(-3, start=5.0), _entry(-2, start=10.0), _entry(-1, start=15.0), anchored]
    row = _withdraw(rebuilt, _archive(dm2=10.0))
    assert row["depletion_mm"] == pytest.approx(15.0 - 9.84 + 5.0 + 5.0, abs=0.01)
    assert row["applied_water_status"] == "recorded"


def test_a_row_that_already_says_it_lacks_water_says_it_once():
    rows = [_entry(-1, start=10.0), _entry(0, start=57.0, anchored=True)]
    rows[1]["decision"] += ";irrigation_unknown_inherited"
    assert _withdraw(rows, unbooked=True)["decision"].count("irrigation_unknown_inherited") == 1
    assert _withdraw(rows[1:])["decision"].count("irrigation_unknown_inherited") == 1


def test_water_found_missing_after_the_start_went_is_said_then():
    """N was withdrawn earlier and reads as complete; the pass finds water N-1 does not have."""
    rows = [_entry(-2, start=5.0), _entry(-1, start=10.0), _entry(0, start=15.0)]
    rows[2]["decision"] = "auto:calibrated_sensor_anchor_withdrawn:57.0:irrigation_after_reading"
    assert _rebuild(rows, {}, withdrawn={DAY: Withdrawal(None, False)})[0] == {}
    updates, carry = _rebuild(rows, {}, withdrawn={DAY: Withdrawal(None, True)})
    assert set(updates) == {DAY} and carry == updates[DAY]["depletion_mm"] == 20.0
    assert updates[DAY]["applied_water_status"] == "inherited_unknown"
    assert updates[DAY]["confidence"] == 0.4


@pytest.mark.parametrize(
    "found,said",
    [(None, True), (Withdrawal(None), False), (Withdrawal(None, unread=True), True)],
)
def test_the_not_checked_note_goes_only_when_the_day_was_checked(found, said):
    note = "calibrated_sensor_not_checked:sensor_read_failed:X"
    rows = [
        _entry(-2, start=5.0),
        _entry(-1, start=50.0),
        _entry(0, start=57.0, anchored=True),
        _entry(1, start=62.0),
    ]
    rows[2]["decision"] += ";" + note
    withdrawn = {DAY: found} if found else {}
    # Checked alone, or while the archive's rain for N rewrites the row anyway.
    for observed in ({}, _archive(d0=10.0)):
        updates, _ = _rebuild(rows, observed, withdrawn=withdrawn)
        if DAY not in updates:
            assert said and not observed
            continue
        assert (note in updates[DAY]["decision"]) is said
        assert updates[DAY]["confidence"] == (0.4 if said else 0.7)
        assert measured_start(updates[DAY]) == START


def test_a_balance_of_unknown_direction_is_no_known_beginning():
    """Its zero is not exact, unlike the zero of a balance that only lacks water."""
    rows = [_entry(0, start=0.0, etc=0.0, anchored=True)]
    row = _withdraw(rows, why="no_sensor_reading:reading_superseded", unbooked=True)
    assert row["depletion_mm"] == 0.0 and row["applied_water_status"] == "recorded"
    assert row["decision"].endswith(";depletion_direction_unknown")
    assert "calibrated_sensor_anchor_withdrawn:0.0:no_sensor_reading" in row["decision"]
    head = _entry(1, start=0.0)
    assert ledger_chain_applied_water_status([head, row]) == "inherited_unknown"
    lacks = {**row, "decision": "auto:irrigation_unknown_inherited"}
    assert ledger_chain_applied_water_status([head, lacks]) == "recorded"
    # A balance to start from arrives before it: the row is computed, and says so no longer.
    updates, _ = _rebuild([_entry(-1, start=5.0), {**rows[0], **row}], _archive(d0=0.0))
    assert "direction_unknown" not in updates[DAY]["decision"]


@pytest.mark.parametrize(
    "before,start",
    [
        ([], None),  # no row for the reading's day
        ([_entry(-1, start=40.0, decision="auto:missing_days_consumption_estimated")], 45.0),
    ],
)
def test_rain_on_a_readings_day_that_cannot_take_it_still_ends_the_anchor(before, start):
    rows = [*before, _entry(0, start=57.0, anchored=True)]
    assert rain_reconcile_start(rows, DAY + timedelta(days=3), AUTO_CREATED_BY) == DAY - timedelta(
        days=1
    )
    updates, _ = _rebuild(rows, _archive(dm1=20.0))
    assert "calibrated_sensor_anchor_withdrawn:57.0:rain_time_unknown" in updates[DAY]["decision"]
    assert updates[DAY]["depletion_mm"] == (62.0 if start is None else start + 5.0)
    assert updates[DAY]["applied_water_status"] == "inherited_unknown"  # it lacks that rain
    assert _rebuild(rows, _archive(dm1=0.0))[0] == {}


def test_rain_on_a_readings_day_older_than_the_window_is_missing_from_the_next():
    """That day keeps its forecast, and its balance agrees with it: only the archive knows."""
    rows = [_entry(-2, start=5.0), _entry(-1, start=10.0), _entry(0, start=57.0, anchored=True)]
    updates, _ = _rebuild(rows, _archive(dm1=20.0), window_days=3)
    assert set(updates) == {DAY} and updates[DAY]["depletion_mm"] == 20.0
    assert updates[DAY]["applied_water_status"] == "inherited_unknown"


def test_a_persons_own_dry_day_is_not_overruled_by_the_archive():
    person = _entry(-1, start=40.0, created_by="farmer-1", decision="manual", rain_source=None)
    rows = [person, _entry(0, start=57.0, anchored=True)]
    assert _rebuild(rows, _archive(dm1=20.0))[0] == {}


def test_a_withdrawn_anchor_with_nothing_before_it_is_marked_not_hidden():
    rows = [_entry(0, start=57.0, anchored=True)]
    updates, carry = _rebuild(
        rows, {}, withdrawn={DAY: Withdrawal("irrigation_not_booked:as_applied_run:a", True)}
    )
    row = updates[DAY]
    assert row["depletion_mm"] == 62.0 == carry and row["confidence"] == 0.4
    assert row["applied_water_status"] == "inherited_unknown"
    assert row["decision"].endswith(
        "calibrated_sensor_anchor_withdrawn:57.0:irrigation_not_booked:as_applied_run:a;"
        "irrigation_unknown_inherited"
    )


def test_the_comparison_with_the_balance_is_made_again_against_the_rebuilt_day():
    """The probe disagreed with 10 mm; the archive has no such rain, and 40 mm agrees."""
    anchored = _entry(0, start=57.0, anchored=True)
    anchored["decision"] += ";calibrated_sensor_disagrees_with_balance"
    rows = [_entry(-2, start=30.0), _entry(-1, start=35.0, rain=31.0), anchored]
    updates, _ = _rebuild(rows, _archive(dm1=0.0))
    assert updates[DAY - timedelta(days=1)]["depletion_mm"] == 40.0
    assert "disagrees" not in updates[DAY]["decision"]
    assert updates[DAY]["depletion_mm"] == 62.0


def test_unrecorded_rain_on_the_readings_day_lowers_the_confidence():
    inputs = {"taw_mm": 90.0, "raw_mm": 45.0, "et0_mm": 5.0, "kc": 1.0, "rain_mm": 0.0}
    known, unknown = [
        compute_daily_ledger_entry(
            prev_depletion_mm=57.0,
            irrigation_mm=0.0,
            prior_from_calibrated_sensor=True,
            calibrated_sensor_notes=notes,
            **inputs,
        )
        for notes in ([], ["calibrated_day_rain_unknown"])
    ]
    assert (known["confidence"], unknown["confidence"]) == (0.7, 0.4)
    assert known["depletion_mm"] == unknown["depletion_mm"] == 62.0


REF = "as_applied:" + "a" * 64


def _book(rows, booked_day, water_at):
    updates, stale, carries = plan_verified_chain_recompute(
        rows, DAY + timedelta(days=booked_day), water_at=water_at, water_ref=REF
    )
    return {u["ledger_date"]: u for u in updates}, stale, carries


def test_water_booked_late_on_the_anchored_day_is_taken_from_its_measured_start():
    rows = [
        _entry(-1, start=5.0),
        _entry(0, start=57.0, irrigation=8.0, anchored=True, depletion_mm=62.0),
        _entry(1, start=62.0),
    ]
    updates, stale, _ = _book(rows, 0, READ_AT + timedelta(hours=12))
    assert updates[DAY]["depletion_mm"] == 54.0 and stale is None
    assert updates[DAY + timedelta(days=1)]["depletion_mm"] == 59.0


def test_water_that_stopped_before_the_reading_leaves_the_next_days_start_alone():
    rows = [
        _entry(-2, start=5.0),
        _entry(-1, start=40.0, irrigation=8.0, depletion_mm=45.0),
        _entry(0, start=57.0, anchored=True),
        _entry(1, start=62.0, decision="auto:missing_days_consumption_estimated"),
    ]
    updates, stale, carries = _book(rows, -1, READ_AT - timedelta(minutes=1))
    assert updates[DAY]["depletion_mm"] == 62.0
    # The probe is compared again, with the day before as the booking left it: 7 mm, not 45.
    assert updates[DAY]["decision"].removeprefix("auto:").split(";") == [
        "prior_depletion_from_calibrated_sensor",
        START.note(),
        "calibrated_sensor_disagrees_with_balance",
        "irrigation_response_less_than_booked",
    ]
    # What follows starts from the measurement: none of it lacks the booked water.
    assert (stale, carries) == (None, False) and DAY + timedelta(days=1) not in updates


@pytest.mark.parametrize(
    "water_at,why",
    [
        (READ_AT, "irrigation_after_reading"),
        (READ_AT + timedelta(hours=2), "irrigation_after_reading"),
        (READ_AT.replace(tzinfo=None) + timedelta(hours=2), "irrigation_after_reading"),
        (None, "irrigation_time_unknown"),
    ],
)
def test_water_not_known_to_stop_before_the_reading_withdraws_the_next_days_anchor(water_at, why):
    rows = [
        _entry(-2, start=5.0),
        _entry(-1, start=40.0, irrigation=8.0, depletion_mm=45.0),
        _entry(0, start=57.0, anchored=True),
        _entry(1, start=62.0),
    ]
    rows[1]["depletion_mm"] = 15.0
    updates, stale, _ = _book(rows, -1, water_at)
    before = updates[DAY - timedelta(days=1)]["depletion_mm"]
    assert before == 10.0 + 5.0 - 8.0 and stale is None
    assert updates[DAY]["depletion_mm"] == before + 5.0
    assert f"calibrated_sensor_anchor_withdrawn:57.0:{why}:{REF}" in updates[DAY]["decision"]
    assert updates[DAY + timedelta(days=1)]["depletion_mm"] == before + 10.0


def test_a_booking_two_days_before_the_anchor_does_not_reach_it():
    rows = [
        _entry(-3, start=5.0),
        _entry(-2, start=10.0, irrigation=8.0, depletion_mm=15.0),
        _entry(-1, start=15.0),
        _entry(0, start=57.0, anchored=True),
    ]
    updates, stale, _ = _book(rows, -2, None)
    assert updates[DAY - timedelta(days=1)]["depletion_mm"] == 12.0
    assert updates[DAY]["depletion_mm"] == 62.0 and stale is None


def test_a_withdrawn_day_after_an_uncomputed_booked_day_is_stale():
    uncomputed = _entry(-1, start=5.0, decision=None, depletion_mm=None)
    rows = [_entry(-2, start=5.0), uncomputed, _entry(0, start=57.0, anchored=True)]
    assert _book(rows, -1, None)[1] == DAY
    # ... and not when the reading followed that water: the start already has it.
    assert _book(rows, -1, READ_AT - timedelta(hours=1))[1:] == (None, False)


def test_unversioned_anchor_is_explicitly_unchecked_on_historical_reconciliation():
    rows = [_entry(-1, start=50.0), _entry(0, start=57.0, anchored=True)]
    updates, _ = _rebuild(rows, {}, withdrawn={DAY: Withdrawal(None, unread=True)})
    assert (
        "calibrated_sensor_not_checked:calibration_revision_unrecorded" in updates[DAY]["decision"]
    )
    assert updates[DAY]["confidence"] <= 0.4


_RECORD = {
    "calibration_id": "cal-1",
    "product_type": PRODUCT_TYPE,
    "status": "approved",
    "payload": {"slope": 1.5, "offset": 0.1},
}
_READING = {
    "observation_id": "obs-1",
    "source_id": "probe",
    "unit": "%",
    "quality_status": "accepted",
    "value": 21.5,
    "depth_from_cm": 0.0,
    "depth_to_cm": 30.0,
    "observed_at": READ_AT,
}


def _versioned_start():
    from api.water_ledger_inputs import _calibration_revision, _observation_revision

    return replace(
        START,
        calibration_id="cal-1",
        calibration_revision=_calibration_revision(_RECORD),
        observation_revision=_observation_revision(_READING),
    )


@pytest.mark.parametrize(
    ("reading", "records", "expected"),
    [
        ({}, [_RECORD], (None, False)),
        # Evidence that is gone or says something else withdraws the start ...
        ({}, [], ("calibration_revision_missing", False)),
        ({}, [{**_RECORD, "calibration_id": "cal-2"}], ("calibration_revision_missing", False)),
        ({}, [{**_RECORD, "status": "retired"}], ("calibration_revision_changed", False)),
        ({"value": 21.6}, [_RECORD], ("observation_revision_changed", False)),
        ({"depth_from_cm": 10.0}, [_RECORD], ("observation_revision_changed", False)),
        ({"depth_to_cm": 20.0}, [_RECORD], ("observation_revision_changed", False)),
        ({"quality_status": "suspect"}, [_RECORD], ("observation_revision_changed", False)),
        # ... and evidence that could not be read leaves it, not checked.
        ({"unread": True}, [_RECORD], (None, True)),
        (None, [_RECORD], (None, True)),
    ],
)
def test_a_start_is_withdrawn_by_evidence_that_changed_not_by_a_failed_read(
    reading, records, expected
):
    from api.water_ledger_inputs import _revision_refusal

    seen = None if reading is None else {**_READING, **reading}
    assert _revision_refusal(_versioned_start(), seen, records) == expected


def test_a_start_whose_revision_could_not_be_read_says_so():
    start = replace(_versioned_start(), accepted_difference=1.5)
    anchored = _entry(0, start=57.0, anchored=True)
    anchored["decision"] = anchored["decision"].replace(
        START.note(), ";".join(start.evidence_notes())
    )
    assert measured_start(anchored) == start
    rows = [_entry(-1, start=50.0), anchored]
    updates, _ = _rebuild(rows, {}, withdrawn={DAY: Withdrawal(None, unread=True)})
    said = updates[DAY]["decision"]
    assert "calibrated_sensor_not_checked:calibration_revision_unread" in said
    assert "calibration_revision_unrecorded" not in said
    assert measured_start(updates[DAY]) == start  # which calibration it was is kept
    assert said.count("calibrated_difference_accepted:1.5") == 1  # and what the farm accepted


def test_a_revision_noted_for_another_calibration_is_not_the_starts():
    start = _versioned_start()
    other = replace(start, calibration_id="cal-2")
    begun, revision = start.evidence_notes()
    assert other.evidence_notes()[1] != revision
    row = _entry(0, start=57.0, anchored=True)
    row["decision"] = row["decision"].replace(
        START.note(), ";".join((begun, other.evidence_notes()[1]))
    )
    assert measured_start(row) == replace(
        start, calibration_revision=None, observation_revision=None
    )


def test_a_revision_is_of_the_content_not_of_its_key_order_or_time_zone():
    from api.water_ledger_inputs import _calibration_revision, _observation_revision

    record = {"calibration_id": "c", "product_type": "p", "status": "approved"}
    one = _calibration_revision({**record, "payload": {"slope": 1.5, "offset": 0.1}})
    assert one == _calibration_revision({**record, "payload": {"offset": 0.1, "slope": 1.5}})
    assert one != _calibration_revision({**record, "payload": {"slope": 1.6, "offset": 0.1}})
    reading = {
        "observation_id": "o",
        "source_id": "s",
        "unit": "%",
        "quality_status": "valid",
        "value": 21.5,
        "depth_from_cm": 0.0,
        "depth_to_cm": 30.0,
        "observed_at": READ_AT,
    }
    aden = READ_AT.astimezone(timezone(timedelta(hours=3)))
    assert _observation_revision(reading) == _observation_revision({**reading, "observed_at": aden})
    assert _observation_revision(reading) != _observation_revision({**reading, "value": 21.6})


def test_calibration_revision_note_roundtrips_and_survives_rebuild():
    start = replace(
        START,
        calibration_id="cal:1;ver",
        calibration_revision="a" * 64,
        observation_revision="b" * 64,
    )
    row = _entry(0, start=57.0, anchored=True)
    row["decision"] = "auto:prior_depletion_from_calibrated_sensor;" + ";".join(
        start.evidence_notes()
    )
    assert measured_start(row) == start
    rebuilt = rebuild_ledger_row(
        row,
        start_depletion_mm=50.0,
        rain_mm=0.0,
        rain_source=row["rain_source"],
        taw_mm=90.0,
        raw_mm=45.0,
    )
    assert measured_start(rebuilt) == start
    assert (
        measured_start(
            {"decision": row["decision"] + ";" + start.evidence_notes()[1]}
        ).calibration_revision
        is None
    )
