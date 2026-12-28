"""ADV-01/02 replay and tenant boundaries. All HTTP owners are substituted."""

import asyncio
import json
import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlparse
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from api import imagery_automation, raster_service_client
from api import onboarding as runtime
from api import spatial_sync as recovery

from shared.field_bootstrap import new_journal, request_key, validate_receipt

ROOT = Path(__file__).resolve().parents[3]
TENANT, OTHER = str(uuid4()), str(uuid4())
GEOM = {
    "type": "Polygon",
    "coordinates": [
        [[44.75, 16.15], [44.76, 16.15], [44.76, 16.16], [44.75, 16.16], [44.75, 16.15]]
    ],
}


@pytest.mark.parametrize("configured", ["", "*", TENANT + ",bad"])
def test_default_deny_missing_or_malformed_tenant(monkeypatch, configured):
    monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", configured)
    monkeypatch.setenv("FIELD_BOOTSTRAP_ENABLED", "true")
    assert runtime.rollout() == ()


def test_independent_scheduler_flags(monkeypatch):
    for name in (
        "FIELD_BOOTSTRAP_ENABLED",
        "ADVISOR_WEATHER_HISTORY_ENABLED",
        recovery.CDSE_RECOVERY_FLAG,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", TENANT + "," + TENANT)
    scheduler = Mock()
    runtime.register_bootstrap_tasks(scheduler, Mock(), None)
    scheduler.register.assert_not_called()
    monkeypatch.setenv("ADVISOR_WEATHER_HISTORY_ENABLED", "true")
    runtime.register_bootstrap_tasks(scheduler, Mock(), None)
    assert scheduler.register.call_args.args[:2] == ("field_weather_history", 86400)
    monkeypatch.setenv("FIELD_BOOTSTRAP_ENABLED", "true")
    monkeypatch.setenv(recovery.CDSE_RECOVERY_FLAG, "true")
    runtime.register_bootstrap_tasks(scheduler, Mock(), None)
    assert runtime.rollout() == (TENANT,)
    assert {call.args[0] for call in scheduler.register.call_args_list} == {
        "field_bootstrap",
        "field_weather_history",
        "field_cdse_admission",
    }


@pytest.mark.asyncio
async def test_partial_coverage_cannot_complete_or_resubmit(monkeypatch):
    from datetime import UTC, datetime

    j = new_journal(
        tenant_id=TENANT, field_id="f", geometry=GEOM, created_at=datetime(2024, 2, 29, tzinfo=UTC)
    )
    req = {
        **j["scope"],
        "step": "imagery_history",
        "scope_key": j["scope_key"],
        "request_key": request_key(j, "imagery_history"),
    }
    start = AsyncMock(return_value={"mode": "async", "field_id": "f", "run_id": 42})
    status = {
        "field_id": "f",
        "id": 42,
        "bootstrap_key": req["request_key"],
        "geometry_revision": 6,
        "status": "completed",
        "coverage": {"complete": False},
    }
    monkeypatch.setattr(raster_service_client, "start_imagery_backfill", start)
    monkeypatch.setattr(
        raster_service_client, "get_imagery_backfill_status", AsyncMock(return_value=status)
    )
    pending = await runtime.imagery(req, None, 6)
    assert pending["remote_reference"] == "42"
    payload = start.await_args.kwargs["payload"]
    assert (payload["from_date"], payload["to_date"]) == ("2022-02-28", "2024-02-28")
    partial = await runtime.imagery(req, pending, 6)
    assert partial["status"] == "partial"
    status["geometry_revision"] = 7
    with pytest.raises(RuntimeError, match="receipt_mismatch"):
        await runtime.imagery(req, partial, 6)
    status.update(
        geometry_revision=6,
        coverage={
            "complete": True,
            "sample_count": 24,
            "gaps": [],
            "start_date": req["start_date"],
            "end_date": req["end_date"],
        },
    )
    final = await runtime.imagery(req, partial, 6)
    assert validate_receipt(final, j, "imagery_history")["status"] == "completed"
    start.assert_awaited_once()


@pytest.fixture
async def pg_store(monkeypatch):
    import asyncpg

    dsn = os.getenv("M4_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("local M4 database required")
    assert urlparse(dsn).hostname in ("127.0.0.1", "localhost", "::1")
    admin = await asyncpg.connect(dsn)
    schema = "adv_" + uuid4().hex
    role = "role_" + schema
    try:
        await admin.execute(f"""CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
          CREATE ROLE {role} NOSUPERUSER NOBYPASSRLS NOLOGIN;
          CREATE SCHEMA {schema}; SET search_path TO {schema}, public;""")
        source = (ROOT / "migrations/init_v8.sql").read_text()
        await admin.execute(
            re.search(
                r"CREATE TABLE IF NOT EXISTS processing_jobs \(.*?\n\);", source, re.S
            ).group()
        )
        await admin.execute(f"""
        CREATE TABLE fields(tenant_id uuid,field_id text,geometry jsonb,lat float,lon float);
        CREATE TABLE field_geometry_history(tenant_id uuid,field_id text,revision integer);
        CREATE TABLE field_state(tenant_id uuid,field_id text,version integer);
        CREATE TABLE weather_automation_locations(location_key text,field_id text,lat float,lon float,
           PRIMARY KEY(location_key,field_id));
        ALTER TABLE processing_jobs ENABLE ROW LEVEL SECURITY;
        ALTER TABLE processing_jobs FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_scope ON processing_jobs USING (tenant_id=current_setting('app.current_tenant')::uuid);
        GRANT USAGE ON SCHEMA {schema} TO {role};
        GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA {schema} TO {role};
        GRANT USAGE ON ALL SEQUENCES IN SCHEMA {schema} TO {role}""")
        await admin.execute("INSERT INTO fields VALUES ($1,'f',$2,16,44)", TENANT, json.dumps(GEOM))
        await admin.execute("INSERT INTO field_geometry_history VALUES ($1,'f',7)", TENANT)

        @asynccontextmanager
        async def scoped(tid):
            conn = await asyncpg.connect(dsn)
            try:
                async with conn.transaction():
                    await conn.execute(
                        f"SET LOCAL ROLE {role}; SET LOCAL search_path TO {schema}, public"
                    )
                    await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tid)
                    yield conn
            finally:
                await conn.close()

        monkeypatch.setattr(runtime, "scoped_connection", scoped)
        monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", TENANT)
        monkeypatch.setenv(recovery.CDSE_RECOVERY_FLAG, "true")
        yield admin, scoped
    finally:
        await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE; DROP ROLE IF EXISTS {role}")
        await admin.close()


@pytest.mark.asyncio
async def test_pg_admission_crash_retry_and_fencing(monkeypatch, pg_store):
    admin, scoped = pg_store
    with pytest.raises(RuntimeError, match="simulate_rollback"):
        async with scoped(TENANT) as conn:
            await recovery.record_cdse_admission(conn, TENANT, "f", 7, GEOM)
            raise RuntimeError("simulate_rollback")
    assert await admin.fetchval("SELECT count(*) FROM processing_jobs") == 0
    async with scoped(TENANT) as conn:
        await recovery.record_cdse_admission(conn, TENANT, "f", 7, GEOM)
    async with scoped(OTHER) as conn:
        assert await conn.fetchval("SELECT count(*) FROM processing_jobs") == 0
    send = AsyncMock(
        side_effect=[
            TimeoutError(),
            {"queued": True, "durable": False, "job_id": "ephemeral"},
            {"queued": True, "durable": True, "job_id": "cdseq_real"},
        ]
    )
    monkeypatch.setattr(
        imagery_automation.imagery_automation, "trigger_field_imagery_processing", send
    )
    for expected in ["pending", "pending", "completed"]:
        await asyncio.gather(
            recovery.recover_cdse_admission(TENANT), recovery.recover_cdse_admission(TENANT)
        )
        row = await admin.fetchrow("SELECT status,result FROM processing_jobs")
        assert row["status"] == expected
        await admin.execute("UPDATE processing_jobs SET result=result-'due'")
    await recovery.recover_cdse_admission(TENANT)
    assert (
        send.await_count == 3
        and len({c.kwargs["admission_key"] for c in send.await_args_list}) == 1
    )
    assert json.loads(row["result"])["raster_job_id"] == "cdseq_real"
    async with scoped(TENANT) as conn:
        await recovery.record_cdse_admission(conn, TENANT, "f", 6, GEOM)
    await recovery.recover_cdse_admission(TENANT)
    assert (
        await admin.fetchval("SELECT status FROM processing_jobs ORDER BY id DESC LIMIT 1")
        == "cancelled"
    )
    assert send.await_count == 3


@pytest.mark.asyncio
async def test_m4_five_owner_steps_resume_on_pg(monkeypatch, pg_store):
    from datetime import UTC, datetime

    from api import (
        canonical_soil_state,
        field_state_projection,
        freshness_store,
        onboarding,
    )

    admin, scoped = pg_store
    monkeypatch.setenv("FIELD_BOOTSTRAP_ENABLED", "true")
    monkeypatch.setenv("ADVISOR_WEATHER_HISTORY_ENABLED", "true")
    async with scoped(TENANT) as conn:
        job = await onboarding.enqueue_field_bootstrap(
            conn,
            tenant_id=TENANT,
            field_id="f",
            geometry=GEOM,
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
    soil = AsyncMock(
        return_value={
            "quality_gate": {"passed": True},
            "profile_hash": "a" * 64,
            "layers": [
                {"properties": {"texture": {"value": "loam", "evidence_class": "modelled"}}}
            ],
        }
    )
    months = {
        "start_date": "2023-01-01",
        "end_date": "2024-12-31",
        "sample_count": 24,
        "gaps": [],
        "complete": True,
    }
    weather = AsyncMock(
        return_value={
            "status": "completed",
            "evidence_id": "weather:fixture",
            "coverage": dict(months, sample_count=731),
        }
    )
    start = AsyncMock(return_value={"mode": "async", "field_id": "f", "run_id": 71})
    monkeypatch.setattr(canonical_soil_state, "resolve_canonical_soil_state", soil)
    monkeypatch.setattr(freshness_store, "sync_weather_history", weather)
    monkeypatch.setattr(raster_service_client, "start_imagery_backfill", start)

    async def projection(conn, field):
        await conn.execute("INSERT INTO field_state VALUES ($1,$2,1)", TENANT, field)

    monkeypatch.setattr(field_state_projection, "recompute_field_state", projection)
    await runtime.run_tenant(TENANT)

    async def read_job():
        return json.loads(
            await admin.fetchval("SELECT result FROM processing_jobs WHERE id=$1", job)
        )["journal"]

    j = await read_job()
    assert j["steps"]["imagery_history"]["receipt"]["remote_reference"] == "71"
    assert j["steps"]["weather_subscription"]["status"] == "completed"
    status = {
        "field_id": "f",
        "id": 71,
        "bootstrap_key": start.await_args.kwargs["payload"]["bootstrap_key"],
        "geometry_revision": 7,
        "status": "completed",
        "coverage": dict(months, sample_count=1),
    }
    monkeypatch.setattr(
        raster_service_client, "get_imagery_backfill_status", AsyncMock(return_value=status)
    )
    for expected in ("pending", "completed"):
        await admin.execute(
            """UPDATE processing_jobs SET result=jsonb_set(jsonb_set(result,
            '{journal,next_attempt_at}','null'),'{journal,steps,imagery_history,next_attempt_at}','null')
            WHERE id=$1""",
            job,
        )
        await runtime.run_tenant(TENANT)
        journal = await read_job()
        assert journal["status"] == expected and journal["agronomy_ready"] is False
        assert await admin.fetchval("SELECT count(*) FROM field_state") == int(
            expected == "completed"
        )
        status["coverage"] = months
    start.assert_awaited_once()
    weather.assert_awaited_once()
    soil.assert_awaited_once()
