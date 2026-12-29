"""Command integration in rollback-only transactions under test logins."""

from __future__ import annotations

import hmac
import json
import os
import sys
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from importlib import import_module
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
asyncpg = pytest.importorskip("asyncpg")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/sahool-platform"))
archive = import_module("services.weather-service.overlay_archive")
engine = import_module("services.weather-signal-engine.src.main")
identity = import_module("services.sahool-platform.owner_commands.identity")
imagery = import_module("services.sahool-platform.owner_commands.imagery")
automation = import_module("services.sahool-platform.owner_commands.automation")
geometry = import_module("services.field-management-service.owner_commands.geometry_versions")

POLYGON = {
    "type": "Polygon",
    "coordinates": [[[44, 15], [44, 15.1], [44.1, 15.1], [44.1, 15], [44, 15]]],
}


@asynccontextmanager
async def fixture():
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("requires migrated PostgreSQL")
    db = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
    tx = db.transaction()
    await tx.start()
    try:
        tenant, field = str(uuid4()), str(uuid4())
        await db.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        fingerprint = await db.fetchval(
            """INSERT INTO fields (field_id,tenant_id,name,area_ha,geometry)
               VALUES($1,$2,'test',1,$3::jsonb)
               RETURNING encode(sha256(convert_to(geometry::text,'UTF8')),'hex')""",
            field,
            tenant,
            json.dumps(POLYGON),
        )
        yield db, tenant, field, fingerprint
    finally:
        await tx.rollback()
        await db.close()


def packet(tenant, field, geometry_hash, issued):
    binding = {
        "tenant_id": tenant,
        "field_id": field,
        "model": "m1",
        "source": "lab",
        "geometry_sha256": geometry_hash,
        "cells": ["a", "b"],
    }
    start = issued.replace(minute=0, second=0, microsecond=0)
    return binding, {
        "schema": archive.owner.SCHEMA,
        **binding,
        "issued_at": issued.isoformat(),
        "rows": [
            {
                "hour": (start + timedelta(hours=i)).isoformat(),
                "cell": k,
                "tmean_c": 20,
                "tmax_c": 42 if i == 0 else 30,
                "rh_pct": 98,
            }
            for i in range(24)
            for k in binding["cells"]
        ],
    }


def signed(payload, key):
    raw = json.dumps(payload).encode()
    return raw, hmac.new(key, raw, "sha256").hexdigest().encode()


async def test_qualified_forecast_to_scheduler_and_changed_geometry():
    async with fixture() as (db, tenant, field, geom):
        key = os.urandom(32)
        issued = await db.fetchval("SELECT now()-interval '10 seconds'")
        binding, payload = packet(tenant, field, geom, issued)
        del payload["rows"][3]["tmax_c"]

        async def send():
            return await archive.ingest(db, *signed(payload, key), key, binding)

        assert (await send())["status"] == "inserted"
        assert (await send())["status"] == "duplicate"
        payload["rows"][0]["tmax_c"] = 41
        with pytest.raises(ValueError, match="conflicting_forecast_revision"):
            await send()

        async def read():
            return next(
                o for o in await db.fetch(engine._RECENT_OVERLAYS_SQL) if o["field_id"] == field
            )

        ov = await read()
        assert ov["spray_suitability_score"] is None and ov["trafficability_score"] is None
        for _ in range(2):
            assert await engine.process_overlay(db, ov) == 2
        signals = await db.fetch(
            "SELECT * FROM weather_signals WHERE field_id=$1 ORDER BY signal_type", field
        )
        assert [x["signal_type"] for x in signals] == ["disease_risk_high", "heat_stress"]
        heat = json.loads(signals[1]["payload"])
        assert heat["heat_hours"] == 1 and heat["heat_evaluable_hours"] == 23
        assert signals[1]["valid_until"] == issued + timedelta(hours=1)
        assert 0 < signals[1]["confidence_score"] < 1 / 23
        # Supersede without erasing other owners. A delayed poll cannot restore the older snapshot.
        payload["issued_at"] = (issued + timedelta(seconds=1)).isoformat()
        if issued.minute == 59 and issued.second == 59:
            for row in payload["rows"]:
                row["hour"] = (datetime.fromisoformat(row["hour"]) + timedelta(hours=1)).isoformat()
        for row in payload["rows"]:
            row.pop("rh_pct")
        assert (await send())["status"] == "inserted"
        latest = await read()
        assert await engine.process_overlay(db, latest) == 1
        assert await engine.process_overlay(db, ov) == 0
        assert (
            await db.fetchval("SELECT count(*) FROM weather_signals WHERE field_id=$1", field) == 1
        )
        await db.execute("UPDATE fields SET geometry=NULL WHERE field_id=$1", field)
        assert await engine.process_overlay(db, latest) == 0
        assert not await db.fetchval(
            "SELECT count(*) FROM weather_signals WHERE field_id=$1", field
        )
        with pytest.raises(ValueError, match="invalid_forecast_scope"):
            await send()


@pytest.mark.parametrize(
    "fault", ["signature", "cell", "duplicate", "stale", "temperature", "scope", "no_data"]
)
async def test_reject_invalid_forecast(fault):
    key = os.urandom(32)
    now = datetime.now(UTC)
    binding, payload = packet(str(uuid4()), "f", "a" * 64, now)
    rows = payload["rows"]
    if fault == "cell":
        rows.pop()
    if fault == "duplicate":
        rows[-1] = rows[0]
    if fault == "stale":
        payload["issued_at"] = (now - timedelta(hours=2)).isoformat()
    if fault == "temperature":
        rows[0].update(tmin_c=46)
    if fault == "scope":
        payload["tenant_id"] = str(uuid4())
    if fault == "no_data":
        for row in rows:
            row.pop("tmax_c")
            row.pop("rh_pct")
    with pytest.raises(ValueError):
        archive.verify(
            *signed(payload, key), key if fault != "signature" else os.urandom(32), binding, now
        )


async def test_automation_counter_and_tenant_boundary():
    async with fixture() as (db, tenant, field, _):
        rule = await db.fetchval(
            """INSERT INTO automation_rules
               (tenant_id,field_id,trigger_sensor,trigger_operator,trigger_threshold,action_device,action_command)
               VALUES ($1,$2,'probe','>',12,'test','notify') RETURNING rule_id""",
            tenant,
            field,
        )
        today = date(2026, 4, 5)
        for day in (today, today - timedelta(days=1)):
            assert await automation.record_trigger(db, rule, tenant, day) == "UPDATE 1"
        assert await automation.record_trigger(db, rule, uuid4(), today) == "UPDATE 0"
        assert tuple(
            await db.fetchrow(
                "SELECT last_reset_date,today_run_count FROM automation_rules WHERE rule_id=$1",
                rule,
            )
        ) == (today, 2)


async def test_registry_and_geometry_preserve_iso_timestamps():
    async with fixture() as (db, tenant, field, _):
        stamp = "2026-04-08T08:00:00+03:00"
        revision = await geometry.append_version(
            db, field, tenant, json.dumps(POLYGON), stamp, "probe"
        )
        assert await db.fetchval(
            "SELECT valid_from FROM field_geometry_versions WHERE id=$1", revision
        ) == datetime.fromisoformat(stamp)
        scene = uuid4().hex
        await imagery.record_scene(db, tenant, scene, "test", stamp, None, None, 95, "{}", "{}")
        await imagery.record_scene(db, tenant, scene, "test", stamp, None, None, 97, "{}", "{}")
        assert (
            await db.fetchval(
                "SELECT quality_score FROM stac_item_registry WHERE scene_id=$1", scene
            )
            == 97
        )


async def test_mfa_recovery_rotation_is_atomic_and_step_is_once():
    async with fixture() as (db, tenant, _, _):
        await db.execute("SELECT set_config('app.current_role','admin',true)")
        account = await identity.register_founder(
            db, uuid4().hex + "@example.invalid", "test-only", "test"
        )
        uid = account["id"]
        assert await identity.consume_step(db, 124, uid) == "UPDATE 1"
        assert await identity.consume_step(db, 124, uid) == "UPDATE 0"
        await identity.rotate_codes(db, uid, account["tenant_id"], ["a" * 64, "b" * 64])
        with pytest.raises(ValueError, match="invalid_recovery_generation"):
            async with db.transaction():
                await identity.rotate_codes(
                    db, uid, account["tenant_id"], ["duplicate", "duplicate"]
                )
        assert await identity.consume_recovery_code(db, uid, "a" * 64)
        assert not await identity.consume_recovery_code(db, uid, "a" * 64)
        assert not await identity.change_role(db, "viewer", uid, tenant)
