"""Nursery-only evidence. No field soil table, lab approval or live service is implied."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from shared.nursery import measurements as m
from shared.nursery.commands import independent

pytestmark = pytest.mark.unit
NOW = datetime(2026, 12, 30, 8, tzinfo=UTC)


def ready_commands(
    when: datetime | Callable[[], datetime], tray_id: str = "tray1"
) -> Iterator[tuple[str, dict, str]]:
    """One complete batch. Supply a callable for a moving server clock."""
    for parameter, reading in (
        (
            "ec",
            dict(
                matrix="coco_peat",
                unit="mS/cm",
                value=1.45,
                blank_ec=0.35,
                water_parts=3,
                wait_seconds=900,
            ),
        ),
        ("ph", dict(matrix="coco_peat", unit="pH", value=6.6, water_parts=2, wait_seconds=60)),
        ("lux", dict(matrix="canopy", unit="lux", value=8500)),
    ):
        cert = f"cert-{parameter}"
        clock = when() if callable(when) else when
        yield (
            "calibrate",
            {
                "certificate_id": cert,
                "device_id": f"serial-{parameter}",
                "parameter": parameter,
                "valid_until": (clock + timedelta(days=30)).isoformat(),
                "evidence_ref": f"doc-{cert}",
            },
            "operator",
        )
        yield "approve_calibration", {"certificate_id": cert}, "reviewer"
        clock = when() if callable(when) else when
        yield (
            "measure",
            {
                "certificate_id": cert,
                "location": "bench-a",
                "sample_id": "sample-1",
                "observed_at": clock.isoformat(),
                **reading,
            },
            "operator",
        )
    for task in ("floor", "net", "dibbler", "door", "cover", "box", "shade", "irrigation"):
        conditions = {
            "shade": {"season": "winter", "black_net_under_roof": False},
            "irrigation": {"overwatered": False},
        }
        yield (
            "maintenance",
            {
                "task": task,
                "action": "complete",
                "evidence_ref": f"inspection-{task}",
                **conditions.get(task, {}),
            },
            "operator",
        )
    yield "tray_use", {"tray_id": tray_id, "max_uses": 3}, "operator"


def batch(batch_id="seed-1"):
    return {"batch_id": batch_id, "sown_at": (NOW - timedelta(days=12)).isoformat()}


def command(state, kind, body, actor="operator", at=NOW):
    m.apply(state, kind, m.COMMANDS[kind].model_validate(body), actor, at)


def ready(*, adjust=None):
    state = batch()
    for kind, body, actor in ready_commands(NOW):
        if adjust:
            adjust(kind, body)
        command(state, kind, body, actor)
    return state


def test_release_requires_one_batch_and_current_evidence_after_json_round_trip():
    state = json.loads(json.dumps(ready(), allow_nan=False))
    assert m.release_gaps(state, NOW) == []
    values = state["measurements"]
    assert values["ec"]["corrected_ec"] == 1.1
    assert (values["ec"]["value"], values["ec"]["blank_ec"]) == (1.45, 0.35)
    assert values["ph"]["method"] == "coco_peat_1_2"
    assert values["lux"]["device_id"] == "serial-lux"
    assert values["lux"]["age_days"] == 12
    assert not ({"ec_dsm", "soil_ph", "ece_ds_m"} & values.keys())
    assert m.release_gaps(state, NOW + timedelta(hours=24)) == [
        "ec_stale",
        "ph_stale",
        "lux_stale",
        "box_overdue",
        "cover_overdue",
        "door_overdue",
        "floor_overdue",
        "irrigation_overdue",
        "shade_overdue",
    ]
    assert "active_tray_required" in m.release_gaps(batch(), NOW)


def test_dedicated_water_result_cannot_replace_extraction_water_or_substrate():
    state = ready()
    raw = {
        "certificate_id": "cert-ec",
        "sample_id": "water-1",
        "matrix": "irrigation_water",
        "unit": "mS/cm",
        "value": 2.5,
        "observed_at": NOW.isoformat(),
        "location": "well",
    }
    command(state, "measure", raw)
    assert state["measurements"]["water_ec"]["value"] == 2.5
    assert state["measurements"]["ec"]["corrected_ec"] == 1.1
    assert "corrected_ec" not in state["measurements"]["water_ec"]
    del state["measurements"]["ec"]
    assert "ec_missing" in m.release_gaps(state, NOW)


@pytest.mark.parametrize(
    "index,changes",
    [
        (2, {"blank_ec": None}),
        (2, {"blank_ec": -1}),
        (2, {"blank_ec": 1.46}),
        (2, {"wait_seconds": 899}),
        (2, {"water_parts": 2}),
        (2, {"value": -1}),
        (2, {"unit": "pH"}),
        (2, {"matrix": "soil"}),
        (2, {"matrix": "irrigation_water"}),
        (2, {"unit": "ECe"}),
        (2, {"soil_ec": 1}),
        (2, {"blank_ec": False}),
        (5, {"value": 14.1}),
        (5, {"value": None}),
        (5, {"blank_ec": 0.0}),
        (5, {"water_parts": 3}),
        (5, {"wait_seconds": 59}),
        (5, {"wait_seconds": 121}),
        (8, {"unit": "W/m²"}),
        (8, {"value": -1}),
        (8, {"matrix": "air"}),
        (8, {"wait_seconds": 1}),
        (8, {"water_parts": 1}),
        (8, {"blank_ec": 0}),
        (8, {"certificate_id": "cert-ec"}),
        (8, {"sample_id": "  "}),
    ],
)
def test_other_matrices_wrong_units_and_bad_preparation_are_refused(index, changes):
    state = batch()
    commands = list(ready_commands(NOW))
    for k, body, actor in commands[:index]:
        command(state, k, body, actor)
    before = deepcopy(state)
    with pytest.raises(ValueError):
        command(state, "measure", {**commands[index][1], **changes})
    assert state == before


@pytest.mark.parametrize(
    "field,bad",
    [
        ("value", True),
        ("value", "2"),
        ("value", float("nan")),
        ("value", float("inf")),
        ("value", 10**500),
        ("water_parts", 3.0),
        ("wait_seconds", "900"),
        ("observed_at", NOW.replace(tzinfo=None).isoformat()),
        ("observed_at", 1_798_500_000),
        ("sample_id", "\x00"),
        ("unknown_field", 1),
        ("device_id", "foreign"),
    ],
)
def test_measurement_boundary_is_strict(field, bad):
    body = list(ready_commands(NOW))[2][1]
    with pytest.raises(ValidationError):
        m.Measure.model_validate({**body, field: bad})


def test_valid_zero_ec_measured_and_not_missing():
    def zero_ec(kind, body):
        if kind == "measure" and body["unit"] == "mS/cm":
            body.update(value=0, blank_ec=0)

    state = ready(adjust=zero_ec)
    assert state["measurements"]["ec"]["corrected_ec"] == 0
    assert m.release_gaps(state, NOW) == []


@pytest.mark.parametrize(
    "parameter,unit,value,bad",
    [
        ("humidity", "%", 84, 101),
        ("temperature", "°C", 21, -25),
    ],
)
def test_air_measurements_keep_instrument_channel_separate(parameter, unit, value, bad):
    state = ready()
    command(
        state,
        "calibrate",
        {
            "certificate_id": "air1",
            "device_id": "weather-1",
            "channel_id": "north",
            "parameter": parameter,
            "valid_until": (NOW + timedelta(days=1)).isoformat(),
            "evidence_ref": "instrument-cert",
        },
    )
    command(state, "approve_calibration", {"certificate_id": "air1"}, "another")
    reading = {
        "certificate_id": "air1",
        "location": "A",
        "sample_id": "weather",
        "observed_at": NOW.isoformat(),
        "matrix": "air",
        "value": value,
        "unit": unit,
    }
    with pytest.raises(ValueError, match="out_of_range"):
        command(state, "measure", {**reading, "value": bad})
    command(state, "measure", reading)
    assert state["measurements"][parameter]["channel_id"] == "north"
    assert not m.release_gaps(state, NOW)


def test_latest_location_and_sample_must_match():
    def mismatch(kind, body):
        if kind == "measure" and body["unit"] == "pH":
            body.update(sample_id="other", location="west")

    assert set(m.release_gaps(ready(adjust=mismatch), NOW)) == {
        "substrate_sample_mismatch",
        "measurement_location_mismatch",
    }


def test_calibration_candidate_requires_independent_approval_and_revocation_is_final():
    state = batch()
    candidate, approve, reading = list(ready_commands(NOW))[:3]
    command(state, *candidate)
    with pytest.raises(ValueError, match="certificate_id_used"):
        command(state, *candidate)
    with pytest.raises(ValueError, match="independent"):
        command(state, approve[0], approve[1], " OPERATOR ")
    with pytest.raises(ValueError, match="certificate_not_valid"):
        command(state, *reading)
    command(state, *approve)
    command(state, *reading)
    command(state, "revoke_calibration", {"certificate_id": "cert-ec", "evidence_ref": "recall"})
    assert "ec_certificate_invalid" in m.release_gaps(state, NOW)
    with pytest.raises(ValueError, match="not_approvable"):
        command(state, *approve)
    with pytest.raises(ValueError, match="not_valid"):
        command(state, *reading)


def test_replacement_does_not_resurrect_stale_reading():
    state = ready()
    cert = list(ready_commands(NOW))[0][1]
    command(state, "calibrate", {**cert, "certificate_id": "new-ec"})
    command(state, "approve_calibration", {"certificate_id": "new-ec"}, "reviewer")
    assert "ec_certificate_invalid" in m.release_gaps(state, NOW)


def test_certificate_and_observation_intervals_are_checked_in_utc():
    state = ready()
    reading = list(ready_commands(NOW))[2][1]
    with pytest.raises(ValueError, match="certificate_not_valid"):
        command(state, "measure", {**reading, "observed_at": NOW - timedelta(seconds=1)})
    with pytest.raises(ValueError, match="invalid_observation_time"):
        command(state, "measure", {**reading, "observed_at": NOW + timedelta(seconds=1)})
    with pytest.raises(ValueError, match="reading_out_of_order"):
        command(state, "measure", reading)
    assert "ec_certificate_invalid" in m.release_gaps(state, NOW + timedelta(days=30))
    with pytest.raises(ValueError, match="timezone_required"):
        m.release_gaps(state, NOW.replace(tzinfo=None))


def test_a_plan_cannot_replace_check_or_repair_and_repair_requires_recheck():
    state = ready()
    base = {"task": "net", "evidence_ref": "work-order"}
    for action in ("damage", "plan"):
        command(state, "maintenance", {**base, "action": action})
        assert "net_damaged" in m.release_gaps(state, NOW)
    with pytest.raises(ValueError, match="repair_required"):
        command(state, "maintenance", {**base, "action": "complete"})
    command(state, "maintenance", {**base, "action": "repair"})
    assert m.release_gaps(state, NOW) == ["net_unchecked"]
    command(state, "maintenance", {**base, "action": "complete"})
    assert m.release_gaps(state, NOW) == []
    command(state, "maintenance", {"task": "cover", "action": "damage", "evidence_ref": "tear"})
    assert "cover_damaged" in m.release_gaps(state, NOW)


def test_three_calendar_months_not_fixed_ninety_days():
    state = ready()
    net_date = datetime(2026, 11, 30, 8, tzinfo=UTC)
    state["maintenance"]["net"]["complete"]["at"] = net_date.isoformat()
    end = datetime(2027, 2, 28, 8, tzinfo=UTC)
    assert "net_overdue" not in m.release_gaps(state, end - timedelta(seconds=1))
    assert "net_overdue" in m.release_gaps(state, end)


def test_farm_tray_custody_cannot_be_reset_by_another_batch():
    state = ready()
    another = {**batch("seed-2"), "trays": state["trays"]}
    use = {"tray_id": "tray1", "max_uses": 3}
    evidence = {"tray_id": "tray1", "evidence_ref": "receipt"}
    with pytest.raises(ValueError, match="tray_unavailable"):
        command(another, "tray_use", use)
    with pytest.raises(ValueError, match="tray_not_controlled"):
        command(another, "tray_retire", evidence)
    with pytest.raises(ValueError, match="dirty_return_required"):
        command(state, "tray_sanitize", {**evidence, "method": "documented"})
    command(state, "tray_return", {**evidence, "condition": "intact"})
    assert "active_tray_required" in m.release_gaps(state, NOW)
    with pytest.raises(ValueError, match="tray_unavailable"):
        command(another, "tray_use", use)
    command(state, "tray_sanitize", {**evidence, "method": "documented"})
    with pytest.raises(ValueError, match="lifetime"):
        command(another, "tray_use", {**use, "max_uses": 4})
    command(another, "tray_use", use)
    assert another["trays"]["tray1"]["uses"] == 2
    assert "active_tray_required" in m.release_gaps(state, NOW)
    command(another, "tray_return", {**evidence, "condition": "damaged"})
    assert another["trays"]["tray1"]["status"] == "retired"


@pytest.mark.parametrize("limit", [1, 2, 3, 4])
def test_lifetime_includes_first_use(limit):
    state = batch()
    use = {"tray_id": "t", "max_uses": limit}
    for i in range(limit):
        if i:
            command(
                state, "tray_sanitize", {"tray_id": "t", "evidence_ref": "x", "method": "checked"}
            )
        command(state, "tray_use", use)
        command(state, "tray_return", {"tray_id": "t", "condition": "intact", "evidence_ref": "x"})
    assert state["trays"]["t"]["status"] == "retired"
    with pytest.raises(ValueError, match="tray_unavailable"):
        command(state, "tray_use", use)


@pytest.mark.parametrize("bad", [True, 0, "1", 1.0, 5])
def test_strict_tray_lifetime(bad):
    with pytest.raises(ValidationError):
        command(batch(), "tray_use", {"tray_id": "t", "max_uses": bad})


def test_repaired_evidence_does_not_restore_an_old_release():
    state = ready()
    state["released"] = 10
    for action in ("plan", "damage", "repair", "complete"):
        command(state, "maintenance", {"task": "net", "action": action, "evidence_ref": "x"})
        assert state["released"] == (10 if action == "plan" else 0)
    assert m.release_gaps(state, NOW) == []
    assert state["released"] == 0


def test_new_measurement_even_with_valid_certificate_needs_fresh_review():
    state = ready()
    state["released"] = 10
    t = NOW + timedelta(minutes=5)
    reading = {**list(ready_commands(NOW))[2][1], "observed_at": t.isoformat()}
    command(state, "measure", reading, at=t)
    assert not m.release_gaps(state, t)
    assert state["released"] == 0


def test_simultaneous_lux_sweep_keeps_primary_and_latest_values_per_position():
    state = ready()
    readings = state["measurements"]
    remote = {
        **list(ready_commands(NOW))[8][1],
        "location": "bench-b",
        "height_cm": 42.5,
        "shade": "white",
        "value": 7100,
    }
    command(state, "measure", remote)
    assert readings["lux"]["location"] == "bench-a"
    assert readings["lux"]["value"] == 8500
    assert state["lux_by_location"]["bench-b"]["height_cm"] == 42.5
    assert state["lux_by_location"]["bench-b"]["shade"] == "white"
    with pytest.raises(ValueError, match="reading_out_of_order"):
        command(state, "measure", dict(remote, value=2000))
    later = NOW + timedelta(minutes=5)
    command(state, "measure", dict(remote, observed_at=later, value=7400), at=later)
    assert state["lux_by_location"]["bench-b"]["value"] == 7400
    assert readings["lux"]["location"] == "bench-a"
    assert not m.release_gaps(state, later)


def test_lux_at_another_bench_does_not_replace_missing_primary():
    def different_location(kind, body):
        if kind == "measure" and body["unit"] == "lux":
            body["location"] = "bench-b"

    state = ready(adjust=different_location)
    assert "lux_missing" in m.release_gaps(state, NOW)
    later = NOW + timedelta(minutes=1)
    for index in (2, 5):
        reading = list(ready_commands(NOW))[index][1]
        command(state, "measure", dict(reading, location="bench-b", observed_at=later), at=later)
    assert not m.release_gaps(state, later)
    assert state["measurements"]["lux"]["location"] == "bench-b"


@pytest.mark.parametrize(
    "index,metadata",
    [
        (8, {"height_cm": -1}),
        (8, {"height_cm": True}),
        (8, {"shade": "free text"}),
        (2, {"height_cm": 0}),
        (5, {"shade": "black"}),
    ],
)
def test_lighting_metadata_is_typed_and_only_for_lux(index, metadata):
    rows = list(ready_commands(NOW))
    state = batch()
    for kind, body, actor in rows[:index]:
        command(state, kind, body, actor)
    with pytest.raises(ValueError):
        command(state, "measure", {**rows[index][1], **metadata})


@pytest.mark.parametrize("task", ["door", "cover", "box", "shade", "irrigation"])
def test_missing_daily_check_is_never_an_implicit_pass(task):
    state = ready()
    del state["maintenance"][task]
    assert m.release_gaps(state, NOW) == [f"{task}_unchecked"]


@pytest.mark.parametrize(
    "task,conditions",
    [
        ("shade", {"season": "winter", "black_net_under_roof": True}),
        ("irrigation", {"overwatered": True}),
    ],
)
def test_reported_adverse_condition_is_recorded_and_blocks_release(task, conditions):
    state = ready()
    body = {"task": task, "action": "complete", "evidence_ref": "condition"}
    with pytest.raises(ValueError, match="condition_mismatch"):
        command(state, "maintenance", body)
    command(state, "maintenance", {**body, **conditions})
    assert m.release_gaps(state, NOW) == [f"{task}_review_required"]
    assert state["maintenance"][task]["complete"]["evidence_ref"] == "condition"


def _standard(**overrides):
    return {
        **list(ready_commands(NOW))[0][1],
        "standard_ref": "conductivity-standard-lot-42",
        "unit": "mS/cm",
        "reference_value": 1.41,
        "observed_value": 1.43,
        "tolerance": 0.02,
        **overrides,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"unit": "lux"},
        {"reference_value": None},
        {"standard_ref": ""},
        {"observed_value": True},
        {"observed_value": -1},
        {"tolerance": -0.01},
        {"unit": None},
        {"observed_value": float("inf")},
        {"tolerance": "0.02"},
    ],
)
def test_calibration_reference_is_complete_finite_and_unit_matched(changes):
    with pytest.raises(ValidationError):
        m.Calibrate.model_validate(_standard(**changes))


def test_independent_approval_retains_out_of_tolerance_evidence_without_using_it():
    state = batch()
    command(state, "calibrate", _standard(observed_value=1.431))
    with pytest.raises(ValueError, match="calibration_out_of_tolerance"):
        command(state, "approve_calibration", {"certificate_id": "cert-ec"}, "reviewer")
    rejected = state["calibrations"]["cert-ec"]
    assert rejected["status"] == "pending" and rejected["observed_value"] == 1.431
    with pytest.raises(ValueError, match="certificate_not_valid"):
        command(state, *list(ready_commands(NOW))[2])
    command(state, "calibrate", _standard(certificate_id="repeat"))
    command(state, "approve_calibration", {"certificate_id": "repeat"}, "reviewer")
    assert state["calibrations"]["repeat"]["status"] == "approved"


@pytest.mark.parametrize("capacity", [0, -1, True, 40.1, "24"])
def test_tray_capacity_requires_positive_integer(capacity):
    with pytest.raises(ValidationError):
        m.TrayUse.model_validate({"tray_id": "T", "max_uses": 2, "capacity_cells": capacity})


def test_known_capacity_sums_only_active_trays_and_stays_fixed_on_reuse():
    def assign(kind, body):
        if kind == "tray_use":
            body["capacity_cells"] = 100

    state = ready(adjust=assign)
    state["available"] = 101
    assert m.release_gaps(state, NOW) == ["tray_capacity_insufficient"]
    use = {"tray_id": "extra", "max_uses": 2}
    command(state, "tray_use", dict(use, capacity_cells=20))
    assert m.release_gaps(state, NOW) == []
    command(state, "tray_return", {"tray_id": "extra", "condition": "intact", "evidence_ref": "r"})
    assert m.release_gaps(state, NOW) == ["tray_capacity_insufficient"]
    command(state, "tray_sanitize", {"tray_id": "extra", "method": "checked", "evidence_ref": "s"})
    with pytest.raises(ValueError, match="capacity_immutable"):
        command(state, "tray_use", dict(use, capacity_cells=30))
    command(state, "tray_use", use)
    assert state["trays"]["extra"]["capacity_cells"] == 20
    assert not m.release_gaps(state, NOW)


@pytest.mark.parametrize(
    "task,policy",
    [
        ("floor", {"interval_hours": 25}),
        ("floor", {"interval_hours": True}),
        ("floor", {"interval_months": 1}),
        ("net", {"interval_months": 4}),
        ("net", {"interval_months": 0}),
        ("door", {"interval_hours": 4}),
    ],
)
def test_local_checks_cannot_extend_or_cross_safety_intervals(task, policy):
    with pytest.raises(ValueError):
        command(
            batch(),
            "maintenance",
            {"task": task, "action": "complete", "evidence_ref": "policy", **policy},
        )


def test_stricter_hygiene_deadlines_use_the_recorded_interval():
    state = ready()
    for task, policy in (("floor", {"interval_hours": 6}), ("net", {"interval_months": 1})):
        command(
            state,
            "maintenance",
            {"task": task, "action": "complete", "evidence_ref": "policy", **policy},
        )
    assert not m.release_gaps(state, NOW + timedelta(hours=5, minutes=59))
    assert m.release_gaps(state, NOW + timedelta(hours=6)) == ["floor_overdue"]
    assert "net_overdue" not in m.release_gaps(state, NOW.replace(year=2027, month=1, day=29))
    assert "net_overdue" in m.release_gaps(state, NOW.replace(year=2027, month=1, day=30))


def _shared_work(part):
    """A ready batch in which "helper" did one part of the work and "operator" the rest."""
    state = batch()
    for kind, body, actor in ready_commands(NOW):
        mine = part in (kind, body.get("certificate_id")) and actor == "operator"
        command(state, kind, body, "helper" if mine and kind != "calibrate" else actor)
    light = {**list(ready_commands(NOW))[8][1], "location": "bench-b"}
    command(state, "measure", light, "helper" if part == "light-elsewhere" else "operator")
    assert not m.release_gaps(state, NOW)
    return state


@pytest.mark.parametrize("part", ["cert-ec", "cert-ph", "light-elsewhere", "tray_use"])
def test_whoever_did_any_part_of_the_work_does_not_release_it(part):
    state = _shared_work(part)
    assert not independent(state, "helper")
    assert independent(state, "reviewer")
    assert independent(_shared_work("nothing"), "helper")


def test_a_name_in_capitals_is_the_same_person():
    state = _shared_work("cert-ec")
    assert not independent(state, "HELPER")


def test_a_certificate_of_one_channel_does_not_end_that_of_another():
    state = batch()
    calibration = list(ready_commands(NOW))[0][1]

    def approved(name, channel):
        body = {**calibration, "certificate_id": name, "channel_id": channel}
        command(state, "calibrate", body)
        command(state, "approve_calibration", {"certificate_id": name}, "reviewer")
        return {key: cert["status"] for key, cert in state["calibrations"].items()}

    approved("north", "1")
    assert approved("south", "2") == {"north": "approved", "south": "approved"}
    assert approved("north again", "1")["north"] == "superseded"


def test_a_reading_is_not_entered_after_its_certificate_expired():
    state = batch()
    calibrate, approve, (kind, reading, actor) = list(ready_commands(NOW))[:3]
    command(state, *calibrate)
    command(state, *approve)
    end = NOW + timedelta(days=30)
    in_time = {**reading, "observed_at": (end - timedelta(hours=1)).isoformat()}
    with pytest.raises(ValueError, match="certificate_not_valid"):
        command(state, kind, in_time, actor, at=end)
    command(state, kind, in_time, actor, at=end - timedelta(minutes=1))


def test_the_light_of_a_place_follows_the_sample_only_to_where_it_was_measured():
    state = ready()
    sample = list(ready_commands(NOW))[2][1]

    def sampled(location, minutes):
        at = NOW + timedelta(minutes=minutes)
        command(state, "measure", {**sample, "location": location, "observed_at": at}, at=at)
        return state["measurements"].get("lux")

    here = state["measurements"]["lux"]
    assert sampled("bench-b", 1) is None
    assert "lux_missing" in m.release_gaps(state, NOW + timedelta(minutes=1))
    assert sampled("bench-a", 2) == here
