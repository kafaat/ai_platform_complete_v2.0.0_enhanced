"""Probe replay through real device handlers, soil persistence and reconciliation.

The service boundary is in-process. All relations are connection-local TEMP tables.
"""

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
    from fastapi import HTTPException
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
        ):
            await conn.execute(_temp_table(filename, table))
        await conn.execute("""CREATE UNIQUE INDEX jobs_active ON soil_profile_projection_jobs
            (tenant_id,field_id) WHERE status IN ('pending','running','retry')""")
        migration = (ROOT / "migrations/v337_device_measurement_identity.sql").read_text(
            encoding="utf-8"
        )
        await conn.execute(migration)
        await conn.execute(migration)
        tenant = str(uuid.uuid4())
        user = SimpleNamespace(tenant_id=tenant, farm_scope_loaded=False)
        await conn.execute("INSERT INTO fields VALUES ('wheat')")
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

        async def forward(**kwargs):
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
        for changed in ({"value": 44}, {"unit": "fraction"}, {"calibration_id": "changed"}):
            with pytest.raises(HTTPException) as exc:
                await send(**changed)
            assert exc.value.status_code == 409
        rows = await devices.list_telemetry("probe", 100, user)
        assert len(rows) == 4
        assert {r["depth_from_cm"] for r in rows} == {0, 20}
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

        stats = historical.Stats()
        for row in await conn.fetch(historical._TELEMETRY_COLUMNS):
            assert await historical._process_telemetry_row(conn, tenant, row, stats, set()) is None
        assert stats.inserted == 0
        for sensor in ("soil_temperature", "pore_water_ec", "ec"):
            assert "agronomic_path" not in await send(sensor_type=sensor)
        assert await conn.fetchval("SELECT count(*) FROM soil_observations") == 5
    finally:
        await conn.close()
