"""ADV-01/02 replay and tenant boundaries. All HTTP owners are substituted."""

import asyncio
import json
import os
import re
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlparse
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from api import imagery_automation, raster_service_client
from api import onboarding as runtime
from api import spatial_sync as recovery

from shared.field_bootstrap import OwnerBusy, new_journal, request_key, validate_receipt

ROOT = Path(__file__).resolve().parents[3]
TENANT, OTHER = str(uuid4()), str(uuid4())
GEOM = {
    "type": "Polygon",
    "coordinates": [
        [[44.75, 16.15], [44.76, 16.15], [44.76, 16.16], [44.75, 16.16], [44.75, 16.15]]
    ],
}


@pytest.mark.parametrize("configured", ["", "*", TENANT + ",bad"], ids=["none", "any", "malformed"])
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


def test_the_platforms_scheduler_runs_the_bootstrap_tasks(monkeypatch):
    from types import SimpleNamespace

    import api
    from api import scheduler as module

    main = SimpleNamespace(_JOBS_POOL=object())
    monkeypatch.setattr(api, "main", main, raising=False)
    monkeypatch.setitem(sys.modules, "api.main", main)
    monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", TENANT)
    names = {"field_bootstrap", "field_weather_history", "field_cdse_admission"}
    pools = {}

    def one_replica_at_a_time(task, *, task_name, pool_getter):
        pools[task_name] = pool_getter
        return task

    monkeypatch.setattr(module, "cluster_singleton", one_replica_at_a_time)
    for value, registered in (("false", set()), ("true", names)):
        for flag in (
            "FIELD_BOOTSTRAP_ENABLED",
            "ADVISOR_WEATHER_HISTORY_ENABLED",
            recovery.CDSE_RECOVERY_FLAG,
        ):
            monkeypatch.setenv(flag, value)
        monkeypatch.setattr(module, "scheduler", module.Scheduler())
        module.register_default_tasks()
        assert names & set(module.scheduler._tasks) == registered
    # Without the pool every replica would run them.
    assert all(pools[name]() is main._JOBS_POOL for name in names)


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


def _imagery_request():
    from datetime import UTC, datetime

    j = new_journal(
        tenant_id=TENANT, field_id="f", geometry=GEOM, created_at=datetime(2025, 3, 15, tzinfo=UTC)
    )
    return {
        **j["scope"],
        "step": "imagery_history",
        "scope_key": j["scope_key"],
        "request_key": request_key(j, "imagery_history"),
    }


def _owners_with_a_boundary(monkeypatch, status, headers, detail="x"):
    """The real raster client; only the wire answers."""
    import httpx

    client = httpx.AsyncClient
    wire = httpx.MockTransport(
        lambda _: httpx.Response(status, headers=headers, json={"detail": detail})
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=wire, **kw))

    @asynccontextmanager
    async def scoped(_):
        yield None

    monkeypatch.setattr(
        runtime,
        "boundary",
        AsyncMock(
            return_value={"geometry_digest": _imagery_request()["geometry_digest"], "revision": 7}
        ),
    )
    return runtime.Owners(scoped)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "wait"),
    [(429, {"Retry-After": "3600"}, 3600), (503, {}, 300), (502, {}, 300), (504, {}, 300)],
)
async def test_a_raster_refusal_that_will_pass_is_a_wait(monkeypatch, status, headers, wait):
    owners = _owners_with_a_boundary(monkeypatch, status, headers)
    with pytest.raises(OwnerBusy) as busy:
        await owners.handle(_imagery_request(), None)
    assert busy.value.wait_seconds == wait
    assert str(busy.value) == f"owner_http_{status}"


@pytest.mark.asyncio
async def test_a_refusal_that_names_its_reason_keeps_it(monkeypatch):
    owners = _owners_with_a_boundary(monkeypatch, 429, {}, detail="cdse_quota_exhausted")
    with pytest.raises(OwnerBusy, match="^cdse_quota_exhausted$"):
        await owners.handle(_imagery_request(), None)


@pytest.mark.asyncio
async def test_a_refusal_of_this_process_names_its_reason_too(monkeypatch):
    """The weather archive refuses with a text of its own, not with another service's body."""
    from api import freshness_store
    from fastapi import HTTPException

    slow = AsyncMock(side_effect=HTTPException(504, "weather_history_pass_timeout"))
    monkeypatch.setattr(freshness_store, "sync_weather_history", slow)
    asked = {**_imagery_request(), "step": "weather_history"}
    with pytest.raises(OwnerBusy, match="^weather_history_pass_timeout$"):
        await runtime.Owners(None).handle(asked, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [409, 422, 500])
async def test_a_raster_refusal_that_will_not_pass_still_counts(monkeypatch, status):
    from fastapi import HTTPException

    owners = _owners_with_a_boundary(monkeypatch, status, {})
    with pytest.raises(HTTPException) as refused:
        await owners.handle(_imagery_request(), None)
    assert refused.value.status_code == status


@pytest.mark.asyncio
async def test_a_field_without_a_soil_profile_yet_is_a_wait(monkeypatch):
    from api import canonical_soil_state

    monkeypatch.setattr(
        canonical_soil_state, "resolve_canonical_soil_state", AsyncMock(return_value=None)
    )
    with pytest.raises(OwnerBusy):
        await runtime.Owners(None).handle({**_imagery_request(), "step": "soil"}, None)


@pytest.mark.asyncio
async def test_the_shared_lock_covers_the_claim_and_never_the_pass(monkeypatch):
    """Irrigation tasks wait for this lock, so no owner may be called while it is held."""
    monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", TENANT)
    monkeypatch.setenv("FIELD_BOOTSTRAP_ENABLED", "true")
    held, seen, periods = [], [], []
    turns = iter([True, False, True])  # another replica has the middle period

    def singleton(fn, *, task_name, pool_getter):
        async def locked():
            if not next(turns):
                return
            held.append(task_name)
            try:
                await fn()
            finally:
                held.clear()

        locked.bind_period = periods.append
        return locked

    async def one_pass(tenant):
        seen.append((tenant, list(held)))

    monkeypatch.setattr(runtime, "run_tenant", one_pass)
    scheduler = Mock()
    runtime.register_bootstrap_tasks(scheduler, singleton, None)
    name, period, task = scheduler.register.call_args.args
    task.bind_period(period)
    assert (name, periods) == ("field_bootstrap", [60])
    for passes in (1, 1, 2):
        await task()
        assert seen == [(TENANT, [])] * passes


@pytest.mark.asyncio
async def test_a_pass_takes_several_fields_and_ends_before_the_next_period(monkeypatch):
    """The scheduler calls every 60 seconds; a pass of one job would starve the fields again."""
    monkeypatch.setenv("FIELD_BOOTSTRAP_ENABLED", "true")
    monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", TENANT)
    once = AsyncMock(return_value={"claimed": 0, "errors": 0})
    monkeypatch.setattr(runtime, "run_field_bootstrap_once", once)
    await runtime.run_tenant(TENANT)
    limits = once.await_args.kwargs
    assert limits["batch_size"] >= 10 and 0 < limits["budget_seconds"] < 60


@pytest.fixture
async def pg_store(monkeypatch):
    import asyncpg
    from api import weather_automation

    dsn = os.getenv("M4_TEST_DATABASE_URL")
    if not dsn:
        if os.getenv("M4_REQUIRE_PG16") == "1":
            pytest.fail("M4_REQUIRE_PG16=1 requires M4_TEST_DATABASE_URL")
        pytest.skip("local M4 database required")
    assert urlparse(dsn).hostname in ("127.0.0.1", "localhost", "::1")
    admin = await asyncpg.connect(dsn)
    schema = "adv_" + uuid4().hex
    role = "role_" + schema
    owner = "owner_" + schema
    try:
        await admin.execute(f"""CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
          CREATE ROLE {role} NOSUPERUSER NOBYPASSRLS NOLOGIN;
          CREATE ROLE {owner} NOSUPERUSER NOBYPASSRLS NOLOGIN;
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
        # M4 builds one isolated schema per test. Install the real v343 registration
        # function in it, without replacing public objects or giving the worker DML.
        migration = (ROOT / "migrations/v343_weather_owner_commands.sql").read_text()
        registration = migration.split("SET LOCAL ROLE sahool_weather_registration_owner;", 1)[
            1
        ].split("RESET ROLE;", 1)[0]
        async with admin.transaction():
            await admin.execute(f"""
                REVOKE INSERT, UPDATE ON weather_automation_locations FROM {role};
                GRANT USAGE, CREATE ON SCHEMA {schema} TO {owner};
                GRANT SELECT(field_id, tenant_id) ON fields TO {owner};
                GRANT INSERT(location_key, lat, lon, field_id) ON weather_automation_locations TO {owner};
                SET LOCAL ROLE {owner};
            """)
            await admin.execute(registration.replace("public.", f"{schema}."))
            await admin.execute(
                f"GRANT EXECUTE ON FUNCTION {schema}.weather_register_cell(text,float8,float8,text) TO {role}"
            )
        monkeypatch.setattr(
            weather_automation,
            "_REGISTER_CELL_SQL",
            weather_automation._REGISTER_CELL_SQL.replace("public.", f"{schema}."),
        )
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
        await admin.execute(
            f"DROP SCHEMA IF EXISTS {schema} CASCADE; DROP ROLE IF EXISTS {role}, {owner}"
        )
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


async def _one_admission(monkeypatch, scoped, send):
    async with scoped(TENANT) as conn:
        await recovery.record_cdse_admission(conn, TENANT, "f", 7, GEOM)
    monkeypatch.setattr(
        imagery_automation.imagery_automation, "trigger_field_imagery_processing", send
    )


@pytest.mark.asyncio
async def test_pg_an_admission_being_claimed_is_passed_over(monkeypatch, pg_store):
    """The second worker neither waits for the first one's claim nor takes the same admission."""
    admin, scoped = pg_store
    send = AsyncMock(return_value={"queued": True, "durable": True, "job_id": "cdseq_one"})
    await _one_admission(monkeypatch, scoped, send)
    claimed, finish = asyncio.Event(), asyncio.Event()
    boundary = runtime.boundary

    async def held(*args):
        claimed.set()
        await finish.wait()  # the claim's transaction is still open
        return await boundary(*args)

    monkeypatch.setattr(runtime, "boundary", held)
    first = asyncio.create_task(recovery.recover_cdse_admission(TENANT))
    try:
        await asyncio.wait_for(claimed.wait(), 10)
        await asyncio.wait_for(recovery.recover_cdse_admission(TENANT), 5)
        send.assert_not_awaited()
    finally:
        finish.set()
        await asyncio.wait_for(first, 10)
    send.assert_awaited_once()
    assert await admin.fetchval("SELECT status FROM processing_jobs") == "completed"


@pytest.mark.asyncio
async def test_pg_a_worker_whose_lease_is_over_saves_nothing(monkeypatch, pg_store):
    admin, scoped = pg_store
    left = []

    async def too_slow(**_):
        # A worker that dies here holds the field back for the rest of its lease, no longer.
        left.append(
            await admin.fetchval(
                "SELECT (result->>'due')::timestamptz - clock_timestamp() FROM processing_jobs"
            )
        )
        # Over, though it ended after the admission was asked for.
        await admin.execute(
            "UPDATE processing_jobs SET result=result||"
            "jsonb_build_object('due',created_at+interval '1 microsecond')"
        )
        return {"queued": True, "durable": True, "job_id": "cdseq_late"}

    await _one_admission(monkeypatch, scoped, too_slow)
    with pytest.raises(RuntimeError, match="admission_lease_lost"):
        await recovery.recover_cdse_admission(TENANT)
    row = await admin.fetchrow("SELECT status,result FROM processing_jobs")
    assert row["status"] == "running" and "raster_job_id" not in json.loads(row["result"])
    assert timedelta(minutes=1) < left[0] <= timedelta(minutes=2)


@pytest.mark.asyncio
async def test_pg_a_worker_does_not_save_over_the_one_that_followed_it(monkeypatch, pg_store):
    """The lease of the second is alive. Only its token says that the row is no more the first's."""
    admin, scoped = pg_store
    followed, finish, second = asyncio.Event(), asyncio.Event(), []

    async def send(**_):
        if second:
            followed.set()
            await finish.wait()
            return {"queued": True, "durable": True, "job_id": "cdseq_second"}
        await admin.execute(
            "UPDATE processing_jobs SET result=result||jsonb_build_object('due',now()-interval '1s')"
        )
        second.append(asyncio.create_task(recovery.recover_cdse_admission(TENANT)))
        await asyncio.wait_for(followed.wait(), 10)
        return {"queued": True, "durable": True, "job_id": "cdseq_first"}

    await _one_admission(monkeypatch, scoped, send)
    try:
        with pytest.raises(RuntimeError, match="admission_lease_lost"):
            await recovery.recover_cdse_admission(TENANT)
    finally:
        finish.set()
        for task in second:
            await asyncio.wait_for(task, 10)
    row = await admin.fetchrow("SELECT status,result FROM processing_jobs")
    assert row["status"] == "completed"
    assert json.loads(row["result"])["raster_job_id"] == "cdseq_second"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("switch", "tenants", "prepared"),
    [("true", TENANT, True), ("false", TENANT, False), ("", TENANT, False), ("true", OTHER, False)],
    ids=["on", "off", "unset", "another-tenant"],
)
async def test_pg_a_new_field_is_prepared_where_it_is_switched_on(
    monkeypatch, pg_store, switch, tenants, prepared
):
    admin, scoped = pg_store
    await admin.execute("ALTER TABLE fields ADD created_at timestamptz DEFAULT now()")
    tracked = AsyncMock(return_value={"imagery": True, "weather": False})
    monkeypatch.setattr(imagery_automation, "register_field_tracking_intents", tracked)
    monkeypatch.setenv("FIELD_BOOTSTRAP_ENABLED", switch)
    monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", tenants)
    async with scoped(TENANT) as conn:
        said = await runtime.register_field_creation_intents(
            conn, tenant_id=TENANT, field_id="f", geometry=GEOM, lat=None, lon=None
        )
    assert said == {"imagery": True, "weather": False, "bootstrap": prepared}
    assert await admin.fetchval("SELECT count(*) FROM processing_jobs") == int(prepared)


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant", [TENANT, OTHER], ids=["listed", "not-listed"])
async def test_a_saved_field_asks_for_its_images_by_one_road(monkeypatch, tenant):
    """The recorded admission where the tenant is listed, else the request of before."""
    recover, direct = AsyncMock(), AsyncMock(return_value={"queued": True})
    monkeypatch.setattr(recovery, "recover_cdse_admission", recover)
    monkeypatch.setattr(
        imagery_automation.imagery_automation, "trigger_field_imagery_processing", direct
    )
    monkeypatch.setenv(recovery.CDSE_RECOVERY_FLAG, "true")
    monkeypatch.setenv("FIELD_BOOTSTRAP_TENANTS", TENANT)
    await imagery_automation._kick_imagery_processing(
        field_id="f", tenant_id=tenant, geometry=GEOM, reason="field.created", geometry_revision=7
    )
    if tenant == TENANT:
        recover.assert_awaited_once_with(TENANT, field_id="f", revision=7)
        direct.assert_not_awaited()
    else:
        recover.assert_not_awaited()
        assert direct.await_args.kwargs["geometry_revision"] == 7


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


@pytest.mark.asyncio
async def test_pg_fields_that_stay_incomplete_do_not_hide_the_others(monkeypatch, pg_store):
    """Six passes of two jobs: every one of six fields gets its turn, the longest wait first."""
    from datetime import UTC, datetime

    admin, scoped = pg_store
    monkeypatch.setenv("FIELD_BOOTSTRAP_ENABLED", "true")
    monkeypatch.setattr(runtime, "_PASS_JOBS", 2)
    fields = [f"f{n}" for n in range(6)]
    for field in fields:
        await admin.execute(
            "INSERT INTO fields VALUES ($1,$2,$3,16,44)", TENANT, field, json.dumps(GEOM)
        )
        async with scoped(TENANT) as conn:
            await runtime.enqueue_field_bootstrap(
                conn,
                tenant_id=TENANT,
                field_id=field,
                geometry=GEOM,
                created_at=datetime(2025, 1, 1, tzinfo=UTC),
            )
    served = []

    async def busy(self, req, previous):
        if req["step"] == "soil":
            served.append(req["field_id"])
        raise OwnerBusy()

    monkeypatch.setattr(runtime.Owners, "handle", busy)
    for _ in range(6):
        await runtime.run_tenant(TENANT)
        # Five minutes pass: what was put off is due again, in the order it was put off.
        await admin.execute(
            """UPDATE processing_jobs SET result=jsonb_set(jsonb_set(result,'{journal,next_attempt_at}',
                 to_jsonb(to_char((result->'journal'->>'next_attempt_at')::timestamptz
                   AT TIME ZONE 'UTC' - interval '301 seconds','YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"'))),
                 '{journal,steps,soil,next_attempt_at}','null')
               WHERE result->'journal'->>'next_attempt_at' > '2025-02'"""
        )
    assert served == fields * 2


@pytest.mark.asyncio
async def test_pg_a_pass_out_of_time_claims_nothing_more(monkeypatch, pg_store):
    from datetime import UTC, datetime
    from functools import partial

    admin, scoped = pg_store
    monkeypatch.setenv("FIELD_BOOTSTRAP_ENABLED", "true")
    async with scoped(TENANT) as conn:
        await runtime.enqueue_field_bootstrap(
            conn,
            tenant_id=TENANT,
            field_id="f",
            geometry=GEOM,
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
        )
    result = await runtime.run_field_bootstrap_once(
        connection_factory=partial(scoped, TENANT),
        tenant_id=TENANT,
        handlers={},
        load_current_geometry_digest=AsyncMock(),
        budget_seconds=0,
    )
    assert result["claimed"] == 0
    assert await admin.fetchval("SELECT status FROM processing_jobs") == "pending"
