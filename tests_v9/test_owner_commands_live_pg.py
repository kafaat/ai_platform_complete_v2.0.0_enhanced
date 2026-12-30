"""Run the delegated v307 writers and service jobs against real PostgreSQL.

The scratch role, scoped records and all grants roll back with the outer test
transaction. No simulated dispatch is visible to another session or worker.
"""

from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager, nullcontext
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from live_connection import rolled_back_connection

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
asyncpg = pytest.importorskip("asyncpg")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/sahool-platform"))


@asynccontextmanager
async def _transaction(*, admin=False):
    env = "TEST_DATABASE_ADMIN_URL" if admin else "TEST_DATABASE_URL"
    dsn = os.getenv(env) or os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip(f"requires migrated test database {env}")
    if not admin:
        async with rolled_back_connection() as db:
            yield db
        return
    db = await asyncpg.connect(dsn)
    tx = db.transaction()
    await tx.start()
    try:
        if not os.getenv(env) and not await db.fetchval(
            "SELECT rolsuper FROM pg_roles WHERE rolname=current_user"
        ):
            pytest.skip("needs TEST_DATABASE_ADMIN_URL to create isolated test roles")
        yield db
    finally:
        await tx.rollback()
        await db.close()


@asynccontextmanager
async def _caller(*, authorized=True):
    async with _transaction(admin=True) as db:
        # Simulate an actual restricted login. SET ROLE alone would still allow
        # the parent session's superuser to change into any role in the cluster.
        role = "producer_" + uuid4().hex
        await db.execute(f"CREATE ROLE {role} NOSUPERUSER NOBYPASSRLS NOINHERIT")
        await db.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
        await db.execute(f"GRANT SELECT, INSERT ON autonomous_execution_plan TO {role}")
        await db.execute(
            f"GRANT SELECT ON actuator_command_outbox,iot_command_dispatch,field_state_snapshots TO {role}"
        )
        if authorized:
            await db.execute(f"GRANT sahool_r27_call_platform TO {role}")
        await db.execute(f"SET LOCAL SESSION AUTHORIZATION {role}")
        assert await db.fetchval("SELECT session_user") == role
        for table in ("field_state_snapshots", "actuator_command_outbox", "iot_command_dispatch"):
            assert not await db.fetchval(
                "SELECT has_any_column_privilege($1::text,'INSERT,UPDATE')", table
            )
        tenant, field = uuid4(), uuid4()
        await db.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
        pool = SimpleNamespace(acquire=lambda: nullcontext(db))
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(db_pool=pool)),
            headers={"x-tenant-id": str(tenant)},
        )
        yield db, request, tenant, field, role


def _plan(tenant, field):
    return {
        "tenant_id": str(tenant),
        "field_id": str(field),
        "mode": "shadow",
        "status": "planned",
        "recommendation_id": "rec",
        "source_state_id": "sample",
        "execution_id": "simulation",
        "commands": [
            {
                "idempotency_key": str(uuid4()),
                "command_id": str(uuid4()),
                "actuator_type": "test",
                "protocol": "simulated",
                "target_id": "training",
                "command": {"simulation": True},
            }
        ],
    }


async def test_snapshot_routine_restores_original_role_and_refuses_foreign_context():
    from api.event_replay import EventReplay, ReconstructedState, SnapshotCursor
    from api.owner_commands import platform_caller

    async with _caller() as (db, _, tenant, field, role):
        replay = EventReplay(SimpleNamespace(_acquire=lambda: nullcontext(db)))
        state = ReconstructedState(entity_type="field", entity_id=str(field))
        cursor = SnapshotCursor(None, "2026-12-20T06:00:00+03:00", None, 1)
        await replay.save_snapshot(str(tenant), state, cursor)
        await replay.save_snapshot(str(tenant), state, cursor)
        assert (
            await db.fetchval(
                "SELECT count(*) FROM field_state_snapshots WHERE tenant_id=$1", tenant
            )
            == 1
        )
        with pytest.raises(PermissionError, match="tenant_mismatch"):
            await replay.save_snapshot(str(uuid4()), state, cursor)
        with pytest.raises(asyncpg.DivisionByZeroError):
            async with platform_caller(db, tenant):
                await db.fetchval("SELECT 1 / 0")
        assert await db.fetchval("SELECT current_user") == role


async def test_producer_uses_owner_receipts_and_does_not_reopen_a_dispatch():
    from api.phase_runtime_store import persist_iot_dispatch_batch, persist_phase9_plan
    from fastapi import HTTPException

    async with _caller() as (db, request, tenant, field, role):
        plan = _plan(tenant, field)
        first = await persist_phase9_plan(request, plan)
        assert first["persisted"] and first["commands"] == 1
        assert await persist_phase9_plan(request, plan) == first
        assert (
            await db.fetchval(
                "SELECT count(*) FROM autonomous_execution_plan WHERE tenant_id=$1", tenant
            )
            == 1
        )
        with pytest.raises(HTTPException, match="command_identity_conflict"):
            await persist_phase9_plan(request, {**plan, "field_id": str(uuid4())})
        result = {
            **plan["commands"][0],
            "envelope_id": "test-envelope",
            "status": "blocked",
            "physical_effect": False,
            "reason": "simulation",
        }
        batch = {"dispatch_batch_id": "acceptance", "results": [result]}
        assert (await persist_iot_dispatch_batch(request, plan, batch))["rows"] == 1
        retry = {**batch, "results": [{**result, "status": "simulated"}]}
        await persist_iot_dispatch_batch(request, plan, retry)
        assert (
            await db.fetchval("SELECT status FROM iot_command_dispatch WHERE tenant_id=$1", tenant)
            == "blocked"
        )
        with pytest.raises(HTTPException, match="command_identity_conflict"):
            await persist_iot_dispatch_batch(request, {**plan, "field_id": str(uuid4())}, batch)
        assert await db.fetchval("SELECT current_user") == role
        assert (
            await db.fetchval(
                "SELECT count(*) FROM actuator_command_outbox WHERE tenant_id=$1", tenant
            )
            == 1
        )


async def test_missing_caller_membership_leaves_no_orphan_plan():
    from api.phase_runtime_store import persist_phase9_plan

    async with _caller(authorized=False) as (db, request, tenant, field, role):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await persist_phase9_plan(request, _plan(tenant, field))
        assert await db.fetchval("SELECT current_user") == role
        assert not await db.fetchval(
            "SELECT count(*) FROM autonomous_execution_plan WHERE tenant_id=$1", tenant
        )


async def test_projection_fixture_cannot_clean_another_field_or_request():
    store = import_module("services.sahool-platform.workers.projection_fixture_store")
    async with _transaction() as db:
        t, q, f = uuid4(), uuid4(), uuid4()
        await db.execute("SELECT set_config('app.current_tenant',$1,true)", str(t))
        fixture = store.ProjectionFixture(t, q, f)
        payload = dict(
            tenant_id=str(t),
            field_id=str(f),
            season_id=f"live-{q}",
            status="blocked",
            operational_recommendation_allowed=False,
            limitations=["LIVE_GATE_FIXTURE"],
        )
        with pytest.raises(ValueError):
            await fixture.enqueue(db, {**payload, "field_id": str(uuid4())})
        await fixture.enqueue(db, payload)
        with pytest.raises(RuntimeError, match="scope_changed"):
            await store.ProjectionFixture(t, q, uuid4()).remove(db)
        await fixture.remove(db)


@pytest.fixture
async def soil_job_login(monkeypatch):
    """Use one restricted login for both concurrent sessions, without competing ACL writes."""
    from tests_v9.platform_test_login import create_platform_test_login

    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires migrated test database TEST_DATABASE_URL")
    db = await asyncpg.connect(dsn)
    try:
        elevated = await db.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        )
    finally:
        await db.close()
    if not elevated:
        yield
        return
    restricted, cleanup = await create_platform_test_login(dsn)
    try:
        monkeypatch.setenv("TEST_DATABASE_URL", restricted)
        yield
    finally:
        await cleanup()


@pytest.mark.usefixtures("soil_job_login")
async def test_soil_owner_serializes_batches_and_releases_tenant():
    store = import_module("services.soil-service.historical_reconciliation")
    async with _transaction() as db, _transaction() as other:
        original, t = str(uuid4()), str(uuid4())
        await db.execute("SELECT set_config('app.current_tenant',$1,true)", original)
        first, second = await store.reconcile_batch(db, t, 5)
        assert first.scanned == second.scanned == 0
        assert await db.fetchval("SELECT current_setting('app.current_tenant')") == original
        with pytest.raises(RuntimeError, match="in_progress"):
            await store.reconcile_batch(other, t, 5)
        await store.reconcile_batch(other, str(uuid4()), 5)


async def test_soil_owner_refuses_operator_bypass():
    store = import_module("services.soil-service.historical_reconciliation")
    async with _transaction(admin=True) as db:
        with pytest.raises(PermissionError, match="restricted_soil_job_role_required"):
            await store.reconcile_batch(db, str(uuid4()), 5)


async def test_learning_caller_has_receipts_but_no_direct_write_grants():
    from api.learning_owner import record_learning
    from api.owner_commands import platform_caller
    from fastapi import HTTPException

    async with _caller() as (db, _, tenant, field, role):
        for table in (
            "feature_set_specs",
            "training_datasets",
            "model_lifecycle_decisions",
            "scenario_runs",
            "feature_set_versions_runtime",
            "model_versions_runtime",
        ):
            assert not await db.fetchval(
                "SELECT has_any_column_privilege($1::text,'INSERT,UPDATE')", table
            )
        sig = "public.agriai_record_learning(uuid,text,jsonb)"
        assert not await db.fetchval("SELECT has_function_privilege($1::text,'EXECUTE')", sig)
        assert await db.fetchval(
            """SELECT bool_and(a.grantee IN ('sahool_agriai_learning_owner'::regrole,
                   'sahool_r27_call_platform'::regrole) AND NOT a.is_grantable)
                   FROM pg_proc p CROSS JOIN LATERAL aclexplode(p.proacl) a
                  WHERE p.oid=to_regprocedure($1::text)""",
            sig,
        )
        await db.execute("SELECT set_config('app.tenant_id',$1,true)", str(tenant))
        rec = {"scenario_id": "sample", "field_id": str(field), "crop": "wheat"}
        await record_learning(db, tenant, "scenario", rec)
        await record_learning(db, tenant, "scenario", {**rec, "projected": {"new": 0}})
        with pytest.raises(HTTPException, match="learning_identity_conflict"):
            await record_learning(db, tenant, "scenario", {**rec, "field_id": str(uuid4())})
        # The same artifact judged again on corrected data is the same model; another is not.
        model = {
            "model_id": "m",
            "model_name": "yield",
            "version": "v1",
            "task": "yield",
            "artifact_uri": "minio://fixture/m",
            "artifact_hash": "a" * 64,
            "dataset_version_id": "ds-1",
            "metrics": {"score": 1},
        }
        await record_learning(db, tenant, "model", model)
        again = {**model, "dataset_version_id": "ds-2", "feature_set_id": "fs", "status": "blocked"}
        await record_learning(db, tenant, "model", again)
        for other in (
            {"artifact_hash": "b" * 64},
            {"artifact_uri": "minio://fixture/other"},
            {"model_name": "other"},
            {"version": "v2"},
            {"task": "other"},
        ):
            with pytest.raises(HTTPException, match="learning_identity_conflict"):
                async with db.transaction():
                    await record_learning(db, tenant, "model", {**model, **other})
        with pytest.raises(HTTPException, match="learning_tenant_mismatch"):
            await record_learning(db, tenant, "scenario", {**rec, "tenant_id": str(uuid4())})
        await db.execute("SELECT set_config('app.tenant_id',$1,true)", str(uuid4()))
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with platform_caller(db, tenant):
                await db.fetchval(
                    """SELECT public.agriai_record_learning($1,'scenario','{"scenario_id":"foreign"}')""",
                    tenant,
                )
        assert await db.fetchval("SELECT current_user") == role


async def test_grant_probe_reports_reachable_privilege_and_disallows_bypass():
    from scripts.staging.verify_writer_boundaries import assess

    async with _caller() as (db, _, _, _, role):
        result = await assess(db, "sahool-platform", role, producers_only=True)
        assert result["status"] == "PASS", result
        assert not result["cutover_authorized"] and len(result["tables"]) == 23
        with pytest.raises(PermissionError):
            await assess(db, "sahool-platform", "different")
    async with _caller(authorized=False) as (db, _, _, _, role):
        blocked = await assess(db, "sahool-platform", role, producers_only=True)
        assert blocked["status"] == "HOLD"
        assert all("owner_call_unavailable" in r["blockers"] for r in blocked["tables"])
