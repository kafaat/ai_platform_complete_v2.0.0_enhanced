"""Actual platform ASGI routes, PostgreSQL, non-owner RLS and the instrument CSV encoder."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from test_field_measurement_events_live_pg import (
    command,
    review,
    scenario,
    send,
    submission,
    workspace,
)

from scripts.devices.field_probe import envelope

pytestmark = [pytest.mark.integration, pytest.mark.security]


def profile(device, kind="signed"):
    now = datetime.now(UTC)
    p = dict(
        device_id=device,
        certificate="CAL-25",
        valid_from=(now - timedelta(days=3)).isoformat(),
        valid_until=(now + timedelta(days=5)).isoformat(),
        max_minutes=60,
    )
    if kind == "signed":
        p.update(
            channel="A2",
            raw_unit="mV",
            calibration=dict(
                low=10,
                high=90,
                standard_low=0,
                standard_high=100,
                check=50,
                standard_check=50,
                tolerance=0.5,
            ),
        )
    if kind == "soil":
        p.update(depth_from_cm=5, depth_to_cm=20)
    return p


async def register(db, actor, field, kind="other"):
    device = "dev_" + uuid4().hex[:12]
    await db.execute(
        """INSERT INTO iot_devices(tenant_id,field_id,device_id,name,type,created_at)
        VALUES($1::uuid,$2,$3,'probe',$4,clock_timestamp()-interval '5 days')""",
        actor.tenant_id,
        field,
        device,
        kind,
    )
    return device


async def bind(client, actor, field, code, p):
    view = await workspace(client, field)
    cmd = command(view, code, "bind", profile=p)
    await send(client, cmd)
    await send(client, cmd)
    msg = dict(
        binding_id=cmd["request_id"], decision="approved", review_note="verified certificate"
    )
    view = await workspace(client, field)
    assert view["bindings"][code]["status"] == "pending"
    await send(client, command(view, code, "review_binding", **msg), 403)
    actor.user_id = str(uuid4())
    await send(client, command(await workspace(client, field), code, "review_binding", **msg))
    return cmd["request_id"]


def test_signed_calibration_end_to_end(monkeypatch, tmp_path):
    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, season):
            device = await register(db, actor, field)
            key = os.urandom(32)
            (tmp_path / actor.tenant_id).mkdir()
            (tmp_path / actor.tenant_id / (device + ".key")).write_bytes(key)
            monkeypatch.setenv("SAHOOL_CONNECTOR_KEY_DIR", str(tmp_path))
            view = await workspace(client, field)
            assert view["devices"][0]["device_id"] == device
            item = submission(view, "C8", {"value": 11})
            await send(client, item)
            actor.user_id = str(uuid4())
            await send(client, review(await workspace(client, field), item))
            p = profile(device)
            binding = await bind(client, actor, field, "C8", p)
            view = await workspace(client, field)
            assert view["bindings"]["C8"]["key_ready"]
            assert view["facts"]["C8"]["source"] == "manual"
            cfg = dict(
                tenant_id=actor.tenant_id,
                field_id=field,
                season_id=season,
                code="C8",
                device_id=device,
                channel="A2",
                binding_id=binding,
                raw_unit="mV",
            )
            row = dict(
                request_id=str(uuid4()),
                observed_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                raw="58",
            )

            def signed(data, config=cfg):
                return envelope(config, key, data)["measurement"]

            req = signed(row)
            await send(client, {**req, "raw": "59"}, 403)
            await send(client, signed(row, {**cfg, "channel": "B1"}), 403)
            await send(client, signed({**row, "raw": "91"}), 422)
            await send(client, signed({**row, "observed_at": "2020-05-09T00:00:00Z"}), 422)
            await send(client, req)
            await send(client, req)
            await send(client, signed({**row, "request_id": str(uuid4())}), 409)
            view = await workspace(client, field)
            assert view["facts"]["C8"]["values"] == {"value": 60}
            assert view["facts"]["C8"]["source"] == "auto"
            assert view["facts"]["C8"]["bound_device_id"] == device
            await send(client, command(view, "C8", "configure", mode="manual"))
            assert (await workspace(client, field))["facts"]["C8"]["values"] == {"value": 11}
            await send(client, signed({**row, "request_id": str(uuid4())}), 409)
            await send(
                client, command(await workspace(client, field), "C8", "unbind", binding_id=binding)
            )
            view = await workspace(client, field)
            assert not view["facts"]["C8"]["automatic_supported"] and "C8" not in view["bindings"]
            assert (
                await db.fetchval(
                    "SELECT count(*) FROM field_connector_events WHERE field_id=$1", field
                )
                == 4
            )

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure",
    [
        "mismatch",
        "range",
        "check",
        "ttl",
        "device",
        "depth",
        "unknown",
        "unit",
        "future",
        "expired",
    ],
)
def test_bad_profiles_are_atomic(monkeypatch, failure):
    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, _):
            p = profile(await register(db, actor, field))
            code = "C2"
            if failure == "mismatch":
                code = "C1"
            elif failure == "range":
                p["calibration"]["standard_high"] = 101
            elif failure == "check":
                p["calibration"]["standard_check"] = 72
            elif failure == "ttl":
                p["max_minutes"] = 61
            elif failure == "device":
                p["device_id"] = "other"
            elif failure == "depth":
                p["depth_to_cm"] = 10
            elif failure == "unknown":
                code = "M1"
            elif failure == "unit":
                p["raw_unit"] = ""
            elif failure == "future":
                p["valid_from"] = p["valid_until"]
            else:
                p["valid_until"] = p["valid_from"]
            await send(
                client, command(await workspace(client, field), code, "bind", profile=p), 422
            )
            assert not (await workspace(client, field))["bindings"]

    asyncio.run(run())


def test_station_pin_isolates_newer_different_device_and_expires(monkeypatch):
    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, _):
            station = await register(db, actor, field, "weather_station")
            second = await register(db, actor, field, "weather_station")
            for device, value in [(station, 3), (second, 7)]:
                await db.execute(
                    """INSERT INTO weather_observations
                  (tenant_id,field_id,station_id,obs_date,source,rainfall_mm,created_at)
                  VALUES($1::uuid,$2,$3,(clock_timestamp() AT TIME ZONE 'UTC')::date-1,'station_daily_v1',$4,clock_timestamp())""",
                    actor.tenant_id,
                    field,
                    device,
                    value,
                )
            p = {**profile(station, "station"), "max_minutes": 1440}
            await bind(client, actor, field, "C5", p)
            view = await workspace(client, field)
            assert view["facts"]["C5"]["values"] == {"value": 3}
            p["valid_from"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
            await bind(client, actor, field, "C5", p)
            assert (await workspace(client, field))["facts"]["C5"]["status"] == "stale"

    asyncio.run(run())


def test_key_withdrawal_and_independent_read_timeouts(monkeypatch, tmp_path):
    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, season):
            from unittest.mock import AsyncMock

            from api import measurement_connectors
            from api.measurement_facts import read_measurements
            from api.platform_runtime import tenant_connection
            from api.recommendation_context_loader import read_field_inputs

            device = await register(db, actor, field)
            profile_id = await bind(client, actor, field, "C2", profile(device))
            row = submission(await workspace(client, field), "C2", {"value": 42})
            await send(client, row)
            actor.user_id = str(uuid4())
            await send(client, review(await workspace(client, field), row))
            cfg = dict(
                tenant_id=actor.tenant_id,
                field_id=field,
                season_id=season,
                code="C2",
                device_id=device,
                channel="A2",
                binding_id=profile_id,
                raw_unit="mV",
            )
            key = os.urandom(32)
            sample = envelope(
                cfg,
                key,
                {
                    "request_id": str(uuid4()),
                    "observed_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    "raw": "38",
                },
            )["measurement"]
            monkeypatch.setenv("SAHOOL_CONNECTOR_KEY_DIR", str(tmp_path))
            await send(client, sample, 503)
            (tmp_path / actor.tenant_id).mkdir()
            secret = tmp_path / actor.tenant_id / (device + ".key")
            secret.write_bytes(key)
            await send(client, sample)
            view = await workspace(client, field)
            assert view["facts"]["C2"]["values"] == {"value": 35}
            assert sample["signature"] not in str(view)
            secret.write_bytes(os.urandom(32))
            view = await workspace(client, field)
            assert view["facts"]["C2"]["automatic_status"] == "invalid"
            assert view["facts"]["C2"]["values"] == {"value": 42}
            monkeypatch.setattr(
                measurement_connectors, "load_bindings", AsyncMock(side_effect=TimeoutError)
            )
            async with tenant_connection(actor) as conn:
                limitations = []
                inputs = await read_field_inputs(conn, actor, field)
                facts = await read_measurements(conn, inputs, datetime.now(UTC), limitations)
                assert "device_bindings_unavailable" in limitations
                assert facts["C2"]["source"] == "manual" and facts["C2"]["bound"]
                assert facts["C2"]["values"] == {"value": 42}
                assert facts["C5"]["status"] == "unavailable"
                assert facts["M1"]["status"] == "missing"

    asyncio.run(run())


def test_specific_depth_and_calibration_ignore_newer_unrelated_soil_readings(monkeypatch):
    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, _):
            device = await register(db, actor, field, "soil_moisture")
            await bind(client, actor, field, "S2", profile(device, "soil"))
            for top, reference, value in [
                (5, "CAL-25", 19),
                (1, "CAL-25", 27),
                (5, "unrelated", 32),
            ]:
                await db.execute(
                    """INSERT INTO soil_observations
                  (observation_id,contract_version,tenant_id,field_id,property,value_json,unit,
                   depth_from_cm,depth_to_cm,observed_at,received_at,source_type,source_id,
                   calibration_id,quality_status,confidence,idempotency_key,provenance)
                  VALUES ($1,'soil-observation.v1',$2::uuid,$3,'soil_temperature',$4::jsonb,'degC',$5,20,
                    clock_timestamp()-interval '2 min',clock_timestamp(),'sensor',$6,$7,'accepted',1,$1,
                    '{"observed_at_source":"sensor"}')""",
                    str(uuid4()),
                    actor.tenant_id,
                    field,
                    str(value),
                    top,
                    device,
                    reference,
                )
            view = await workspace(client, field)
            assert view["facts"]["S2"]["values"] == {"value": 19}
            assert view["facts"]["S2"]["bound_device_id"] == device
            assert view["facts"]["S1"]["status"] == "missing"

    asyncio.run(run())
