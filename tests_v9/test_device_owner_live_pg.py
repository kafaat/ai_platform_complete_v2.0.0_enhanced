"""Run v346 with a transaction-only tenant, no table writes and no physical commands."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from api import platform_runtime
from api.routers import devices
from fastapi import HTTPException
from live_connection import LiveConnection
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

        monkeypatch.setattr(platform_runtime, "_DB_POOL", LiveConnection(db))
        user = SimpleNamespace(
            tenant_id=tenant, user_id=uuid4(), role="owner", farm_scope_loaded=False
        )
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


@asynccontextmanager
async def assigned_station(monkeypatch):
    async with caller(monkeypatch) as (db, user):
        field_id, farm_id = uuid4().hex, uuid4().hex
        role = await db.fetchval("SELECT current_user")
        await db.execute("RESET SESSION AUTHORIZATION")
        await db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2,$1)",
            farm_id,
            user.tenant_id,
        )
        await db.execute(
            "INSERT INTO fields(field_id,tenant_id,farm_id,area_ha,name) VALUES($1,$2,$3,2,$1)",
            field_id,
            user.tenant_id,
            farm_id,
        )
        await db.execute(f"SET LOCAL SESSION AUTHORIZATION {role}")
        assigned = await devices.register_device(
            devices.DeviceRequest(name="station", type="other", field_id=field_id), None, user
        )
        yield db, user, field_id, assigned["device_id"]


async def test_device_concentrations_use_registered_scope_and_one_owner_key(monkeypatch):
    async with assigned_station(monkeypatch) as (db, user, field_id, device_id):
        now = datetime.now(UTC)
        sample = dict(sensor_type="pm2.5", value=0.5, unit="ug/m3", recorded_at=now.isoformat())

        async def send(device=device_id, **changes):
            req = devices.TelemetryRequest(**{**sample, **changes})
            return await devices.ingest_telemetry(device, req, user)

        with pytest.raises(HTTPException) as unassigned:
            await send(await register(user))
        assert unassigned.value.status_code == 422
        for change in [
            {"unit": None},
            {"unit": "mg/L"},
            {"value": -1},
            {"value": 0.00001},
            {"value": 10**12},
            {"recorded_at": None},
            {"recorded_at": now.replace(tzinfo=None).isoformat()},
        ]:
            with pytest.raises(HTTPException) as rejected:
                await send(**change)
            assert rejected.value.status_code == 422
        assert not await db.fetchval(
            "SELECT count(*) FROM device_telemetry WHERE device_id=$1", device_id
        )
        assert (await send())["concentration"]["observable_id"] == "pm2_5_ug_m3"
        assert (await send(sensor_type="PM2_5", unit="µg/m³"))["duplicate"]
        assert (await send(value=2))["measurement_conflict"]
        oxygen = await send(sensor_type="do_mg_l", unit="mg/l", calibration_id="reported")
        assert oxygen["concentration"] == {
            "observable_id": "dissolved_oxygen_mg_l",
            "unit": "mg/L",
            "source": "device_telemetry",
            "calibration": "declared_unverified",
            "decision_eligible": False,
        }
        rows = await db.fetch(
            "SELECT sensor_type,unit,field_id FROM device_telemetry WHERE device_id=$1",
            device_id,
        )
        assert len(rows) == 3
        assert {tuple(row) for row in rows} == {
            ("pm2_5", "µg/m³", field_id),
            ("dissolved_oxygen", "mg/L", field_id),
        }


async def test_hydraulic_receipts_keep_the_outlet_datum_and_reference_without_control(monkeypatch):
    async with assigned_station(monkeypatch) as (db, user, field_id, device):
        sample = dict(
            sensor_type="channel_level",
            channel_id="outlet-1",
            calibration_id="datum-7",
            unit="cm",
            value=-12.5,
            recorded_at=datetime.now(UTC).isoformat(),
        )

        async def send(**changes):
            req = devices.TelemetryRequest(**{**sample, **changes})
            return await devices.ingest_telemetry(device, req, user)

        for change in (
            {"unit": "Mm"},
            {"unit": None},
            {"recorded_at": None},
            {"channel_id": None},
            {"unit": "mm", "value": 0.01},
            {"calibration_id": "  "},
            {"depth_from_cm": 0, "depth_to_cm": 10},
            {"sensor_type": "gate_position", "unit": "%", "value": 101},
            {"sensor_type": "gate_position", "unit": "%", "value": -1},
            {"sensor_type": "gate_position", "unit": "fraction", "value": 0.5},
        ):
            with pytest.raises(HTTPException) as rejected:
                await send(**change)
            assert rejected.value.status_code == 422
        level = await send()
        assert "agronomic_path" not in level and "concentration" not in level
        assert level["hydraulic"] == {
            "observable_id": "channel_level_m",
            "unit": "m",
            "source": "device_telemetry",
            "calibration": "declared_unverified",
            "decision_eligible": False,
            "outlet_ref": "outlet-1",
        }
        assert (await send(sensor_type="CHANNEL_LEVEL", unit="m", value=-0.125))["duplicate"]
        assert (await send(unit="mm", value=-125))["duplicate"]
        for outlet, opening in (("outlet-1", 0), ("outlet-2", 100)):
            gate = await send(
                sensor_type="gate_position", value=opening, unit="percent", channel_id=outlet
            )
            assert gate["hydraulic"]["outlet_ref"] == outlet
            assert gate["hydraulic"]["decision_eligible"] is False
            assert "agronomic_path" not in gate
        rows = await db.fetch(
            "SELECT sensor_type,unit,value,channel_id,calibration_id,field_id FROM device_telemetry WHERE device_id=$1",
            device,
        )
        assert len(rows) == 3
        assert {tuple(r) for r in rows} == {
            ("channel_level", "m", -0.125, "outlet-1", "datum-7", field_id),
            ("gate_position", "%", 0, "outlet-1", "datum-7", field_id),
            ("gate_position", "%", 100, "outlet-2", "datum-7", field_id),
        }


async def test_monthly_coverage_clips_overlaps_and_excludes_late_readings(monkeypatch):
    from api.routers import device_twin

    async with caller(monkeypatch) as (db, user):
        device = await register(user)
        month = datetime(2024, 3, 1, tzinfo=UTC)
        start = datetime(2024, 2, 1, tzinfo=UTC)
        for stamp, delay in [
            (start - timedelta(minutes=10), 0),
            (start + timedelta(minutes=3), 0),
            (start + timedelta(days=1), 60),
            (month - timedelta(minutes=1), 0),
            (month, 0),
        ]:
            await devices.device_command(
                db,
                user.tenant_id,
                "reading",
                device,
                {
                    "field_id": None,
                    "sensor_type": "temperature",
                    "value": 14,
                    "recorded_at": (stamp - timedelta(minutes=delay)).isoformat(),
                    "received_at": stamp.isoformat(),
                    "recorded_at_declared": True,
                    "measurement_key": uuid4().hex,
                    "measurement_digest": uuid4().hex,
                },
            )
        period, by_device = await device_twin._coverage(db, [{"device_id": device}], month)
        assert period["period_seconds"] == 29 * 86400
        assert by_device == {device: 19 * 60}
        assert (await device_twin._coverage(db, [], month))[1] == {}
