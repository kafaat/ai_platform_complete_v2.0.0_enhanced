"""v356. Synthetic equipment and samples on a restricted login, rolled back after each test."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from api import platform_runtime
from core.canonical_schemas import UserRole, UserSchema
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from test_device_owner_live_pg import caller, devices, register

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@asynccontextmanager
async def station(monkeypatch):
    async with caller(monkeypatch) as (db, user):
        role = await db.fetchval("SELECT current_user")
        await db.execute("RESET SESSION AUTHORIZATION")
        await db.execute(
            f"GRANT SELECT ON fields,soil_observations,soil_observation_supersessions TO {role}"
        )
        farm, field = uuid4().hex, uuid4().hex
        await db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2,$1)", farm, user.tenant_id
        )
        await db.execute(
            "INSERT INTO fields(field_id,tenant_id,farm_id,area_ha,name) VALUES($1,$2,$3,2,$1)",
            field,
            user.tenant_id,
            farm,
        )
        await db.execute(f"SET LOCAL SESSION AUTHORIZATION {role}")
        actor = UserSchema(str(user.user_id), str(user.tenant_id), UserRole.OWNER, "owner")
        app = FastAPI()
        app.include_router(devices.router)
        app.dependency_overrides[platform_runtime.get_current_user] = lambda: actor
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://platform"
        ) as client:
            yield client, db, actor, field


async def install(client, field, **binding):
    response = await client.post(
        "/api/v1/devices", json={"name": "probe", "type": "other", "field_id": field, **binding}
    )
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["binding"] == {"field_id": field, **binding}
    return f"/api/v1/devices/{data['device_id']}/telemetry"


async def test_registered_outlet_and_atomic_batch_via_http(monkeypatch):
    async with station(monkeypatch) as (client, db, actor, field):
        path = await install(client, field, outlet_id="west", channel_max_cm=65)
        assert (await client.get("/api/v1/devices")).json()[0]["binding"]["outlet_id"] == "west"
        now = datetime.now(UTC) - timedelta(minutes=2)
        level = {
            "sensor_type": "channel_level",
            "value": 65,
            "unit": "cm",
            "outlet_id": "west",
            "recorded_at": now.isoformat(),
        }
        gate = {**level, "sensor_type": "gate_position", "value": 100, "unit": "%"}
        for row in [
            {**level, "outlet_id": "east"},
            {**level, "depth_from_cm": 0, "depth_to_cm": 10},
            {**level, "sensor_type": "temperature", "unit": "°C"},
            {"recorded_at": now.isoformat(), "sensor_type": "temperature", "value": 22.12345},
            {**gate, "recorded_at": "0001-01-01T00:00:00+12:00"},
            {**gate, "recorded_at": "9999-12-31T23:59:59-10:00"},
            {**level, "unit": "m"},
            {**level, "value": 65.001},
            {**level, "value": -1},
            {**gate, "value": 100.1},
            {**gate, "unit": "°"},
            {**gate, "recorded_at": now.replace(tzinfo=None).isoformat()},
            {**gate, "value": True},
            {
                "recorded_at": now.isoformat(),
                "sensor_type": "soil_moisture",
                "value": 2,
                "unit": "m3/m3",
            },
            {
                "recorded_at": now.isoformat(),
                "sensor_type": "soil_moisture",
                "value": 22,
                "unit": "%",
            },
            {
                "recorded_at": now.isoformat(),
                "sensor_type": "soil_temperature",
                "value": 80,
                "unit": "°C",
            },
            {
                "recorded_at": now.isoformat(),
                "sensor_type": "soil_temperature",
                "value": 40,
                "unit": "°F",
            },
            {**gate, "field_id": "elsewhere"},
            {**gate, "tenant_id": str(uuid4())},
        ]:
            invalid = await client.post(
                path,
                json={
                    "readings": [
                        {**level, "recorded_at": (now - timedelta(seconds=1)).isoformat()},
                        row,
                    ]
                },
            )
            assert invalid.status_code == 422, invalid.text
        assert not await db.fetchval("SELECT count(*) FROM device_telemetry")
        misplaced = {**level, "sensor_type": "temperature", "unit": "°C"}
        assert (await client.post(path, json=misplaced)).status_code == 422
        packet = {"readings": [level, gate, gate]}
        first = await client.post(path, json=packet)
        assert first.status_code == 201, first.text
        assert first.json()["inserted_count"] == 2 and first.json()["duplicate_count"] == 1
        seen = await db.fetchval("SELECT last_seen_at FROM iot_devices")
        assert seen
        assert (await client.post(path, json=packet)).json()["duplicate_count"] == 3
        assert (await client.post(path, json=level)).json()["duplicate"]
        assert seen == await db.fetchval("SELECT last_seen_at FROM iot_devices")
        changed = {**gate, "value": 44}
        later = {**level, "recorded_at": (now + timedelta(seconds=1)).isoformat()}
        for rows in ([gate, changed], [later, changed]):
            assert (await client.post(path, json={"readings": rows})).status_code == 409
        stored = (await client.get(path)).json()
        assert len(stored) == 2 and all(
            r["sensor_context"] == {"outlet_id": "west"} for r in stored
        )
        assert {r["unit"] for r in stored} == {"cm", "%"}
        actor.tenant_id = str(uuid4())
        assert (await client.post(path, json=packet)).status_code == 404
        assert (await client.get(path)).json() == []


async def test_tree_diameter_signed_growth_by_fruit_across_pages(monkeypatch):
    async with station(monkeypatch) as (client, _, _, field):
        path = await install(client, field, tree_id="tree-2")
        now = datetime.now(UTC) - timedelta(minutes=1)
        flow = {
            "sensor_type": "sap_flow",
            "tree_id": "tree-2",
            "stage": "ripening",
            "unit": "L/h",
            "value": 0.5,
            "recorded_at": now.isoformat(),
        }
        diameter = {
            **flow,
            "sensor_type": "fruit_diameter",
            "unit": "mm",
            "value": 45,
            "fruit_id": "left",
        }
        for row in [
            {**flow, "tree_id": "tree-3"},
            {**flow, "value": -1},
            {**flow, "unit": "mL/h"},
            {**flow, "stage": None},
            {**diameter, "value": 0},
            {**diameter, "fruit_id": None},
            {**diameter, "unit": "cm"},
            {**diameter, "recorded_at": None},
            {**diameter, "tree_id": None},
        ]:
            assert (await client.post(path, json=row)).status_code == 422
        assert (await client.post(path, json=flow)).status_code == 201
        earlier = (now - timedelta(hours=12)).isoformat()
        packet = {
            "readings": [
                diameter,
                {**diameter, "fruit_id": "right", "value": 39},
                {**diameter, "recorded_at": earlier, "stage": "growth", "value": 44},
            ]
        }
        first = await client.post(path, json=packet)
        assert first.status_code == 201, first.text
        assert first.json()["inserted_count"] == 3
        rows = (await client.get(path)).json()
        fruits = [r for r in rows if r["sensor_type"] == "fruit_diameter"]
        assert [r["growth"] for r in fruits if r["sensor_context"]["fruit_id"] == "right"] == [None]
        assert [r["growth"] for r in fruits if r["sensor_context"]["fruit_id"] == "left"] == [
            {"delta_mm": 1, "mm_per_day": 2, "previous_stage": "growth", "previous_at": earlier},
            None,
        ]
        sap = next(r for r in rows if r["sensor_type"] == "sap_flow")
        assert sap["sensor_context"] == {"tree_id": "tree-2", "stage": "ripening"}
        assert sap["unit"] == "L/h" and not sap["decision_eligible"]
        # A late sample changes the previous observation even if that observation falls off the page.
        late = {**diameter, "recorded_at": (now - timedelta(hours=6)).isoformat(), "value": 46}
        assert (await client.post(path, json=late)).status_code == 201
        page = (await client.get(path + "?limit=3")).json()
        growth = next(r["growth"] for r in page if r["sensor_context"].get("fruit_id") == "left")
        assert growth["delta_mm"] == -1 and growth["mm_per_day"] == -4


async def test_old_heartbeat_and_replay_across_single_and_batch(monkeypatch):
    async with caller(monkeypatch) as (db, user):
        device = await register(user)
        stamp = datetime.now(UTC) - timedelta(days=2)
        sample = dict(sensor_type="temperature", value=20, recorded_at=stamp.isoformat())
        await devices.ingest_telemetry(device, devices.TelemetryRequest(**sample), user)
        later = {**sample, "recorded_at": (stamp + timedelta(seconds=1)).isoformat()}
        batch = devices.TelemetryBatch(readings=[sample, later])
        result = await devices.ingest_telemetry(device, batch, user)
        assert result["inserted_count"] == result["duplicate_count"] == 1
        assert (await devices.ingest_telemetry(device, devices.TelemetryRequest(**later), user))[
            "duplicate"
        ]
        assert not await db.fetchval("SELECT last_seen_at FROM iot_devices")
        await db.execute("SELECT set_config('app.tenant_id',$1,true)", str(uuid4()))
        with pytest.raises(HTTPException) as denied:
            await devices.ingest_telemetry(device, batch, user)
        assert denied.value.status_code == 403


async def test_unbound_device_does_not_claim_tree_or_outlet_context(monkeypatch):
    async with station(monkeypatch) as (client, _, user, _):
        device = await register(user)
        assert "binding" not in (await client.get("/api/v1/devices")).json()[0]
        path = f"/api/v1/devices/{device}/telemetry"
        response = await client.post(path, json={"sensor_type": "temperature", "value": 22})
        assert response.status_code == 201, response.text
        (row,) = (await client.get(path)).json()
        assert row["sensor_type"] == "temperature" and "sensor_context" not in row


async def test_limit_applies_to_unique_soil_samples_before_any_writes(monkeypatch):
    async with station(monkeypatch) as (client, db, _, field):
        path = await install(client, field, tree_id="tree-a")
        end = datetime.now(UTC) - timedelta(minutes=1)
        readings = [
            dict(
                sensor_type="soil_temperature",
                value=20,
                unit="°C",
                recorded_at=(end - timedelta(minutes=i)).isoformat(),
            )
            for i in range(17)
        ]
        response = await client.post(path, json={"readings": readings})
        assert response.status_code == 422 and "16" in response.json()["detail"]
        assert not await db.fetchval("SELECT count(*) FROM device_telemetry")


async def test_batch_needs_unambiguous_owner_receipts(monkeypatch):
    from unittest.mock import AsyncMock

    async with caller(monkeypatch) as (db, user):
        device = await register(user)
        sample = dict(
            sensor_type="temperature", value=20, recorded_at=datetime.now(UTC).isoformat()
        )
        request = devices.TelemetryBatch(readings=[sample, sample])
        for proof in (
            {"inserted": True},
            {"inserted": 2},
            {"inserted": 0, "received": {"other": 1}},
        ):
            monkeypatch.setattr(devices, "device_command", AsyncMock(return_value=proof))
            with pytest.raises(HTTPException, match="device_receipt_missing") as error:
                await devices.ingest_telemetry(device, request, user)
            assert error.value.status_code == 503
        assert not await db.fetchval("SELECT last_seen_at FROM iot_devices")


async def test_device_batch_routine_is_private(monkeypatch):
    async with caller(monkeypatch, authorized=False) as (db, user):
        assert not await db.fetchval(
            "SELECT has_function_privilege('public.actuator_device_batch(uuid,text,jsonb)','execute')"
        )
        with pytest.raises(HTTPException) as raised:
            await devices.device_command(db, user.tenant_id, "batch", "device", {})
        assert raised.value.status_code == 403
