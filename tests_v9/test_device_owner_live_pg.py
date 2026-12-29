"""Run v346 with a transaction-only tenant, no table writes and no physical commands."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from api.routers import devices
from fastapi import HTTPException
from test_owner_commands_live_pg import _caller

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@asynccontextmanager
async def caller(monkeypatch, *, authorized=True):
    async with _caller(authorized=authorized) as (db, _, tenant, _, role):
        await db.execute("RESET SESSION AUTHORIZATION")
        await db.execute(f"GRANT SELECT ON iot_devices,device_telemetry TO {role}")
        await db.execute(f"SET LOCAL SESSION AUTHORIZATION {role}")
        for table in ("iot_devices", "device_telemetry"):
            assert not await db.fetchval(
                "SELECT has_any_column_privilege($1::text,'INSERT,UPDATE')", table
            )

        @asynccontextmanager
        async def connection(user):
            assert user.tenant_id == tenant
            async with db.transaction():
                yield db

        monkeypatch.setattr(devices, "tenant_connection", connection)
        user = SimpleNamespace(tenant_id=tenant, farm_scope_loaded=False)
        yield db, user
        assert await db.fetchval("SELECT current_user") == role


async def register(user):
    result = await devices.register_device(
        devices.DeviceRequest(name="probe", type="other"), None, user
    )
    return result["device_id"]


async def test_receipt_and_heartbeat_from_a_dml_denied_login(monkeypatch):
    async with caller(monkeypatch) as (db, user):
        device = await register(user)

        async def send(observed, value=22):
            req = devices.TelemetryRequest(
                sensor_type="temperature", value=value, recorded_at=observed.isoformat()
            )
            return await devices.ingest_telemetry(device, req, user)

        def online():
            return db.fetchval("SELECT last_seen_at FROM iot_devices WHERE device_id=$1", device)

        at = datetime.now(UTC) - timedelta(seconds=5)
        await send(at - timedelta(hours=1))
        assert await online() is None
        await send(at)
        seen = await online()
        assert seen
        assert (await send(at))["duplicate"]
        assert seen == await online()
        assert (await send(at, 23))["measurement_conflict"]
        repeat = await send(at, 23)
        assert repeat["duplicate"] and repeat["measurement_conflict"]
        assert (
            await db.fetchval("SELECT count(*) FROM device_telemetry WHERE device_id=$1", device)
            == 3
        )


async def test_wrong_field_or_tenant_cannot_submit(monkeypatch):
    async with caller(monkeypatch) as (db, user):
        device = await register(user)
        with pytest.raises(HTTPException) as failure:
            await devices.device_command(
                db, user.tenant_id, "reading", device, {"field_id": "foreign"}
            )
        assert failure.value.status_code == 404
        await db.execute("SELECT set_config('app.tenant_id',$1,true)", str(uuid4()))
        with pytest.raises(HTTPException) as failure:
            await register(user)
        assert failure.value.status_code == 403
        assert not await db.fetchval(
            "SELECT count(*) FROM device_telemetry WHERE device_id=$1", device
        )


async def test_no_command_or_public_access_without_grant(monkeypatch):
    async with caller(monkeypatch, authorized=False) as (db, user):
        assert not await db.fetchval(
            "SELECT has_function_privilege('public.actuator_device_command(uuid,text,jsonb)','execute')"
        )
        with pytest.raises(HTTPException) as failure:
            await register(user)
        assert failure.value.status_code == 403
