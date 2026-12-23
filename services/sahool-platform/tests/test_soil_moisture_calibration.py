"""Calibrated soil moisture reaches the water balance (SM-01..SM-09), and only when approved."""

from __future__ import annotations

import pytest
from api.water_ledger_auto import compute_daily_ledger_entry
from api.water_ledger_inputs import (
    PRODUCT_TYPE,
    anchor_not_before,
    apply_calibration,
    balance_disagreement,
    calibrated_prior_depletion,
    calibration_problem,
    depletion_from_vwc,
    irrigation_response,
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
ZONE = {"field_capacity": 0.30, "wilting_point": 0.15, "taw_mm": 90.0, "raw_mm": 45.0}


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
    near = balance_disagreement(60.0, 57.0, 10.2)
    far = balance_disagreement(85.0, 57.0, 10.2)
    assert near["disagrees"] is False and far["disagrees"] is True and far["limit_mm"] == 20.4
    assert balance_disagreement(None, 57.0, 10.2) == {"compared": False}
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
    out = irrigation_response(30.0, balance_disagreement(balance_mm, probe_mm, 5.0))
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
    compared = balance_disagreement(20.0, 50.0, 5.0)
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


def _water(mm, reported_by=None, created_by="water-balance-auto"):
    return {"irrigation_mm": mm, "irrigation_reported_by": reported_by, "created_by": created_by}


def _valves(open_runs=0, runs_mm=0.0, last_stop=None):
    return {"open_runs": open_runs, "runs_mm": runs_mm, "last_stop": last_stop}


def _measured(name="a", mm=10.0, stopped_at=8, booked=True, corrected=False):
    return {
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
    assert anchor_not_before(water=water, valve_runs=valves, measured_runs=measured) == expected
