"""Probe replay through real device handlers, soil persistence and reconciliation.

The service boundary is in-process. All relations are connection-local TEMP tables.
"""

import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
DSN = os.getenv("TEST_DATABASE_URL") or os.getenv("TEST_DB_DSN")
pytestmark = [pytest.mark.integration, pytest.mark.skipif(not DSN, reason="requires PostgreSQL")]


def _temp_table(filename, name):
    source = (ROOT / "migrations" / filename).read_text(encoding="utf-8")
    ddl = source.split(f"CREATE TABLE IF NOT EXISTS {name} (", 1)[1].split(";", 1)[0]
    return f"CREATE TEMP TABLE {name} ({ddl};"


@pytest.mark.asyncio
async def test_device_to_soil_replay(monkeypatch):
    asyncpg = pytest.importorskip("asyncpg")
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    monkeypatch.syspath_prepend(str(ROOT / "services/soil-service"))
    from api import soil_evidence_bridge as bridge
    from api.routers import devices
    from soil_store import persist_observation_in_transaction

    from scripts.soil import reconcile_historical as historical
    from shared.contracts.soil import SoilObservation

    live = None

    async def session():
        nonlocal live
        if live is None:
            live = await asyncpg.connect(DSN, statement_cache_size=0)
        return live

    conn = await session()
    try:
        # Even if the target has production tables, never resolve them.
        await conn.execute("SET search_path = pg_temp, pg_catalog")
        await conn.execute("CREATE TEMP TABLE fields(field_id varchar(50) PRIMARY KEY)")
        for filename, table in (
            ("v24_iot_devices.sql", "iot_devices"),
            ("v24_iot_devices.sql", "device_telemetry"),
            ("v155_soil_observations_profiles.sql", "soil_observations"),
            ("v157_soil_projection_jobs_reconciliation.sql", "soil_profile_projection_jobs"),
            (
                "v159_soil_observation_supersession_current_pointer.sql",
                "soil_observation_supersessions",
            ),
        ):
            await conn.execute(_temp_table(filename, table))
        await conn.execute("""CREATE UNIQUE INDEX jobs_active ON soil_profile_projection_jobs
            (tenant_id,field_id) WHERE status IN ('pending','running','retry')""")
        up, down = (
            (ROOT / f"migrations/v337_device_measurement_identity{kind}.sql").read_text(
                encoding="utf-8"
            )
            for kind in ("", ".down")
        )
        columns = (
            "SELECT array_agg(attname::text ORDER BY attname) FROM pg_attribute WHERE attnum > 0"
            " AND NOT attisdropped AND attrelid = 'device_telemetry'::regclass"
        )
        before = await conn.fetchval(columns)
        for script in (up, up, down, down):
            await conn.execute(script)
        assert await conn.fetchval(columns) == before
        await conn.execute(up)
        tenant = str(uuid.uuid4())
        user = SimpleNamespace(tenant_id=tenant, farm_scope_loaded=False)
        await conn.execute("INSERT INTO fields VALUES ('wheat'), ('next')")
        await conn.execute(
            """INSERT INTO iot_devices(device_id,tenant_id,name,type,field_id)
            VALUES ('probe',$1::uuid,'test','soil_moisture','wheat')""",
            tenant,
        )

        @asynccontextmanager
        async def connection(_user):
            db = await session()
            async with db.transaction():
                yield db

        # The field of a reading alone is evidence too.
        await conn.execute(
            """INSERT INTO device_telemetry(tenant_id,device_id,sensor_type,value,field_id)
            VALUES ($1::uuid,'probe','soil_moisture',1,'wheat')""",
            tenant,
        )
        with pytest.raises(asyncpg.RaiseError, match="Cannot remove recorded measurement"):
            await conn.execute(down)
        await conn.execute("DELETE FROM device_telemetry")

        # Keep this v337 replay strictly connection-local. Exercise the v346
        # receipt/identity body against the original temporary tables, without
        # granting any roles. Real RLS is tested in test_device_owner_live_pg.
        sql = (ROOT / "migrations/v346_device_owner_commands.sql").read_text(encoding="utf-8")
        receipt_sql = sql[
            sql.index("    SELECT field_id INTO current_field") : sql.index("END\n$body$;")
        ]
        receipt_sql = receipt_sql.replace("public.", "pg_temp.")
        await conn.execute(
            """
            CREATE FUNCTION pg_temp.sc_field_writable(text) RETURNS boolean
                LANGUAGE sql AS 'SELECT true';
            CREATE FUNCTION pg_temp.test_receipt(t uuid, kind text, p jsonb) RETURNS jsonb
            LANGUAGE plpgsql AS $body$
            DECLARE
            """
            + sql.split("$body$\nDECLARE", 1)[1].split("BEGIN", 1)[0]
            + "BEGIN\n"
            + receipt_sql
            + "END\n$body$;"
        )

        async def temp_command(db, tenant_id, action, device, body):
            assert action == "reading"
            return json.loads(
                await db.fetchval(
                    "SELECT pg_temp.test_receipt($1,$2,$3)",
                    tenant_id,
                    action,
                    json.dumps(dict(body, device_id=device)),
                )
            )

        monkeypatch.setattr(devices, "device_command", temp_command)
        forwarded = []

        async def forward(**kwargs):
            forwarded.append(kwargs)
            obs = SoilObservation.model_validate(bridge.build_observation(**kwargs))
            async with conn.transaction():
                inserted = await persist_observation_in_transaction(conn, obs)
            return {"reached": True, "inserted": inserted}

        monkeypatch.setattr(devices, "tenant_connection", connection)
        monkeypatch.setattr(bridge, "forward_observation", forward)
        recent = datetime.now(UTC) - timedelta(minutes=2)
        old = recent - timedelta(days=1)
        payload = dict(
            sensor_type="soil_moisture",
            value=22,
            unit="%",
            channel_id="a",
            calibration_id="declared",
            recorded_at=recent.isoformat(),
            depth_from_cm=0,
            depth_to_cm=20,
        )

        async def send(**overrides):
            req = devices.TelemetryRequest(**(payload | overrides))
            return await devices.ingest_telemetry("probe", req, user)

        assert (await send())["agronomic_path"]["inserted"]
        assert (await send(depth_from_cm=20, depth_to_cm=40))["agronomic_path"]["inserted"]
        assert (await send(channel_id="b"))["agronomic_path"]["inserted"]
        heartbeat = await conn.fetchval("SELECT last_seen_at FROM iot_devices")
        assert (await send(recorded_at=old.isoformat()))["agronomic_path"]["inserted"]
        assert (await send(recorded_at=old.isoformat()))["duplicate"]
        assert (await send())["duplicate"]
        assert heartbeat == await conn.fetchval("SELECT last_seen_at FROM iot_devices")
        # Another value of the same probe, depth and instant (a device of two probes that names no
        # channel): kept once, marked, and never a second observation of the first one's instant.
        changes = ({"value": 44}, {"unit": "fraction"}, {"calibration_id": "changed"})
        for changed in changes:
            for repeated in (False, True):
                out = await send(**changed)
                assert out["measurement_conflict"] and out.get("duplicate", False) is repeated
                assert out["agronomic_path"] == {
                    "reached": False,
                    "reason": "measurement_identity_conflict",
                }
        stored = await conn.fetch(
            "SELECT value, unit, calibration_id FROM device_telemetry"
            " WHERE measurement_key LIKE 'dup_%' ORDER BY telemetry_id"
        )
        assert [tuple(r) for r in stored] == [
            (44, "%", "declared"),
            (22, "fraction", "declared"),
            (22, "%", "changed"),
        ]
        stats, row = historical.Stats(), None
        for row in await conn.fetch(historical._TELEMETRY_COLUMNS + " WHERE t.value = 44"):
            assert await historical._process_telemetry_row(conn, tenant, row, stats, set()) is None
        assert row is not None and (stats.inserted, stats.conflicts) == (0, 1)
        # The one recorded first stays first, and the others say what they are.
        rows = await devices.list_telemetry("probe", 100, user)
        same = [r for r in rows if r["recorded_at"] == recent.isoformat()]
        assert [r["measurement_conflict"] for r in same] == [False] * 3 + [True] * 3
        assert same[-1]["value"] == 44 and not rows[-1]["measurement_conflict"]
        # A reading from before the keys is no conflict either.
        await conn.execute(
            "INSERT INTO device_telemetry (tenant_id, device_id, sensor_type, value, recorded_at)"
            " VALUES ($1, 'probe', 'soil_moisture', 7, $2)",
            tenant,
            recent,
        )
        rows = await devices.list_telemetry("probe", 100, user)
        assert [r["measurement_conflict"] for r in rows[:7]] == [False] * 4 + [True] * 3
        await conn.execute("DELETE FROM device_telemetry WHERE measurement_key IS NULL")
        await conn.execute("DELETE FROM device_telemetry WHERE measurement_key LIKE 'dup_%'")
        rows = await devices.list_telemetry("probe", 100, user)
        assert len(rows) == 4
        assert {(r["depth_from_cm"], r["depth_to_cm"]) for r in rows} == {(0, 20), (20, 40)}
        assert rows[-1]["recorded_at"] == old.isoformat()
        assert rows[0]["recorded_at"] == recent.isoformat()
        assert all(r["received_at"] and r["recorded_at_declared"] for r in rows)
        assert all(r["unit"] == "%" and r["calibration_id"] == "declared" for r in rows)
        assert (await send(recorded_at=None, message_id="one"))["agronomic_path"]["inserted"]
        assert (await send(recorded_at=None, message_id="one"))["duplicate"]
        assert await conn.fetchval("SELECT count(*) FROM device_telemetry") == 5
        assert await conn.fetchval("SELECT count(*) FROM soil_observations") == 5
        assert (
            await conn.fetchval("""SELECT count(*) FROM soil_observations s
            JOIN device_telemetry t ON s.idempotency_key=t.measurement_key
            AND s.depth_from_cm=t.depth_from_cm AND s.depth_to_cm=t.depth_to_cm
            AND s.observed_at=t.recorded_at AND s.provenance->>'channel_id'=t.channel_id
            AND (s.provenance->>'telemetry_received_at')::timestamptz=t.received_at
            AND s.quality_status='uncalibrated'""")
            == 5
        )

        # A reading the soil record replaced stays in the log and says so, whichever way its key was
        # made; the others, of another depth, channel, time or tenant, do not.
        def correction(owner, reading):
            body = bridge.build_observation(
                tenant_id=owner,
                field_id="wheat",
                device_id="probe",
                property_name="soil_moisture",
                value=30,
                unit="%",
                observed_at=reading["recorded_at"],
                depth_from_cm=0,
                depth_to_cm=20,
            ) | {"source_type": "field", "idempotency_key": f"correction-{uuid.uuid4()}"}
            if owner == tenant:
                body["supersedes_observation_id"] = reading["observation_id"]
            return SoilObservation.model_validate(body)

        timed, received = [
            await conn.fetchrow(
                "SELECT s.observation_id, t.telemetry_id, t.recorded_at FROM soil_observations s"
                " JOIN device_telemetry t ON t.measurement_key = s.idempotency_key"
                " WHERE t.channel_id = 'a' AND t.depth_from_cm = 0 AND t.recorded_at_declared"
                f" IS {declared} ORDER BY t.recorded_at DESC LIMIT 1"
            )
            for declared in ("TRUE", "NOT TRUE")
        ]

        async def told():
            rows = await devices.list_telemetry("probe", 100, user)
            assert len(rows) == 5
            return {
                (r["recorded_at"], r["depth_from_cm"], r["channel_id"]): r["measurement_superseded"]
                for r in rows
            }

        nothing = await told()
        assert len(nothing) == 5 and set(nothing.values()) == {False}
        # The same key in another tenant's record, replaced there: the query asks for the tenant
        # itself, as no row security stands behind it on these tables.
        step = conn.transaction()
        await step.start()
        stranger = str(uuid.uuid4())
        old, new = (correction(stranger, timed) for _ in range(2))
        for observation in (old, new):
            await persist_observation_in_transaction(conn, observation)
        shared = await conn.execute(
            "UPDATE soil_observations o SET idempotency_key = t.measurement_key"
            " FROM device_telemetry t WHERE t.telemetry_id = $2 AND o.observation_id = $1",
            old.observation_id,
            timed["telemetry_id"],
        )
        assert shared == "UPDATE 1"
        await conn.execute(
            "INSERT INTO soil_observation_supersessions"
            "(tenant_id, superseded_observation_id, replacement_observation_id)"
            " VALUES ($1::uuid, $2, $3)",
            stranger,
            old.observation_id,
            new.observation_id,
        )
        assert await told() == nothing
        await step.rollback()
        for owner, reading, keyless in (
            (str(uuid.uuid4()), timed, False),
            (tenant, timed, False),
            (tenant, received, False),
            (tenant, timed, True),  # stored before the log kept keys: not known, never a guess
        ):
            step = conn.transaction()
            await step.start()
            new = correction(owner, reading)
            await persist_observation_in_transaction(conn, new)
            if owner != tenant:
                await conn.execute(
                    "INSERT INTO soil_observation_supersessions"
                    "(tenant_id, superseded_observation_id, replacement_observation_id)"
                    " VALUES ($1::uuid, $2, $3)",
                    owner,
                    reading["observation_id"],
                    new.observation_id,
                )
            if keyless:
                await conn.execute(
                    "UPDATE device_telemetry SET measurement_key = NULL WHERE telemetry_id = $1",
                    reading["telemetry_id"],
                )
            answer = None if keyless else owner == tenant
            place = (reading["recorded_at"].isoformat(), 0, "a")
            assert await told() == nothing | {place: answer}, (owner == tenant, keyless)
            await step.rollback()

        stats = historical.Stats()
        for row in await conn.fetch(historical._TELEMETRY_COLUMNS):
            assert await historical._process_telemetry_row(conn, tenant, row, stats, set()) is None
        assert stats.inserted == 0
        for sensor in ("device_temperature", "pore_water_ec", "ec"):
            assert "agronomic_path" not in await send(sensor_type=sensor)
        assert await conn.fetchval("SELECT count(*) FROM soil_observations") == 5

        # S2 is now a separate agronomic path. Soil acceptance is independent of S1.
        temperature = await send(sensor_type="soil_temperature", unit="degC")
        assert temperature["agronomic_path"]["inserted"]
        assert forwarded[-1]["property_name"] == "soil_temperature"

        # A repeat without a time of its own keeps the first receipt.
        first = await conn.fetchrow("SELECT * FROM device_telemetry WHERE message_id='one'")
        assert (await send(recorded_at=None, message_id="one"))["duplicate"]
        again = await conn.fetchrow("SELECT * FROM device_telemetry WHERE message_id='one'")
        assert first == again and forwarded[-1]["observed_at"] == first["recorded_at"]
        assert forwarded[-1]["telemetry_received_at"] == first["received_at"]

        # The device moves: a repeat of an old reading still belongs to the field it was taken on.
        await conn.execute("UPDATE iot_devices SET field_id='next'")
        assert (await send())["duplicate"] and forwarded[-1]["field_id"] == "wheat"
        await send(recorded_at=(recent + timedelta(seconds=1)).isoformat())
        assert forwarded[-1]["field_id"] == "next"
        by_field = {}
        for row in await conn.fetch(historical._TELEMETRY_COLUMNS):
            by_field.setdefault(row["field_id"], []).append(row)
        assert len(by_field["next"]) == 1, (
            "the backfill reads the field of the reading, not today's"
        )

        # Read before the device was linked: the first repeat after that gives it its field.
        await conn.execute("UPDATE iot_devices SET field_id=NULL")
        early = (recent + timedelta(seconds=2)).isoformat()
        assert not (await send(recorded_at=early))["agronomic_path"]["reached"]
        await conn.execute("UPDATE iot_devices SET field_id='next'")
        out = await send(recorded_at=early)
        assert out["duplicate"] and out["agronomic_path"]["inserted"]
        assert forwarded[-1]["field_id"] == "next"

        # A clock ahead is told by the first receipt, also when the reading comes again.
        ahead = (datetime.now(UTC) + timedelta(seconds=45)).isoformat()
        skew = (await send(recorded_at=ahead))["device_clock_skew_s"]
        again = await send(recorded_at=ahead)
        assert again["duplicate"] and again["device_clock_skew_s"] == skew > 30

        # Recorded evidence is not rolled back.
        with pytest.raises(asyncpg.RaiseError, match="Cannot remove recorded measurement"):
            await conn.execute(down)
        assert await conn.fetchval("SELECT count(measurement_key) FROM device_telemetry") > 5
    finally:
        await conn.close()


def test_depths_are_kept_to_a_tenth_of_a_millimetre(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    from api.device_models import TelemetryRequest
    from pydantic import ValidationError

    def depths(top, end):
        req = TelemetryRequest(
            sensor_type="soil_moisture", value=1, unit="%", depth_from_cm=top, depth_to_cm=end
        )
        return req.depth_from_cm, req.depth_to_cm

    assert depths(15.239999771, 30.479999542) == (15.24, 30.48)
    assert depths(0, 999_999.99) == (0, 999_999.99)
    assert [str(d) for d in depths(-0.0, 20)] == ["0.0", "20.0"], "one depth has one name"
    for bad in ((20, 20.001), (30, 20), (0, 999_999.999), (0, float("nan"))):
        with pytest.raises(ValidationError):
            depths(*bad)


def test_a_message_cannot_pose_as_a_depth_or_a_channel(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    from api.soil_evidence_bridge import idempotency_key

    def key(message_id, **more):
        return idempotency_key(
            device_id="d",
            property_name="soil_moisture",
            observed_at=datetime(2026, 1, 1, tzinfo=UTC),
            message_id=message_id,
            **more,
        )

    assert key("m|channel=a") != key("m", channel_id="a")
    assert key("m%7Cchannel=a") != key("m|channel=a")
