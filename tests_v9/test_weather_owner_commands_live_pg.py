"""Real v343 weather command rights under separate, transaction-local test identities."""

import json
import os
import sys
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security, pytest.mark.asyncio]
asyncpg = pytest.importorskip("asyncpg")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/sahool-platform"))

from api.weather_automation import WeatherAutomation  # noqa: E402

CELL = "15.0,44.0"
CACHE = "SELECT public.weather_publish_cell($1,$2::jsonb,$3)"
REGISTER = "SELECT public.weather_register_cell($1,$2,$3,$4)"


@asynccontextmanager
async def _fixtures():
    dsn = os.getenv("TEST_DATABASE_ADMIN_URL")
    if not dsn:
        pytest.skip("requires TEST_DATABASE_ADMIN_URL for temporary roles and rollback")
    db = await asyncpg.connect(dsn)
    tx = db.transaction()
    await tx.start()
    try:
        app, job = "app_" + uuid4().hex, "job_" + uuid4().hex
        await db.execute(f"""
          CREATE ROLE {app} NOLOGIN NOINHERIT NOBYPASSRLS;
          CREATE ROLE {job} NOLOGIN NOINHERIT BYPASSRLS;
          GRANT USAGE ON SCHEMA public TO {app},{job};
          GRANT SELECT ON public.weather_automation_locations,public.weather_automation_cache TO {app},{job};
          GRANT SELECT ON public.fields TO {app};
          GRANT EXECUTE ON FUNCTION public.weather_register_cell(text,float8,float8,text) TO {app};
          GRANT EXECUTE ON FUNCTION public.weather_publish_cell(text,jsonb,timestamptz) TO {job};
        """)
        a, b = str(uuid4()), str(uuid4())
        first, other = str(uuid4()), str(uuid4())
        for tenant, field in ((a, first), (b, other)):
            await db.execute(
                """INSERT INTO fields(tenant_id,field_id,name,area_ha,gov,crop,lat,lon)
                   VALUES ($1::uuid,$2,'test',1,'إب','wheat',15,44)""",
                tenant,
                field,
            )
        yield db, app, job, a, b, first, other
    finally:
        await tx.rollback()
        await db.close()


@asynccontextmanager
async def _role(db, name, tenant=None):
    await db.execute(f"SET LOCAL SESSION AUTHORIZATION {name}")
    await db.execute("SELECT set_config('app.current_tenant',$1,true)", tenant or "")
    try:
        assert await db.fetchval("SELECT session_user") == name
        for table in ("weather_automation_locations", "weather_automation_cache"):
            assert not await db.fetchval(
                "SELECT has_any_column_privilege($1,'INSERT,UPDATE') OR has_table_privilege($1,'DELETE,TRUNCATE')",
                table,
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with db.transaction():
                    await db.execute(f"DELETE FROM public.{table} WHERE false")
        yield
    finally:
        await db.execute("RESET SESSION AUTHORIZATION")


async def test_registration_is_atomic_cannot_steal_or_publish_and_does_not_change_first_point():
    service = WeatherAutomation()
    async with _fixtures() as (db, app, job, a, b, first, other):
        async with _role(db, app, a):
            for sql, args in (
                (REGISTER, (CELL, 15, 44, other)),
                (CACHE, (CELL, "{}", datetime.now(UTC))),
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    async with db.transaction():
                        await db.fetchval(sql, *args)
            with pytest.raises(asyncpg.InvalidParameterValueError):
                async with db.transaction():
                    await db.fetchval(REGISTER, CELL, 17, 44, first)
            with pytest.raises(RuntimeError):
                async with db.transaction():
                    await service.register_on_connection(db, lat=15.0, lon=44.0, field_id=first)
                    raise RuntimeError("late field failure")
            assert not await service.is_registered_cell(db, first, 15.0, 44.0)
            assert await service.register_location_on_tenant_connection(
                db, lat=15.0, lon=44.0, field_id=first
            )
            assert not await service.register_location_on_tenant_connection(
                db, lat=15.0004, lon=44.0, field_id=first
            )
            assert (
                await db.fetchval(
                    "SELECT lat FROM public.weather_automation_locations WHERE field_id=$1", first
                )
                == 15.0
            )
        async with _role(db, app, b):
            await db.execute("SELECT set_config('weather.publish_cell',$1,true)", CELL)
            assert not await service.is_registered_cell(db, first, 15.0, 44.0)
            assert await service.register_location_on_tenant_connection(
                db, lat=15.0, lon=44.0, field_id=other
            )
        async with _role(db, job):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with db.transaction():
                    await db.fetchval(REGISTER, CELL, 15, 44, first)


async def test_real_scheduler_payload_retry_identity_and_reader_boundary(monkeypatch):
    from api import weather_service_client as owner

    async with _fixtures() as (db, app, job, a, b, first, other):
        async with _role(db, app, a):
            assert await db.fetchval(REGISTER, CELL, 15.0, 44.0, first)
        service = WeatherAutomation()
        service.set_pool(SimpleNamespace(acquire=lambda: nullcontext(db)))
        now = datetime.now(UTC)
        reading = SimpleNamespace(
            temperature_c=22,
            humidity_pct=51,
            wind_speed_ms=2,
            precipitation_mm=0,
            cloud_cover_pct=25,
            weather_code=0,
            timestamp=now.isoformat(),
            valid_time=now.isoformat(),
            quality_status="validated",
            canonical_state_id="state-1",
        )
        monkeypatch.setattr(owner, "current_reading", AsyncMock(return_value=reading))
        async with _role(db, job):
            # Limit the scheduled fetch to our test cell even on a populated database.
            monkeypatch.setattr(service, "sync_from_db", AsyncMock())
            service.register_location(15.0, 44.0, first)
            assert (await service.refresh_all())["refreshed"] == 1
            row = await db.fetchrow(
                "SELECT data_json, fetched_at FROM public.weather_automation_cache WHERE location_key=$1",
                CELL,
            )
            assert row
            payload = json.loads(row["data_json"])
            assert payload["temperature_c"] == 22 and payload["source"] == "weather-service"
            assert "field_id" not in payload and "tenant_id" not in payload
            assert not await db.fetchval(CACHE, CELL, row["data_json"], row["fetched_at"])
            conflict = json.dumps({**payload, "temperature_c": 1})
            assert not await db.fetchval(CACHE, CELL, conflict, now)
            for invalid in (
                conflict,
                json.dumps({**payload, "field_id": first}),
                json.dumps({**payload, "limitations": [{"tenant_id": a}]}),
            ):
                with pytest.raises(asyncpg.InvalidParameterValueError):
                    async with db.transaction():
                        await db.fetchval(CACHE, CELL, invalid, row["fetched_at"])
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with db.transaction():
                    await db.fetchval(CACHE, "unregistered", row["data_json"], now)
            assert (
                await db.fetchval(
                    "SELECT fetched_at FROM public.weather_automation_cache WHERE location_key=$1",
                    CELL,
                )
                == row["fetched_at"]
            )
        async with _role(db, app, a):
            assert await service.has_persisted_cell(db, first, 15, 44, now, payload)
        async with _role(db, app, b):
            assert await db.fetchval(REGISTER, CELL, 15, 44, other)
            assert not await service.has_persisted_cell(db, other, 15, 44, now, payload)
        async with _role(db, job):
            assert await db.fetchval(CACHE, CELL, row["data_json"], datetime.now(UTC))
        async with _role(db, app, b):
            assert await service.has_persisted_cell(db, other, 15, 44, now, payload)


async def test_single_cell_advisor_recovery_uses_the_same_command_and_fetch_time(monkeypatch):
    from api import weather_service_client as owner

    from scripts.advisor_weather_cell import refresh

    async with _fixtures() as (db, app, job, a, _, first, _):
        async with _role(db, app, a):
            assert await db.fetchval(REGISTER, CELL, 15.0, 44.0, first)
        now = datetime.now(UTC)
        reading = SimpleNamespace(
            temperature_c=24,
            humidity_pct=53,
            wind_speed_ms=2,
            precipitation_mm=0,
            cloud_cover_pct=20,
            weather_code=0,
            timestamp=now.isoformat(),
            valid_time=now.isoformat(),
            quality_status="validated",
            canonical_state_id="state-2",
        )
        monkeypatch.setattr(owner, "current_reading", AsyncMock(return_value=reading))
        async with _role(db, job):
            service = WeatherAutomation()
            pool = SimpleNamespace(
                acquire=lambda: nullcontext(db), fetchrow=db.fetchrow, fetchval=db.fetchval
            )
            result = await refresh(service, pool, first, 15.0, 44.0)
            assert result["found"] and result["data"]["temperature_c"] == 24
            record = service.get_cached(15, 44)
            await service._persist_cache(15, 44, record.data)
            saved = await db.fetchval(
                "SELECT fetched_at FROM public.weather_automation_cache WHERE location_key=$1", CELL
            )
            assert saved == datetime.fromtimestamp(record.fetched_at, UTC)
