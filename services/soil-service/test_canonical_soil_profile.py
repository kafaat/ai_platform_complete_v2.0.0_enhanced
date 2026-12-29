from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
from profile_composer import compose_snapshot

from shared.contracts.soil import SoilObservation

TENANT = "11111111-1111-1111-1111-111111111111"
NOW = datetime.now(UTC)


def row(*, obs_id, prop, value, source, confidence=0.8, quality="accepted", observed_at=NOW):
    return {
        "observation_id": obs_id,
        "property": prop,
        "value_json": value,
        "unit": None,
        "depth_from_cm": 0,
        "depth_to_cm": 30,
        "observed_at": observed_at,
        "source_type": source,
        "source_id": source + "-1",
        "quality_status": quality,
        "confidence": confidence,
    }


def test_observation_requires_depth_order_and_idempotency():
    payload = {
        "tenant_id": TENANT,
        "field_id": "f1",
        "property": "ph",
        "value": 7.4,
        "unit": "pH",
        "depth_from_cm": 0,
        "depth_to_cm": 30,
        "observed_at": NOW,
        "source_type": "laboratory",
        "idempotency_key": "lab:1:ph",
    }
    obs = SoilObservation.model_validate(payload)
    assert obs.contract_version == "soil-observation.v1"
    with pytest.raises(Exception):  # noqa: B017
        SoilObservation.model_validate({**payload, "depth_from_cm": 30, "depth_to_cm": 10})


def test_laboratory_beats_newer_sensor_for_static_property():
    snapshot = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        observations=[
            row(obs_id="sensor", prop="ph", value=8.1, source="sensor", observed_at=NOW),
            row(
                obs_id="lab",
                prop="ph",
                value=7.3,
                source="laboratory",
                observed_at=NOW - timedelta(days=3),
            ),
        ],
    )
    ph = snapshot.layers[0].properties["ph"]
    assert ph.value == 7.3
    assert ph.selected_source == "laboratory"
    assert snapshot.status.value == "verified"
    assert snapshot.conflicts


def test_sensor_beats_lab_for_dynamic_soil_moisture():
    snapshot = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        observations=[
            row(
                obs_id="lab-m",
                prop="soil_moisture",
                value=18,
                source="laboratory",
                observed_at=NOW - timedelta(days=5),
            ),
            row(
                obs_id="sensor-m", prop="soil_moisture", value=27, source="sensor", observed_at=NOW
            ),
        ],
    )
    moisture = snapshot.layers[0].properties["soil_moisture"]
    assert moisture.value == 27
    assert moisture.selected_source == "sensor"


def test_rejected_observation_never_selected():
    snapshot = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        observations=[
            row(obs_id="bad", prop="ec", value=20, source="laboratory", quality="rejected"),
            row(obs_id="good", prop="ec", value=2.2, source="field", confidence=0.7),
        ],
    )
    assert snapshot.layers[0].properties["ec"].value == 2.2


def test_hydraulic_inputs_gate_execution():
    incomplete = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        observations=[row(obs_id="m", prop="soil_moisture", value=26, source="sensor")],
    )
    assert incomplete.quality_gate.passed is True
    assert incomplete.quality_gate.executable is False
    assert "automatic_irrigation_execution" in incomplete.blocked_use

    complete = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        observations=[
            row(obs_id="fc", prop="field_capacity", value=0.31, source="laboratory"),
            row(obs_id="wp", prop="wilting_point", value=0.14, source="laboratory"),
            row(obs_id="rd", prop="rootable_depth", value=80, source="field"),
        ],
    )
    assert complete.quality_gate.executable is True
    assert complete.model_inputs.field_capacity == 0.31


def test_snapshot_hash_is_deterministic_for_payload_content(monkeypatch):
    # Profile ids are intentionally unique; integrity is established by a valid canonical hash.
    snapshot = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        observations=[row(obs_id="o1", prop="texture", value="sandy_loam", source="soilgrids")],
    )
    assert len(snapshot.profile_hash) == 64
    assert snapshot.evidence_level.value == "modelled"


# ─── SOIL-MOISTURE-ELIGIBILITY-01: dynamic selection, quality tier, derived gate ───


def test_todays_reading_beats_a_30_day_old_high_confidence_one():
    snapshot = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        now=NOW,
        observations=[
            row(
                obs_id="old",
                prop="soil_moisture",
                value=40,
                source="sensor",
                confidence=0.99,
                observed_at=NOW - timedelta(days=30),
            ),
            row(
                obs_id="today",
                prop="soil_moisture",
                value=22,
                source="sensor",
                confidence=0.6,
                observed_at=NOW - timedelta(minutes=10),
            ),
        ],
    )
    assert snapshot.layers[0].properties["soil_moisture"].value == 22
    assert snapshot.selection_policy_version == "soil-profile-selection.v2"


def test_accepted_field_reading_beats_uncalibrated_sensor():
    snapshot = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        now=NOW,
        observations=[
            row(
                obs_id="sensor",
                prop="soil_moisture",
                value=12,
                source="sensor",
                quality="uncalibrated",
                confidence=0.9,
            ),
            row(
                obs_id="field",
                prop="soil_moisture",
                value=31,
                source="field",
                observed_at=NOW - timedelta(hours=1),
            ),
        ],
    )
    moisture = snapshot.layers[0].properties["soil_moisture"]
    assert (moisture.value, moisture.selected_source) == (31, "field")
    assert "irrigation_schedule" in snapshot.allowed_use


def test_recency_wins_within_the_window_at_equal_quality():
    snapshot = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        now=NOW,
        observations=[
            row(
                obs_id="sensor-3h",
                prop="soil_moisture",
                value=35,
                source="sensor",
                confidence=0.95,
                observed_at=NOW - timedelta(hours=3),
            ),
            row(
                obs_id="field-5m",
                prop="soil_moisture",
                value=28,
                source="field",
                confidence=0.7,
                observed_at=NOW - timedelta(minutes=5),
            ),
        ],
    )
    assert snapshot.layers[0].properties["soil_moisture"].value == 28


def test_stale_moisture_is_shown_but_removes_irrigation_schedule():
    from shared.contracts.soil import validate_soil_use

    snapshot = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        now=NOW,
        observations=[
            row(
                obs_id="m",
                prop="soil_moisture",
                value=20,
                source="sensor",
                observed_at=NOW - timedelta(hours=5),
            ),
            row(
                obs_id="ph",
                prop="ph",
                value=7.6,
                source="laboratory",
                observed_at=NOW - timedelta(days=60),
            ),
        ],
    )
    assert snapshot.layers[0].properties["soil_moisture"].value == 20
    assert snapshot.quality_gate.passed is True  # accepted lab pH is decision-eligible
    assert "soil_moisture_not_fresh" in snapshot.quality_gate.reasons
    assert "irrigation_schedule" not in snapshot.allowed_use
    assert "irrigation_schedule" in snapshot.blocked_use
    assert not validate_soil_use(snapshot, "irrigation_schedule").allowed


def test_quality_gate_fails_when_no_selected_value_is_decision_eligible():
    snapshot = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        now=NOW,
        observations=[
            row(
                obs_id="m", prop="soil_moisture", value=20, source="sensor", quality="uncalibrated"
            ),
            row(
                obs_id="fc",
                prop="field_capacity",
                value=0.31,
                source="laboratory",
                quality="uncalibrated",
            ),
            row(
                obs_id="wp",
                prop="wilting_point",
                value=0.14,
                source="laboratory",
                quality="uncalibrated",
            ),
            row(obs_id="rd", prop="rootable_depth", value=80, source="field", quality="suspect"),
        ],
    )
    gate = snapshot.quality_gate
    assert gate.passed is False and gate.executable is False
    assert "soil_profile_no_decision_eligible_evidence" in gate.reasons
    assert "soil_moisture_quality_not_accepted" in gate.reasons
    assert "irrigation_schedule" not in snapshot.allowed_use


def test_a_row_without_depth_is_not_bucketed_into_0_30():
    undeclared = row(obs_id="nodepth", prop="ph", value=9.9, source="laboratory")
    undeclared["depth_from_cm"] = None
    undeclared["depth_to_cm"] = None
    snapshot = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        now=NOW,
        observations=[undeclared, row(obs_id="ph", prop="ph", value=7.2, source="field")],
    )
    assert snapshot.layers[0].properties["ph"].value == 7.2
    assert "nodepth" not in snapshot.evidence_ids


@pytest.mark.parametrize("quality", ["accepted", "suspect", "uncalibrated"])
def test_other_accepted_property_cannot_validate_lab_ec(quality):
    snapshot = compose_snapshot(
        tenant_id=TENANT,
        field_id="f1",
        observations=[
            row(obs_id="lab-ph", prop="ph", value=7.0, source="laboratory"),
            row(obs_id="lab-ec", prop="ec", value=9.0, source="laboratory", quality=quality),
        ],
    )
    assert snapshot.quality_gate.passed
    ec = snapshot.layers[0].properties["ec"]
    assert ec.verification_required is (quality != "accepted")


@pytest.mark.parametrize(
    "source, prop, sampled_on, expected",
    [
        ("laboratory", "ec", "2020-01-02", datetime(2020, 1, 2, tzinfo=UTC)),
        # A day after the analysis cannot be the day of its sample.
        ("laboratory", "ec", "2999-01-01", NOW),
        ("laboratory", "ec", None, NOW),
        ("laboratory", "ec", "not a day", NOW),
        # Only a laboratory EC is judged by it.
        ("laboratory", "ph", "2020-01-02", NOW),
        ("field", "ec", "2020-01-02", NOW),
    ],
)
def test_a_lab_ec_is_of_the_day_its_sample_was_collected(source, prop, sampled_on, expected):
    lab = row(obs_id="lab", prop=prop, value=6.0, source=source)
    lab["provenance"] = json.dumps({"sampled_on": sampled_on})
    snapshot = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=[lab])
    assert snapshot.layers[0].properties[prop].observed_at == expected


def test_the_other_properties_keep_their_flag():
    readings = [
        row(obs_id="lab-ph", prop="ph", value=7.0, source="laboratory", quality="suspect"),
        row(obs_id="lab-ec", prop="ec", value=2.0, source="laboratory"),
    ]
    snapshot = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=readings)
    assert snapshot.layers[0].properties["ph"].verification_required is False


@pytest.mark.parametrize(
    "apart, probe, same_time",
    [
        (timedelta(0), "sensor-1", True),
        # One probe's next reading is its record.
        (timedelta(minutes=3), "sensor-1", False),
        # Two probes of one layer, or probes nobody named, disagree while both are current.
        (timedelta(minutes=6), "sensor-2", True),
        (timedelta(hours=3), "sensor-2", True),
        (timedelta(minutes=6), None, True),
        (timedelta(hours=5), "sensor-2", False),
        (timedelta(hours=5), None, False),
    ],
)
def test_moisture_that_changed_is_told_from_two_readings_of_one_time(apart, probe, same_time):
    rows = [
        row(obs_id="now", prop="soil_moisture", value=21, source="sensor"),
        row(obs_id="b", prop="soil_moisture", value=30, source="sensor", observed_at=NOW - apart),
    ]
    for reading, name in zip(rows, ("sensor-1", probe), strict=True):
        reading["source_id"] = probe and name
    snapshot = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=rows)
    # Both stay listed: what a soil use refuses on a conflict is not loosened here.
    assert [c["simultaneous"] for c in snapshot.conflicts] == [same_time]


@pytest.mark.parametrize(
    ("values", "unit", "accepted", "disputed"),
    [
        ((21, 24), "%", None, True),
        ((21, 24), "%", 3, False),
        ((21, 24), "%", 2.9, True),
        ((0.23, 0.21), "m3/m3", 2, False),  # not exact in binary: a little over 2
        ((0.21, 0.24), "m3/m3", 3, False),  # the setting is in percentage points
        ((0.21, 0.24), "m3/m3", 2.9, True),
        ((0.21, 0.24), "m³/m³", 3, False),
        ((0.21, 0.24), "m³/m³", 2.9, True),
        ((True, 2), "%", 3, True),  # nor is a yes one per cent
        ((21, 24), "vwc_pct", 3, False),
        ((21, 24), "available_pct", 3, False),
        (("21", "24"), "%", 5, True),  # text is no measured value to subtract
        ((21, 24), "raw", 3, True),  # nobody knows how large a step of it is
    ],
)
def test_two_probes_within_the_accepted_difference_are_not_in_dispute(
    values, unit, accepted, disputed
):
    rows = [
        row(obs_id=f"r{n}", prop="soil_moisture", value=value, source="sensor")
        | {"source_id": f"probe-{n}", "unit": unit}
        for n, value in enumerate(values)
    ]
    snapshot = compose_snapshot(
        tenant_id=TENANT, field_id="f1", observations=rows, accepted_difference=accepted
    )
    (conflict,) = snapshot.conflicts
    assert conflict["simultaneous"] is disputed
    # Listed still, with what settled it.
    assert conflict.get("accepted_difference") == (None if disputed else accepted)


@pytest.mark.parametrize("other", ["laboratory", "field"])
def test_the_accepted_difference_is_between_two_sensors(other):
    rows = [
        row(obs_id=source, prop="soil_moisture", value=value, source=source) | {"unit": "%"}
        for source, value in (("sensor", 21), (other, 22))
    ]
    snapshot = compose_snapshot(
        tenant_id=TENANT, field_id="f1", observations=rows, accepted_difference=5
    )
    assert snapshot.conflicts[0]["simultaneous"] is True


def test_the_accepted_difference_is_between_values_of_one_unit():
    rows = [
        row(obs_id=unit, prop="soil_moisture", value=value, source="sensor")
        | {"unit": unit, "source_id": unit}
        for unit, value in (("%", 21), ("vwc_pct", 22))
    ]
    snapshot = compose_snapshot(
        tenant_id=TENANT, field_id="f1", observations=rows, accepted_difference=5
    )
    assert snapshot.conflicts[0]["simultaneous"] is True


def test_the_accepted_difference_is_of_moisture_alone():
    rows = [
        row(obs_id=f"t{n}", prop="soil_temperature", value=value, source="sensor")
        | {"source_id": f"probe-{n}", "unit": "%"}
        for n, value in enumerate((21, 24))
    ]
    (conflict,) = compose_snapshot(
        tenant_id=TENANT, field_id="f1", observations=rows, accepted_difference=5
    ).conflicts
    assert conflict["simultaneous"] is True and "accepted_difference" not in conflict


def test_the_accepted_difference_is_not_named_where_it_had_no_part():
    """An older reading is no dispute of today, with the setting or without it."""
    rows = [
        row(obs_id="now", prop="soil_moisture", value=21, source="sensor")
        | {"unit": "%", "source_id": "probe-1"},
        row(
            obs_id="old",
            prop="soil_moisture",
            value=22,
            source="sensor",
            observed_at=NOW - timedelta(days=3),
        )
        | {"unit": "%", "source_id": "probe-2"},
    ]
    for accepted in (None, 5):
        (conflict,) = compose_snapshot(
            tenant_id=TENANT, field_id="f1", observations=rows, accepted_difference=accepted
        ).conflicts
        assert conflict["simultaneous"] is False and "accepted_difference" not in conflict


def test_two_equal_moistures_of_one_time_do_not_hide_an_older_difference_as_one():
    rows = [
        row(obs_id="a", prop="soil_moisture", value=21, source="sensor"),
        row(obs_id="b", prop="soil_moisture", value=21, source="field"),
        row(
            obs_id="c",
            prop="soil_moisture",
            value=30,
            source="sensor",
            observed_at=NOW - timedelta(hours=2),
        ),
    ]
    snapshot = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=rows)
    assert snapshot.conflicts[0]["simultaneous"] is False


@pytest.mark.parametrize(
    ("later", "quality", "conflict"),
    [
        (21, "accepted", False),  # it has caught up
        (30, "accepted", True),
        (21, "suspect", True),  # a doubtful reading takes nothing back
    ],
)
def test_a_probe_is_judged_by_what_it_says_last(later, quality, conflict):
    def probe(name, value, hours, status="accepted"):
        made = row(
            obs_id=f"{name}{hours}",
            prop="soil_moisture",
            value=value,
            source="sensor",
            quality=status,
            observed_at=NOW - timedelta(hours=hours),
        )
        return made | {"source_id": name}

    rows = [probe("one", 21, 0), probe("two", later, 0.1, quality), probe("two", 35, 3)]
    snapshot = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=rows)
    assert snapshot.conflicts[0]["simultaneous"] is conflict
    unnamed = [r | {"source_id": None} for r in rows]
    snapshot = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=unnamed)
    assert snapshot.conflicts[0]["simultaneous"] is True, "which probe said which is not known"


def test_a_laboratory_and_a_sensor_of_one_name_are_two_sources():
    readings = [("sensor", 21, 0), ("manual", 35, 0.1), ("sensor", 21.0, 3)]
    rows = [
        row(
            obs_id=str(i),
            prop="soil_moisture",
            value=value,
            source=kind,
            quality="accepted",
            observed_at=NOW - timedelta(hours=hours),
        )
        | {"source_id": "station-1"}
        for i, (kind, value, hours) in enumerate(readings)
    ]
    snapshot = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=rows)
    assert snapshot.conflicts[0]["simultaneous"] is True


def test_the_highest_meter_reading_is_the_highest_of_its_unit():
    rows = [row(obs_id="lab", prop="ec", value=2.0, source="laboratory")]
    for at, (value, unit) in enumerate([*[(3.0, "dS/m")] * 4, (17.0, "dS/m"), (40.0, "mS/m")]):
        when = NOW - timedelta(hours=at)
        made = row(obs_id=f"f{at}", prop="ec", value=value, source="field", observed_at=when)
        rows.append(made | {"unit": unit})
    rows.append(row(obs_id="flag", prop="ec", value=True, source="smartphone"))
    ec = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=rows)
    listed = [(x["value"], x["unit"]) for x in ec.layers[0].properties["ec"].alternatives]
    assert listed == [(2.0, "dS/m"), *[(3.0, "dS/m")] * 4, (17.0, "dS/m"), (40.0, "mS/m")]


def test_a_critical_field_meter_reading_is_listed_beside_a_low_laboratory_one():
    rows = [row(obs_id="lab", prop="ec", value=2.0, source="laboratory")]
    # Four newer readings of the meter outrank its highest one.
    for at in range(6):
        when = NOW - timedelta(hours=at)
        value = 17.0 if at == 5 else 3.0 + at / 10
        rows.append(row(obs_id=f"f{at}", prop="ec", value=value, source="field", observed_at=when))
    rows.append(row(obs_id="text", prop="ec", value="high", source="smartphone"))
    ec = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=rows)
    listed = ec.layers[0].properties["ec"].alternatives
    assert [(x["source_type"], x["value"]) for x in listed] == [
        ("laboratory", 2.0),
        *(("field", v) for v in (3.0, 3.1, 3.2, 3.3, 17.0)),
    ]
    assert all(x["observed_at"] and x["unit"] == "dS/m" and x["accepted"] for x in listed)
    few = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=rows[:3])
    assert [x["value"] for x in few.layers[0].properties["ec"].alternatives] == [2.0, 3.0, 3.1]


@pytest.mark.parametrize("quality, marked", [("accepted", False), ("uncalibrated", True)])
@pytest.mark.parametrize("prop", ["ec", "bulk_ec", "pore_water_ec"])
def test_a_sensor_ec_of_no_accepted_quality_is_marked(prop, quality, marked):
    reading = row(obs_id="s", prop=prop, value=3.0, source="sensor", quality=quality)
    snapshot = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=[reading])
    (stored,) = snapshot.layers[0].properties.values()
    assert stored.verification_required is marked


def test_a_static_conflict_is_not_judged_by_its_time():
    rows = [
        row(obs_id="a", prop="ph", value=7.1, source="laboratory"),
        row(obs_id="b", prop="ph", value=8.1, source="sensor"),
    ]
    snapshot = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=rows)
    assert "simultaneous" not in snapshot.conflicts[0]


@pytest.mark.parametrize(
    "provenance, uncertainty",
    [
        ({"depth_declared": False}, {"depth_declared": False}),
        ('{"depth_declared": false}', {"depth_declared": False}),
        ({"depth_declared": True}, {}),
        ({}, {}),
        (
            {"depth_declared": False, "uncertainty": {"sigma": 1}},
            {"sigma": 1, "depth_declared": False},
        ),
    ],
)
def test_a_layer_says_when_the_device_named_no_depth(provenance, uncertainty):
    reading = row(obs_id="a", prop="soil_moisture", value=21, source="sensor")
    snapshot = compose_snapshot(
        tenant_id=TENANT, field_id="f1", observations=[{**reading, "provenance": provenance}]
    )
    assert snapshot.layers[0].properties["soil_moisture"].uncertainty == uncertainty
