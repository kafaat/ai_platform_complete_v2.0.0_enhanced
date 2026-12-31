"""Field-extension readings: pure boundary checks and opt-in PG owner-table projections."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from api import canonical_as_applied_irrigation as aa
from api.irrigation_closed_loop_runtime import actuator_controller_uuid
from api.task_irrigation_observations import Observation, resolve_observation
from pydantic import TypeAdapter, ValidationError

_TENANT = "00000000-0000-0000-0000-0000000000a1"
_NOW = datetime(2026, 9, 15, 23, tzinfo=UTC)
_SCOPE = dict(tenant_id=_TENANT, field_id="f1", season_id="s1", now=_NOW)
_RUN = "11111111-0000-1111-0000-000000000012"
_SENSOR = dict(kind="sensor_coverage", device_id="probe", lat=15.0, lon=44.0001)
_FLOW = dict(kind="flow_meter", run_id=_RUN)
_SOIL = dict(kind="soil_plan", sample_id="sample-1")
_PEST = dict(kind="pest_visit", trap_id="trap", telemetry_id=7, pin_id="pin-1")
_PARSE = TypeAdapter(Observation).validate_python
_RING = [[43, 14], [45, 14], [45, 16], [43, 16], [43, 14]]
_HOLE = [[44.0002, 14.9], [44.0003, 14.9], [44.0003, 15.1], [44.0002, 15.1], [44.0002, 14.9]]
_BOUNDARY = {"type": "Polygon", "coordinates": [_RING, _HOLE]}
_SURVEY = dict(
    tenant_id=_TENANT,
    field_id="f1",
    device_id="probe",
    crs="EPSG:4326",
    verified=True,
    lat=15,
    lon=44,
    height_m=1,
    coverage_radius_m=100,
)


@pytest.mark.unit
@pytest.mark.parametrize(
    "body",
    [
        _SENSOR | {"tenant_id": _TENANT},
        _SENSOR | {"lat": True},
        _SENSOR | {"lat": float("nan")},
        _SENSOR | {"lon": 181},
        _SENSOR | {"coverage_radius_m": 50000},
        _SENSOR | {"device_id": " "},
        _FLOW | {"run_id": "non-uuid"},
        _FLOW | {"metered_m3": 22},
        _SOIL | {"quality_status": "approved"},
        _SOIL | {"sample_id": ""},
        _PEST | {"count": 210},
        _PEST | {"telemetry_id": True},
        _PEST | {"pin_id": "\n"},
    ],
)
def test_untrusted_or_invalid_input(body):
    with pytest.raises(ValidationError):
        _PARSE(body)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("lon", "expected"),
    [
        (44.0001, "covered"),
        (44.0, "covered"),
        (44.0005, "disconnected"),
        (43.99, "outside_radius"),
        (44.00025, None),
        (46, None),
    ],
)
async def test_survey_coverage(lon, expected):
    season = dict(farm_timezone="Asia/Aden", crops='["wheat"]', status="active", season_end=None)
    row = dict(
        device_id="probe",
        field_id="f1",
        installation=json.dumps(_SURVEY),
        geometry=json.dumps(_BOUNDARY),
    )
    conn = AsyncMock()
    conn.fetchrow.side_effect = [season, row]

    async def read():
        return await resolve_observation(conn, _PARSE(dict(_SENSOR, lon=lon)), **_SCOPE)

    if not expected:
        with pytest.raises(ValueError, match="not_in_surveyed_field"):
            await read()
        return
    result = await read()
    assert result["status"] == expected
    assert result["covered"] == (expected == "covered")


def meter_evidence(tenant_id, field_id, season_id, now):
    """Use the real meter producer and immutable snapshot format."""
    digest = "d" * 64
    key = dict(
        tenant_id=tenant_id,
        field_id=field_id,
        machine_id=str(uuid4()),
        controller_id=actuator_controller_uuid(tenant_id, "valve"),
        execution_plan_id="ep",
    )
    start, end = now - timedelta(hours=1), now - timedelta(minutes=30)
    plan = aa.build_authorized_irrigation_plan(
        **key,
        season_id=season_id,
        decision_id="dec",
        authorization_id="auth",
        planned_start_at=start,
        planned_end_at=end,
        planned_depth_mm=5.0,
        planned_volume_m3=100.0,
        planned_area_ha=2.0,
        irrigation_capability_digest=digest,
        commissioning_certification_digest=digest,
        decision_content_digest=digest,
        application_profile=aa.PROFILE_FIXED_BLOCK_VALVE,
    )
    receipts = [
        aa.build_execution_receipt(
            **key,
            receipt_id=f"ack{i}",
            state=state,
            sequence_number=i,
            observed_at=at,
            controller_command_digest=digest,
            payload_digest=digest,
        )
        for i, (state, at) in enumerate([("running", start), ("completed", end)], 1)
    ]
    readings = [
        aa.build_as_applied_observation(
            **key,
            observation_type=aa.METER_OBSERVATION_TYPE,
            sequence_number=i,
            observed_at=at,
            value=value,
            unit="m3",
            source_message_id=f"ep|meter|water_meter_total|{i}",
            payload_digest=digest,
        )
        for i, (at, value) in enumerate([(start, 101.0), (end, 193.0)], 1)
    ]
    truth = aa.build_fixed_block_as_applied_truth(
        plan=plan, receipts=receipts, observations=readings, now=now, maximum_flow_lps=90.0
    )
    assert truth.status == "verified"
    return plan, receipts, readings, truth


def _meter_rows(tenant_id, field_id, season_id, now):
    plan, _, _, truth = meter_evidence(tenant_id, field_id, season_id, now)
    run = dict(asdict(plan), id=_RUN, actuator_device_id="valve")
    snapshot = truth.to_dict()
    record = dict(snapshot, snapshot=snapshot, run_id=_RUN, created_at=now.isoformat())
    return run, record


@pytest.mark.unit
@pytest.mark.parametrize("error", [None, "reading", "scope", "reconciliation", "future"])
async def test_only_a_consistent_digest_bound_reconciled_run_is_measured(error):
    run, truth = _meter_rows(_TENANT, "f1", "s1", _NOW)
    if error == "reading":
        truth["snapshot"]["measurement"]["meter"]["end_reading"]["m3"] = 200.0
    if error == "scope":
        run["season_id"] = "misattributed"
    conn = AsyncMock()
    conn.fetchrow.side_effect = [
        dict(
            farm_timezone="Asia/Aden",
            status="active",
            season_end=None,
            crops='["wheat"]',
            sowing_date=_NOW.date(),
        ),
        dict(
            run_row=json.dumps(run),
            truth_row=json.dumps(truth),
            applied_volume_m3=100 if error == "reconciliation" else 92,
        ),
    ]
    scope = dict(_SCOPE, now=_NOW - timedelta(days=1)) if error == "future" else _SCOPE
    if error:
        with pytest.raises(ValueError):
            await resolve_observation(conn, _PARSE(_FLOW), **scope)
    else:
        result = await resolve_observation(conn, _PARSE(_FLOW), **scope)
        assert result["metered_m3"] == 92
        assert result["meter_ref"] == _RUN


@pytest.mark.unit
@pytest.mark.parametrize(
    ("place", "value"),
    [
        (("measurement", "meter", "reliable"), False),
        (("measurement", "meter", "volume_m3"), 91.0),
        (("measurement", "meter", "start_reading", "m3"), 90.0),
        (("measurement", "meter", "end_reading", "at"), "2026-09-16T01:00:00+00:00"),
        (("tenant_id",), "another"),
        (("field_id",), "f2"),
        (("season_id",), "s0"),
        (("volume",), -92.0),
    ],
)
async def test_a_meter_run_that_contradicts_itself_is_refused_even_with_a_valid_digest(
    monkeypatch, place, value
):
    from api import task_irrigation_observations as source

    run, truth = _meter_rows(_TENANT, "f1", "s1", _NOW)
    snapshot, applied = truth["snapshot"], 92
    if place == ("volume",):  # every figure agrees on water that flowed backwards
        meter = snapshot["measurement"]["meter"]
        snapshot["actual_volume_m3"] = meter["volume_m3"] = applied = value
        meter["end_reading"]["m3"] = meter["start_reading"]["m3"] + value
    else:
        at = snapshot
        for key in place[:-1]:
            at = at[key]
        assert at[place[-1]] != value
        at[place[-1]] = value
    monkeypatch.setattr(source, "_as_recorded", lambda *_: True)
    conn = AsyncMock()
    conn.fetchrow.return_value = dict(
        run_row=json.dumps(run), truth_row=json.dumps(truth), applied_volume_m3=applied
    )
    with pytest.raises(ValueError, match="inconsistent_meter_evidence"):
        await source._meter(conn, _PARSE(_FLOW), _TENANT, "f1", "s1", _NOW)


# Project only columns read by the adapter. Every relation is session-local, even
# when the DSN points to a test database with the full platform schema.
_TABLES = """
CREATE TEMP TABLE irrigation_manual_executions(tenant_id uuid, field_id text, season_id text,
                                               state text, started_at timestamptz, stopped_at timestamptz, execution_id uuid);
CREATE TEMP TABLE fields(tenant_id uuid, field_id text, farm_id text, geometry jsonb);
CREATE TEMP TABLE farms(tenant_id uuid, farm_id text, timezone text);
CREATE TEMP TABLE seasons(tenant_id uuid, field_id text, season_id text, status text,
                           sowing_date date, season_end date, crops jsonb);
CREATE TEMP TABLE iot_devices(tenant_id uuid,field_id text,device_id text,type text,metadata jsonb);
CREATE TEMP TABLE device_telemetry(tenant_id uuid,field_id text,device_id text,telemetry_id bigint,
    recorded_at timestamptz,recorded_at_declared boolean,sensor_type text,unit text,value numeric,channel_id text);
CREATE TEMP TABLE scouting_pins(tenant_id uuid,field_id text,pin_id text,created_at timestamptz,
                               crop text,issue_category text,issue_code text);
CREATE TEMP TABLE field_tasks(tenant_id uuid,field_id text,task_id uuid,source_scouting_pin_id text,
                             season_id text,task_type text,status text);
CREATE TEMP TABLE inspection_handoffs(tenant_id uuid,field_id text,task_id uuid,revision int,
                                      action text,evidence_version int,occurred_at timestamptz);
CREATE TEMP TABLE inspection_evidence_versions(tenant_id uuid,field_id text,task_id uuid,version int,
                                      pin_id text,photo_evidence_id uuid,photo_content_sha256 text);
CREATE TEMP TABLE scout_photo_evidence(tenant_id uuid,field_id text,pin_id text,evidence_id uuid,content_sha256 text);
CREATE TEMP TABLE lab_samples(tenant_id uuid,field_id text,sample_id text,kind text,status text,
    sampled_on date,created_at timestamptz,depth_cm_from numeric,depth_cm_to numeric,sampling_origin jsonb);
CREATE TEMP TABLE soil_lab_results(tenant_id uuid,sample_id text,result_id uuid,analyte text,unit text,
    value_json jsonb,method_code text,quality_status text,approved_at timestamptz,observed_at timestamptz,received_at timestamptz);
CREATE TEMP TABLE as_applied_irrigation_runs(id uuid,tenant_id uuid,field_id text,season_id text,
    machine_id uuid,controller_id uuid,actuator_device_id text,decision_id text,authorization_id text,
    execution_plan_id text,planned_start_at timestamptz,planned_end_at timestamptz,planned_depth_mm float8,
    planned_volume_m3 float8,planned_area_ha float8,irrigation_capability_digest text,
    commissioning_certification_digest text,decision_content_digest text,application_profile text,plan_digest text);
CREATE TEMP TABLE canonical_as_applied_irrigation_truths(tenant_id uuid,run_id uuid,
    status text,verification_status text,water_ledger_eligible boolean,actual_start_at timestamptz,
    actual_end_at timestamptz,actual_runtime_minutes float8,limitations jsonb,as_applied_digest text,
    snapshot jsonb,created_at timestamptz);
CREATE TEMP TABLE irrigation_water_ledger_reconciliations(tenant_id uuid,run_id uuid,field_id text,
    season_id text,execution_plan_id text,status text,as_applied_digest text,applied_volume_m3 float8);
CREATE TEMP TABLE as_applied_irrigation_receipts(tenant_id uuid,run_id uuid,receipt_digest char(64));
CREATE TEMP TABLE as_applied_irrigation_observations(tenant_id uuid,run_id uuid,observation_digest char(64));
"""


async def seed_extension_observations(conn, *, tenant_id, field_id, season_id, now):
    await conn.execute(_TABLES)
    await conn.execute("INSERT INTO farms VALUES ($1,'farm','Asia/Aden')", tenant_id)
    await conn.execute(
        "INSERT INTO fields VALUES ($1,$2,'farm',$3)", tenant_id, field_id, json.dumps(_BOUNDARY)
    )
    await conn.execute(
        """INSERT INTO seasons VALUES ($1,$2,$3,'active',$4::date-10,$4::date+10,'["wheat"]')""",
        tenant_id,
        field_id,
        season_id,
        now.date(),
    )
    survey = dict(_SURVEY, tenant_id=tenant_id, field_id=field_id)
    await conn.execute(
        """INSERT INTO iot_devices VALUES ($1,$2,'probe','soil_moisture',$3),
                           ($1,$2,'trap','camera','{}')""",
        tenant_id,
        field_id,
        json.dumps({"installation": survey}),
    )
    await conn.execute(
        """INSERT INTO device_telemetry VALUES ($1,$2,'trap',7,$3::timestamptz-interval '2 hours',
                        true,'pest_count','count',5,'aphid')""",
        tenant_id,
        field_id,
        now,
    )
    await conn.execute(
        """INSERT INTO scouting_pins VALUES ($1,$2,'pin-1',$3::timestamptz-interval '1 hour',
                        'wheat','pest','wheat.aphid')""",
        tenant_id,
        field_id,
        now,
    )
    task = uuid4()
    await conn.execute(
        """INSERT INTO field_tasks VALUES ($1,$2,$3,'pin-1',NULL,'scouting','completed')""",
        tenant_id,
        field_id,
        task,
    )
    await conn.execute(
        """INSERT INTO inspection_evidence_versions VALUES ($1,$2,$3,1,'pin-1',NULL,NULL)""",
        tenant_id,
        field_id,
        task,
    )
    await conn.execute(
        """INSERT INTO inspection_handoffs VALUES ($1,$2,$3,1,'submit',1,$4),($1,$2,$3,2,'approve',1,$4)""",
        tenant_id,
        field_id,
        task,
        now,
    )
    await conn.execute(
        """INSERT INTO lab_samples VALUES ($1,$2,'sample-1','soil','approved',
                        $3::date-2,now(),0,20,'{}')""",
        tenant_id,
        field_id,
        now.date(),
    )
    await conn.execute(
        """INSERT INTO soil_lab_results VALUES ($1,'sample-1',$2,'phosphorus_mg_kg','mg/kg',
                        '5','olsen','approved',$3,$3,$3)""",
        tenant_id,
        uuid4(),
        now - timedelta(days=1),
    )
    run, truth = _meter_rows(tenant_id, field_id, season_id, now)
    await conn.execute(
        """INSERT INTO as_applied_irrigation_runs
                        SELECT * FROM jsonb_populate_record(NULL::as_applied_irrigation_runs,$1::jsonb)""",
        json.dumps(run),
    )
    await conn.execute(
        """INSERT INTO canonical_as_applied_irrigation_truths
                        SELECT * FROM jsonb_populate_record(NULL::canonical_as_applied_irrigation_truths,$1::jsonb)""",
        json.dumps(truth),
    )
    await conn.execute(
        """INSERT INTO irrigation_water_ledger_reconciliations VALUES ($1,$2,$3,$4,'ep','reconciled',$5,92)""",
        tenant_id,
        _RUN,
        field_id,
        season_id,
        truth["as_applied_digest"],
    )
    await conn.executemany(
        "INSERT INTO as_applied_irrigation_receipts VALUES ($1,$2,$3)",
        [(tenant_id, _RUN, d) for d in truth["source_receipt_digests"]],
    )
    await conn.executemany(
        "INSERT INTO as_applied_irrigation_observations VALUES ($1,$2,$3)",
        [(tenant_id, _RUN, d) for d in truth["source_observation_digests"]],
    )
    return {body["kind"]: body.copy() for body in (_FLOW, _SENSOR, _SOIL, _PEST)}


@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get("DOK_TEST_DSN"), reason="requires a PostgreSQL test DSN")
async def test_resolve_observations_live_pg():
    import asyncpg

    conn = await asyncpg.connect(os.environ["DOK_TEST_DSN"])
    scope = dict(_SCOPE, now=datetime.now(UTC))

    async def read(body, **override):
        return await resolve_observation(conn, _PARSE(body), **(scope | override))

    try:
        bodies = await seed_extension_observations(conn, **scope)
        for body in bodies.values():
            result = await read(body)
            assert result["execution_authorized"] is False
            json.dumps(result, allow_nan=False)
            for other in (
                {"tenant_id": str(uuid4())},
                {"field_id": "other"},
                {"season_id": "other"},
            ):
                with pytest.raises(ValueError):
                    await read(body, **other)
        assert (await read(_SENSOR))["covered"] is True
        assert (await read(_FLOW))["metered_m3"] == 92
        assert (await read(_SOIL))["nutrient_plan"]["evidence_ids"].keys() == {"p_ppm"}
        pest = await read(_PEST)
        assert pest["count"] == 5 and pest["diagnosis_code"] == "aphid"
        assert pest["status"] == "reviewed_visit" and not pest["chemical_authorized"]
        await conn.execute(
            "INSERT INTO scout_photo_evidence SELECT tenant_id,field_id,pin_id,$1,'different' FROM scouting_pins",
            uuid4(),
        )
        assert (await read(_PEST))["status"] == "visit_pending"
        await conn.execute("DELETE FROM scout_photo_evidence")
        await conn.execute(
            "INSERT INTO inspection_evidence_versions SELECT tenant_id,field_id,task_id,2,pin_id,NULL,NULL FROM inspection_evidence_versions"
        )
        assert (await read(_PEST))["status"] == "visit_pending"
        await conn.execute("DELETE FROM inspection_evidence_versions WHERE version=2")
        assert (await read(_PEST))["status"] == "reviewed_visit"
        await conn.execute("UPDATE inspection_handoffs SET action='reopen'")
        assert (await read(_PEST))["status"] == "visit_pending"
        for change, body in (
            (
                "UPDATE iot_devices SET metadata=jsonb_set(metadata,'{installation,coverage_radius_m}','false')",
                _SENSOR,
            ),
            ("UPDATE scouting_pins SET issue_code='wheat.rust'", _PEST),
            ("UPDATE soil_lab_results SET method_code='bray'", _SOIL),
            ("UPDATE soil_lab_results SET method_code='olsen',quality_status='superseded'", _SOIL),
            (
                "INSERT INTO as_applied_irrigation_observations SELECT tenant_id,run_id,'late' FROM as_applied_irrigation_observations LIMIT 1",
                _FLOW,
            ),
        ):
            await conn.execute(change)
            with pytest.raises(ValueError):
                await read(body)
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def owners():
    """The owners' rows in a session-local copy, and a reader on them."""
    import asyncpg

    conn = await asyncpg.connect(os.environ["DOK_TEST_DSN"])
    scope = dict(_SCOPE, now=datetime.now(UTC))

    async def read(body, **override):
        return await resolve_observation(conn, _PARSE(body), **(scope | override))

    try:
        await seed_extension_observations(conn, **scope)
        yield conn, read
    finally:
        await conn.close()


_LIVE = pytest.mark.skipif(not os.environ.get("DOK_TEST_DSN"), reason="requires PostgreSQL")
_TRUTH = "UPDATE canonical_as_applied_irrigation_truths SET "
_SETTLED = "UPDATE irrigation_water_ledger_reconciliations SET "
_READING = "UPDATE device_telemetry SET "
_PIN = "UPDATE scouting_pins SET "
_VISIT = "UPDATE field_tasks SET "


@pytest.mark.integration
@_LIVE
@pytest.mark.parametrize(
    "change",
    [
        # The run is not settled in the water ledger, or settled as something else.
        _SETTLED + "status='pending'",
        _SETTLED + "run_id=gen_random_uuid()",
        _SETTLED + "season_id='s0'",
        _SETTLED + "field_id='f2'",
        _SETTLED + "execution_plan_id='another'",
        _SETTLED + "as_applied_digest='another'",
        _SETTLED + "applied_volume_m3=91",
        # The delivered volume was not verified, or not read on a meter.
        _TRUTH + "run_id=gen_random_uuid()",
        _TRUTH + "status='partial'",
        _TRUTH + "verification_status='unverified'",
        _TRUTH + "water_ledger_eligible=false",
        _TRUTH + "snapshot=jsonb_set(snapshot,'{volume_quality}','\"estimated\"')",
        _TRUTH + "snapshot=jsonb_set(snapshot,'{measurement,meter,reliable}','false')",
        _TRUTH + "snapshot=jsonb_set(snapshot,'{actual_volume_m3}','90')",
        # A later correction, or a receipt or reading that came after the verdict.
        """INSERT INTO canonical_as_applied_irrigation_truths
           SELECT tenant_id,run_id,status,verification_status,water_ledger_eligible,actual_start_at,
                  actual_end_at,actual_runtime_minutes,limitations,'corrected',snapshot,
                  created_at+interval '1 minute' FROM canonical_as_applied_irrigation_truths""",
        f"INSERT INTO as_applied_irrigation_receipts VALUES ('{_TENANT}','{_RUN}','late')",
        "DELETE FROM as_applied_irrigation_receipts",
        "DELETE FROM as_applied_irrigation_observations",
        # Another kind of machine, or a run of another season.
        "UPDATE as_applied_irrigation_runs SET application_profile='pivot'",
        "UPDATE as_applied_irrigation_runs SET season_id='s0'",
    ],
)
async def test_water_is_measured_only_by_a_settled_and_verified_meter_run(owners, change):
    conn, read = owners
    assert (await read(_FLOW))["metered_m3"] == 92
    assert not (await conn.execute(change)).endswith(" 0")
    with pytest.raises(ValueError, match="meter_evidence"):
        await read(_FLOW)


@pytest.mark.integration
@_LIVE
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE iot_devices SET type='soil_moisture'",
        _READING + "sensor_type='temperature'",
        _READING + "unit='percent'",
        _READING + "recorded_at_declared=false",
        _READING + "value=-1",
        _READING + "value=4.5",
        # A second reading of the same trap and moment says something else.
        """INSERT INTO device_telemetry SELECT tenant_id,field_id,device_id,8,recorded_at,
           recorded_at_declared,sensor_type,unit,value+1,channel_id FROM device_telemetry""",
        # The trap count is of another insect, or was read after the pin.
        _READING + "channel_id='whitefly'",
        _READING + "channel_id='no-such-insect'",
        _READING + "recorded_at=now()",
        _PIN + "created_at=created_at-interval '2 hours'",
        _PIN + "issue_category='disease'",
        _PIN + "crop='tomato'",
        """WITH moved AS (UPDATE scouting_pins SET field_id='f2')
           UPDATE field_tasks SET field_id='f2'""",
        _VISIT + "field_id='f2'",
        _VISIT + "source_scouting_pin_id='another'",
        _PIN + "created_at=now()+interval '1 hour'",
        _VISIT + "task_type='irrigation'",
        _VISIT + "status='cancelled'",
        _VISIT + "season_id='s0'",
        "UPDATE inspection_handoffs SET occurred_at=now()-interval '1 day'",
        "UPDATE inspection_handoffs SET occurred_at=now()+interval '1 day'",
    ],
)
async def test_a_pest_count_belongs_to_one_trap_one_insect_and_one_visit(owners, change):
    conn, read = owners
    assert (await read(_PEST))["status"] == "reviewed_visit"
    assert not (await conn.execute(change)).endswith(" 0")
    with pytest.raises(ValueError):
        await read(_PEST)


@pytest.mark.integration
@_LIVE
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE inspection_handoffs SET action='return' WHERE revision=2",
        "UPDATE inspection_handoffs SET action='submit' WHERE revision=2",
        "UPDATE inspection_handoffs SET evidence_version=NULL WHERE revision=2",
        "UPDATE inspection_handoffs SET evidence_version=2 WHERE revision=1",
        "UPDATE inspection_handoffs SET task_id=gen_random_uuid() WHERE revision=2",
        "UPDATE inspection_handoffs SET field_id='f2' WHERE revision=2",
        "UPDATE inspection_handoffs SET task_id=gen_random_uuid() WHERE revision=1",
        "UPDATE inspection_handoffs SET field_id='f2' WHERE revision=1",
        "UPDATE inspection_evidence_versions SET task_id=gen_random_uuid()",
        "UPDATE inspection_evidence_versions SET field_id='f2'",
        "UPDATE inspection_evidence_versions SET pin_id='another'",
        "UPDATE inspection_evidence_versions SET photo_content_sha256='another'",
        "UPDATE inspection_evidence_versions SET photo_evidence_id=gen_random_uuid()",
        _VISIT + "status='in_progress'",
        "DELETE FROM inspection_evidence_versions",
        "DELETE FROM inspection_handoffs",
    ],
)
async def test_a_visit_counts_as_reviewed_only_with_the_approval_of_what_is_there(owners, change):
    conn, read = owners
    assert not (await conn.execute(change)).endswith(" 0")
    seen = await read(_PEST)
    assert seen["status"] == "visit_pending" and seen["visit_evidence_version"] is None


@pytest.mark.integration
@_LIVE
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE soil_lab_results SET approved_at=NULL",
        "UPDATE soil_lab_results SET approved_at=now()+interval '1 day'",
        "UPDATE lab_samples SET status='rejected'",
        "UPDATE seasons SET status='closed'",
        "UPDATE seasons SET status='abandoned'",
        "UPDATE seasons SET season_end=now()::date-2",
        "UPDATE seasons SET crops='[]'",
        "UPDATE seasons SET crops='[\" \"]'",
        "UPDATE farms SET timezone=NULL",
        "UPDATE fields SET farm_id='another'",
        # A newer approved sample replaces the one that was named.
        """WITH newer AS (INSERT INTO lab_samples SELECT tenant_id,field_id,'sample-2',kind,status,
             now()::date-1,created_at,depth_cm_from,depth_cm_to,sampling_origin FROM lab_samples)
           INSERT INTO soil_lab_results SELECT tenant_id,'sample-2',gen_random_uuid(),analyte,unit,
             value_json,method_code,quality_status,approved_at,observed_at,received_at
             FROM soil_lab_results""",
    ],
)
async def test_a_soil_plan_uses_the_current_approved_sample_of_an_open_season(owners, change):
    conn, read = owners
    assert (await read(_SOIL))["status"] == "advisory"
    assert not (await conn.execute(change)).endswith(" 0")
    with pytest.raises(ValueError):
        await read(_SOIL)


@pytest.mark.integration
@_LIVE
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE iot_devices SET type='camera'",
        "UPDATE iot_devices SET field_id='f2'",
        "UPDATE iot_devices SET metadata='{}'",
        "UPDATE iot_devices SET metadata=jsonb_set(metadata,'{installation,verified}','false')",
        "UPDATE iot_devices SET metadata=metadata#-'{installation,coverage_radius_m}'",
        "UPDATE iot_devices SET metadata=jsonb_set(metadata,'{installation,coverage_radius_m}','0')",
        "UPDATE seasons SET status='closed'",
        "UPDATE seasons SET season_end=now()::date-2",
    ],
)
async def test_coverage_needs_a_verified_survey_in_an_open_season(owners, change):
    conn, read = owners
    assert (await read(_SENSOR))["covered"]
    assert not (await conn.execute(change)).endswith(" 0")
    with pytest.raises(ValueError):
        await read(_SENSOR)


@pytest.mark.integration
@_LIVE
@pytest.mark.parametrize("body", [_FLOW, _PEST])
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE seasons SET status='planned'",
        "UPDATE seasons SET sowing_date=NULL",
        "UPDATE seasons SET sowing_date=now()::date+2",
        "UPDATE seasons SET season_end=now()::date-2",
    ],
)
async def test_a_past_reading_falls_inside_its_season(owners, body, change):
    conn, read = owners
    await conn.execute("UPDATE seasons SET status='closed'")
    assert await read(body)  # a finished season still gives its readings
    await conn.execute(change)
    with pytest.raises(ValueError):
        await read(body)


@pytest.mark.integration
@_LIVE
@pytest.mark.parametrize("column", ["field_id", "pin_id"])
async def test_a_photo_of_another_place_does_not_reopen_a_reviewed_visit(owners, column):
    conn, read = owners
    place = {"field_id": "f1", "pin_id": "pin-1"} | {column: "another"}
    await conn.execute(
        "INSERT INTO scout_photo_evidence VALUES ($1,$2,$3,gen_random_uuid(),'different')",
        _TENANT,
        place["field_id"],
        place["pin_id"],
    )
    assert (await read(_PEST))["status"] == "reviewed_visit"


@pytest.mark.integration
@_LIVE
async def test_the_first_night_of_a_season_is_counted_in_the_farms_day():
    import asyncpg

    conn = await asyncpg.connect(os.environ["DOK_TEST_DSN"])
    try:
        await seed_extension_observations(conn, **_SCOPE)
        # The run ended late on the 15th in UTC, already the 16th in Aden.
        await conn.execute("UPDATE seasons SET sowing_date=$1", date(2026, 9, 16))
        assert (await resolve_observation(conn, _PARSE(_FLOW), **_SCOPE))["metered_m3"] == 92
        await conn.execute("UPDATE seasons SET sowing_date=$1", date(2026, 9, 17))
        with pytest.raises(ValueError, match="observation_outside_season"):
            await resolve_observation(conn, _PARSE(_FLOW), **_SCOPE)
    finally:
        await conn.close()


@pytest.mark.integration
@_LIVE
@pytest.mark.parametrize("change", ["farm", "season", "review", "future", "gap", "outside"])
async def test_shared_probe_needs_same_farm_contiguous_surveys_and_target_review(owners, change):
    conn, read = owners
    edge = 44.00005

    def polygon(west, east):
        ring = [[west, 14], [east, 14], [east, 16], [west, 16], [west, 14]]
        return json.dumps({"type": "Polygon", "coordinates": [ring]})

    await conn.execute("UPDATE fields SET geometry=$1", polygon(edge, 45))
    await conn.execute(
        "INSERT INTO fields VALUES ($1,'source','farm',$2)", _TENANT, polygon(43, edge)
    )
    review = dict(
        verified=True,
        reviewed_by="agronomist",
        reviewed_at=(datetime.now(UTC) - timedelta(days=1)).isoformat(),
        season_id="s1",
    )
    survey = dict(_SURVEY, field_id="source", reviewed_targets={"f1": review})

    async def install():
        await conn.execute(
            "UPDATE iot_devices SET field_id='source', metadata=$1 WHERE device_id='probe'",
            json.dumps({"installation": survey}),
        )

    await install()
    result = await read(_SENSOR)
    assert result["covered"] and result["source_field_id"] == "source"
    assert result["scope"] == "target_point" and not result["execution_authorized"]
    if change == "farm":
        survey["verified"] = False
        await install()
        with pytest.raises(ValueError, match="sensor_not_found"):
            await read(_SENSOR)
        survey["verified"] = True
        await conn.execute("UPDATE fields SET farm_id='other' WHERE field_id='source'")
    elif change == "season":
        review["season_id"] = "other"
    elif change == "review":
        review["verified"] = False
    elif change == "future":
        review["reviewed_at"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    elif change == "gap":
        await conn.execute(
            "UPDATE fields SET geometry=$1 WHERE field_id='f1'", polygon(44.00009, 45)
        )
        assert (await read(_SENSOR))["status"] == "disconnected"
        return
    elif change == "outside":
        await conn.execute("UPDATE fields SET geometry=$1 WHERE field_id='f1'", polygon(44.01, 45))
    await install()
    with pytest.raises(ValueError):
        await read(_SENSOR)


@pytest.mark.integration
@_LIVE
@pytest.mark.parametrize("duplicate", [False, True])
async def test_reviewable_seasonal_nitrogen_budget_from_approved_sample(
    owners, duplicate, monkeypatch
):
    _, read = owners
    line = dict(
        nutrient_basis="N",
        supply_reference="agronomist-interpretation/sample-1",
        uptake_kg_per_t=25,
        soil_supply_kg_ha=20,
        fertilizer_grade_pct=40,
        use_efficiency=0.8,
    )
    budget = dict(crop="wheat", target_yield_t_ha=4, lines=[line, line] if duplicate else [line])
    if duplicate:
        with pytest.raises(ValueError, match="duplicate_nutrient_basis"):
            await read(dict(_SOIL, seasonal_budget=budget))
        return
    with pytest.raises(ValueError):
        await read(
            dict(
                _SOIL,
                seasonal_budget=dict(budget, lines=[dict(line, supply_reference="lab\nreceipt")]),
            )
        )
    with pytest.raises(ValueError, match="season_crop_and_lab_evidence_required"):
        await read(dict(_SOIL, seasonal_budget=dict(budget, crop="maize")))
    assert "seasonal_budget" not in await read(_SOIL)
    result = await read(dict(_SOIL, seasonal_budget=budget))
    plan = result["seasonal_plan"]
    assert plan["evidence_ids"] == result["nutrient_plan"]["evidence_ids"]
    assert plan["advisory_only"] and plan["requires_agronomist_review"]
    assert not result["execution_authorized"]
    (balance,) = plan["balances"]
    assert balance["soil_supply_source"] == "agronomist_assumption_not_lab_measurement"
    assert balance["product_kg_ha"] == 250
    stages = balance["uptake_curve"]["stages"]
    assert sum(stage["budget_product_kg_ha"] for stage in stages) == pytest.approx(250)
    # A truncated crop curve must not silently drop part of the seasonal budget.
    monkeypatch.setattr(
        "api.nutrient_4r.nutrient_uptake",
        lambda *args, **kwargs: {"stages": [{"cumulative_fraction": 0.75}]},
    )
    with pytest.raises(ValueError, match="incomplete_uptake_curve"):
        await read(dict(_SOIL, seasonal_budget=budget))


@pytest.mark.integration
@_LIVE
@pytest.mark.parametrize(
    "change",
    [
        "grant_source",
        "grant_target",
        "expiry",
        "withdrawn",
        "repin",
        "boundary",
        "season",
        "reviewer",
        "tenant",
        "duplicate",
        "receipt",
        "pin",
    ],
)
async def test_cross_farm_probe_rechecks_dual_consent_and_current_access(
    owners, monkeypatch, change
):
    import hashlib

    from api.idempotency import request_digest
    from api.task_irrigation_observations import coverage_current
    from core.canonical_schemas import UserRole, UserSchema

    conn, read = owners
    engineer = UserSchema("engineer", _TENANT, UserRole.AGRONOMIST, "engineer")
    reviewer = UserSchema("reviewer", _TENANT, UserRole.MANAGER, "reviewer")
    owner = UserSchema("owner", _TENANT, UserRole.OWNER, "owner")
    now = datetime.now(UTC)
    scope = _TENANT, "f1", "s1"
    await conn.execute("""CREATE TEMP TABLE farm_access_grants(
        tenant_id uuid, farm_id text, user_id text, is_active boolean)""")
    await conn.execute(
        """INSERT INTO farm_access_grants VALUES
        ($1,'farm','engineer',true),($1,'other','engineer',true),
        ($1,'farm','reviewer',true),($1,'other','reviewer',true)""",
        _TENANT,
    )
    local = dict(await read(_SENSOR, user=engineer, now=now), at=now, actor="engineer")
    assert await coverage_current(conn, local, scope, now, reviewer)
    assert not await coverage_current(conn, dict(local, actor="unknown"), scope, now, owner)
    await conn.execute("INSERT INTO farms VALUES ($1,'other','Asia/Aden')", _TENANT)
    await conn.execute(
        "INSERT INTO fields VALUES ($1,'source','other',$2)", _TENANT, json.dumps(_BOUNDARY)
    )
    await conn.execute(
        """INSERT INTO seasons VALUES ($1,'source','origin','active',
        CURRENT_DATE-10,CURRENT_DATE+10,'["wheat"]')""",
        _TENANT,
    )
    review = dict(
        verified=True,
        reviewed_by="surveyor",
        reviewed_at=now.isoformat(),
        season_id="s1",
        share_id="pair",
        sharing_active=True,
    )
    installation = dict(_SURVEY, field_id="source", reviewed_targets={"f1": review})
    await conn.execute(
        "UPDATE iot_devices SET field_id='source', metadata=$1 WHERE device_id='probe'",
        json.dumps(dict(installation=installation)),
    )
    permit = dict(
        share_id="pair",
        tenant_id=_TENANT,
        device_id="probe",
        source_farm_id="other",
        source_field_id="source",
        source_season_id="origin",
        target_farm_id="farm",
        target_field_id="f1",
        target_season_id="s1",
        agronomist_id="engineer",
        source_consent_ref="source-grant",
        target_consent_ref="target-grant",
        valid_from=(now - timedelta(days=1)).isoformat(),
        expires_at=(now + timedelta(days=1)).isoformat(),
        active=True,
        survey_digest=request_digest(
            dict(installation=installation, source=_BOUNDARY, target=_BOUNDARY)
        ),
    )

    def pin(items):
        raw = json.dumps(items)
        monkeypatch.setenv("SAHOOL_EXTENSION_PROBE_SHARES_JSON", raw)
        monkeypatch.setenv(
            "SAHOOL_EXTENSION_PROBE_SHARES_SHA256", hashlib.sha256(raw.encode()).hexdigest()
        )

    pin([permit])
    result = await read(_SENSOR, user=engineer, now=now)
    assert result["covered"] and result["share_id"] == "pair"
    assert "source-grant" not in json.dumps(result)
    event = dict(result, at=now, actor="engineer")
    later = now + timedelta(hours=1)
    pin([permit, dict(permit, share_id="unrelated", target_field_id="elsewhere")])
    assert await coverage_current(conn, event, scope, later, reviewer)
    pin([permit])
    assert not await coverage_current(conn, event, scope, later, None)
    assert not await coverage_current(conn, dict(event, covered=False), scope, later, owner)
    if change in ("grant_source", "grant_target"):
        await conn.execute(
            "UPDATE farm_access_grants SET is_active=false WHERE user_id='engineer' AND farm_id=$1",
            "other" if change == "grant_source" else "farm",
        )
    elif change == "expiry":
        later = now + timedelta(days=1)
    elif change == "withdrawn":
        await conn.execute("""UPDATE iot_devices SET metadata=jsonb_set(metadata,
            '{installation,reviewed_targets,f1,sharing_active}','false') WHERE device_id='probe'""")
    elif change == "repin":
        pin([dict(permit, active=False)])
    elif change == "boundary":
        await conn.execute(
            "UPDATE fields SET geometry=$1 WHERE field_id='f1'",
            json.dumps(dict(_BOUNDARY, crs="EPSG:4326")),
        )
    elif change == "season":
        await conn.execute("UPDATE seasons SET status='closed' WHERE field_id='source'")
        assert await coverage_current(conn, event, scope, later, owner)
        with pytest.raises(ValueError, match="sensor_not_found"):
            await read(_SENSOR, user=engineer, now=later)
        await conn.execute("UPDATE seasons SET sowing_date=CURRENT_DATE+2 WHERE field_id='source'")
    elif change == "reviewer":
        await conn.execute(
            "UPDATE farm_access_grants SET is_active=false WHERE user_id='reviewer' AND farm_id='other'"
        )
        assert not await coverage_current(conn, event, scope, later, reviewer)
        assert await coverage_current(conn, event, scope, later, owner)
        return
    elif change == "tenant":
        pin([dict(permit, tenant_id=str(uuid4()))])
    elif change == "duplicate":
        pin([permit, permit])
    elif change == "receipt":
        pin([dict(permit, target_consent_ref="source-grant")])
    elif change == "pin":
        monkeypatch.setenv("SAHOOL_EXTENSION_PROBE_SHARES_SHA256", "0" * 64)
    assert not await coverage_current(conn, event, scope, later, owner)
    with pytest.raises(ValueError, match="sensor_not_found"):
        await read(_SENSOR, user=engineer, now=later)
