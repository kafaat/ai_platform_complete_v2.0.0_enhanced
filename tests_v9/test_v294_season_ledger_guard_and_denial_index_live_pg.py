"""v294 on the migrated schema: the seasons delete guard (DATA-02) and the denial index (DATA-05).

Runs only against a database that carries the migration manifest. Single-session cases roll
back their transaction; concurrency cases use explicit READ COMMITTED transactions and clean
up their committed rows.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

try:
    import asyncpg
except ImportError:  # pragma: no cover
    asyncpg = None

ROOT = Path(__file__).resolve().parents[1]
ADMIN_DSN = (os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv("TEST_DATABASE_URL") or "").strip()
TRIGGER = "trg_seasons_refuse_delete_with_ledger_history"
INDEX = "idx_audit_log_tenant_denial_recent"


def _why() -> str:
    if asyncpg is None:
        return "asyncpg is not installed"
    if not ADMIN_DSN:
        return "no TEST_DATABASE_ADMIN_URL / TEST_DATABASE_URL"

    async def probe():
        conn = await asyncpg.connect(ADMIN_DSN)
        try:
            return await conn.fetchval("SELECT to_regclass('public.seasons') IS NOT NULL")
        finally:
            await conn.close()

    try:
        return "" if asyncio.run(probe()) else "database is not migrated (no public.seasons)"
    except Exception as exc:  # noqa: BLE001 - an unreachable database is a declared skip
        return f"database unreachable: {type(exc).__name__}"


_WHY = _why()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"),
]


class Rollback(Exception):
    pass


def _in_rolled_back_transaction(body):
    async def scenario():
        conn = await asyncpg.connect(ADMIN_DSN)
        try:
            with pytest.raises(Rollback):
                async with conn.transaction():
                    await body(conn)
                    raise Rollback
        finally:
            await conn.close()

    asyncio.run(scenario())


async def _field_with_season(conn, tenant: str) -> tuple[str, str]:
    tag = uuid.uuid4().hex[:10]
    field_id, season_id = f"v294-f-{tag}", f"v294-s-{tag}"
    await conn.execute(
        "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)", field_id, tenant
    )
    await conn.execute(
        "INSERT INTO seasons (season_id, tenant_id, field_id, crops, status)"
        " VALUES ($1, $2::uuid, $3, '[]'::jsonb, 'planned')",
        season_id,
        tenant,
        field_id,
    )
    return field_id, season_id


async def _budget_line(conn, tenant: str, season_id: str) -> None:
    await conn.execute(
        "INSERT INTO farm_season_budget_lines"
        " (budget_line_id, tenant_id, season_id, category, planned_cost, currency)"
        " VALUES ($1, $2::uuid, $3, 'seed', 10, 'USD')",
        f"v294-b-{uuid.uuid4().hex[:10]}",
        tenant,
        season_id,
    )


def test_the_migrated_schema_carries_the_trigger_and_the_partial_index():
    async def body(conn):
        assert await conn.fetchval(
            "SELECT 1 FROM pg_trigger WHERE tgname = $1 AND tgrelid = 'public.seasons'::regclass"
            " AND NOT tgisinternal",
            TRIGGER,
        )
        definition = await conn.fetchval(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = $1", INDEX
        )
        assert definition is not None
        assert "(tenant_id, created_at DESC, id DESC)" in definition
        assert "WHERE" in definition and "denial:%" in definition

    _in_rolled_back_transaction(body)


def test_deleting_a_field_whose_season_has_ledger_rows_is_refused_by_the_database():
    async def body(conn):
        tenant = str(uuid.uuid4())
        field_id, season_id = await _field_with_season(conn, tenant)
        await _budget_line(conn, tenant, season_id)
        with pytest.raises(asyncpg.ForeignKeyViolationError) as refused:
            async with conn.transaction():
                await conn.execute("DELETE FROM fields WHERE field_id = $1", field_id)
        assert refused.value.table_name == "farm_season_budget_lines"
        # A direct season delete is the same refusal, not only the cascade.
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            async with conn.transaction():
                await conn.execute("DELETE FROM seasons WHERE season_id = $1", season_id)
        assert (
            await conn.fetchval("SELECT count(*) FROM seasons WHERE season_id = $1", season_id) == 1
        )
        assert await conn.fetchval("SELECT count(*) FROM fields WHERE field_id = $1", field_id) == 1

    _in_rolled_back_transaction(body)


def test_the_refusal_becomes_the_field_routes_409_naming_the_ledger_table():
    sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))
    import api.main  # noqa: F401 - routers are imported through the app
    from api.field_context import protected_reference_conflict

    async def body(conn):
        tenant = str(uuid.uuid4())
        field_id, season_id = await _field_with_season(conn, tenant)
        await _budget_line(conn, tenant, season_id)
        try:
            async with conn.transaction():
                await conn.execute("DELETE FROM fields WHERE field_id = $1", field_id)
        except asyncpg.PostgresError as exc:
            conflict = protected_reference_conflict(exc, "حذف الحقل")
        else:
            conflict = None
        assert conflict is not None and conflict.status_code == 409
        assert "farm_season_budget_lines" in conflict.detail

    _in_rolled_back_transaction(body)


def test_a_field_without_ledger_history_still_deletes_with_its_seasons():
    async def body(conn):
        tenant = str(uuid.uuid4())
        field_id, season_id = await _field_with_season(conn, tenant)
        await conn.execute("DELETE FROM fields WHERE field_id = $1", field_id)
        assert (
            await conn.fetchval("SELECT count(*) FROM seasons WHERE season_id = $1", season_id) == 0
        )

    _in_rolled_back_transaction(body)


def test_another_tenants_ledger_row_with_the_same_season_id_does_not_block():
    async def body(conn):
        tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
        field_id, season_id = await _field_with_season(conn, tenant)
        await conn.execute(
            "INSERT INTO farm_season_projects (season_id, tenant_id, name, status)"
            " VALUES ($1, $2::uuid, 'other tenant project', 'active')",
            f"{season_id}-x",
            other,
        )
        await _budget_line(conn, other, f"{season_id}-x")
        await conn.execute("DELETE FROM fields WHERE field_id = $1", field_id)

    _in_rolled_back_transaction(body)


def test_a_season_id_still_carried_by_a_season_project_is_not_an_orphan():
    async def body(conn):
        tenant = str(uuid.uuid4())
        field_id, season_id = await _field_with_season(conn, tenant)
        await conn.execute(
            "INSERT INTO farm_season_projects (season_id, tenant_id, name, status)"
            " VALUES ($1, $2::uuid, 'same id project', 'active')",
            season_id,
            tenant,
        )
        await _budget_line(conn, tenant, season_id)
        await conn.execute("DELETE FROM fields WHERE field_id = $1", field_id)
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM farm_season_budget_lines WHERE season_id = $1", season_id
            )
            == 1
        )

    _in_rolled_back_transaction(body)


def test_the_guard_reads_ledger_rows_under_rls_and_restores_the_callers_tenant():
    async def body(conn):
        tenant, caller = str(uuid.uuid4()), str(uuid.uuid4())
        field_id, season_id = await _field_with_season(conn, tenant)
        await _budget_line(conn, tenant, season_id)
        role = f"v294_rls_{uuid.uuid4().hex[:10]}"
        await conn.execute(
            f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
            f'GRANT USAGE ON SCHEMA public TO "{role}";'
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}";'
        )
        await conn.execute(f'SET LOCAL ROLE "{role}"')
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            async with conn.transaction():
                await conn.execute("DELETE FROM seasons WHERE season_id = $1", season_id)
        assert await conn.fetchval("SELECT current_setting('app.current_tenant', true)") == tenant
        # Another tenant's context cannot see the season at all: nothing deleted, no error.
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", caller)
        assert (
            await conn.execute("DELETE FROM seasons WHERE season_id = $1", season_id) == "DELETE 0"
        )
        assert await conn.fetchval("SELECT current_setting('app.current_tenant', true)") == caller

    _in_rolled_back_transaction(body)


def test_the_denial_page_is_read_from_the_partial_index_in_order_without_a_sort():
    async def body(conn):
        tenant = str(uuid.uuid4())
        await conn.execute(
            "INSERT INTO audit_log (action, details, tenant_id, created_at)"
            " SELECT CASE WHEN g % 10 = 0 THEN 'denial:farm_scope' ELSE 'login' END, g::text,"
            # A small tenant in a long mixed log: 300 denials among 60,000 rows of other tenants.
            " CASE WHEN g % 200 = 0 THEN $1::uuid ELSE gen_random_uuid() END,"
            " now() - make_interval(secs => g / 7) FROM generate_series(1, 60000) g",
            tenant,
        )
        await conn.execute("ANALYZE audit_log")
        # The witness is the index's ability to serve the order; the planner's cost choice
        # between it and a bitmap+sort depends on settings and is measured in the evidence file.
        await conn.execute("SET LOCAL enable_bitmapscan = off")
        await conn.execute("SET LOCAL enable_seqscan = off")
        query = (
            "SELECT id FROM audit_log WHERE tenant_id = $1::uuid AND action LIKE 'denial:%'"
            " ORDER BY created_at DESC, id DESC LIMIT 200"
        )
        plan = "\n".join(r[0] for r in await conn.fetch("EXPLAIN " + query, tenant))
        assert INDEX in plan, plan
        assert "Sort" not in plan, plan
        got = [r["id"] for r in await conn.fetch(query, tenant)]
        await conn.execute("SET LOCAL enable_indexscan = off")
        await conn.execute("SET LOCAL enable_seqscan = on")
        assert got == [r["id"] for r in await conn.fetch(query, tenant)]
        assert len(got) == 200

    _in_rolled_back_transaction(body)


def _two_sessions(body):
    """Two database sessions; each racing transaction selects and verifies READ COMMITTED."""

    async def scenario():
        a, b = await asyncpg.connect(ADMIN_DSN), await asyncpg.connect(ADMIN_DSN)
        tenant = str(uuid.uuid4())
        field_id, season_id = await _field_with_season(a, tenant)
        tasks = []

        def spawn(coroutine):
            task = asyncio.create_task(coroutine)
            tasks.append(task)
            return task

        try:
            await body(a, b, tenant, field_id, season_id, spawn)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            try:
                if tasks:
                    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
            finally:
                try:
                    await asyncio.gather(a.close(timeout=5), b.close(timeout=5))
                finally:
                    cleanup = await asyncpg.connect(ADMIN_DSN, timeout=5)
                    try:
                        await cleanup.execute(
                            "DELETE FROM farm_season_budget_lines WHERE tenant_id = $1::uuid",
                            tenant,
                            timeout=5,
                        )
                        await cleanup.execute(
                            "DELETE FROM fields WHERE tenant_id = $1::uuid", tenant, timeout=5
                        )
                    finally:
                        await cleanup.close(timeout=5)

    asyncio.run(scenario())


@asynccontextmanager
async def _read_committed(conn):
    async with conn.transaction(isolation="read_committed"):
        assert await conn.fetchval("SHOW transaction_isolation") == "read committed"
        yield


async def _season_locks(conn, tenant: str, season_id: str):
    """Observe this season's bigint advisory lock, not an unrelated wait in the session."""
    return await conn.fetch(
        "SELECT pid, mode, granted, pg_blocking_pids(pid) AS blocked_by FROM pg_locks"
        " CROSS JOIN (SELECT hashtextextended($1::text, 0) AS lock_key) AS expected"
        " WHERE locktype = 'advisory' AND objsubid = 1"
        " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
        " AND classid = ((lock_key >> 32) & 4294967295)::oid"
        " AND objid = (lock_key & 4294967295)::oid",
        f"sahool:season-ledger:{tenant}:{season_id}",
        timeout=5,
    )


async def _wait_until_season_lock_blocks(task, waiter, holder, tenant, season_id, *, mode):
    deadline = asyncio.get_running_loop().time() + 10
    waiter_pid, holder_pid = waiter.get_server_pid(), holder.get_server_pid()
    holder_mode = "ShareLock" if mode == "ExclusiveLock" else "ExclusiveLock"
    while True:
        locks = [dict(row) for row in await _season_locks(holder, tenant, season_id)]
        held = any(
            row["pid"] == holder_pid and row["granted"] and row["mode"] == holder_mode
            for row in locks
        )
        waiting = any(
            row["pid"] == waiter_pid
            and not row["granted"]
            and row["mode"] == mode
            and holder_pid in row["blocked_by"]
            for row in locks
        )
        if held and waiting:
            assert not task.done(), f"the waiter completed while its lock was ungranted: {locks}"
            return
        if task.done():
            task.result()  # Propagate its actual error instead of reporting it as a missing lock.
            pytest.fail(f"the waiter completed without the expected advisory wait: {locks}")
        if asyncio.get_running_loop().time() >= deadline:
            pytest.fail(f"did not observe {mode} waiting on {holder_mode}: {locks}")
        await asyncio.sleep(0.01)


async def _orphans(conn, tenant: str) -> int:
    return await conn.fetchval(
        "SELECT count(*) FROM farm_season_budget_lines l WHERE l.tenant_id = $1::uuid"
        " AND NOT EXISTS (SELECT 1 FROM seasons s WHERE s.season_id = l.season_id)",
        tenant,
    )


def test_a_ledger_insert_still_open_makes_the_field_deletion_wait_and_then_refuses_it():
    """Review DATA-02: the insert was open, the deletion did not see it, and both committed."""
    sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))
    from api.field_context import delete_field_row
    from fastapi import HTTPException

    async def body(a, b, tenant, field_id, season_id, spawn):
        async def delete():
            async with _read_committed(a):
                await delete_field_row(a, field_id, "حذف الحقل")

        async with _read_committed(b):
            await _budget_line(b, tenant, season_id)  # not committed yet
            deleting = spawn(delete())
            await _wait_until_season_lock_blocks(
                deleting, a, b, tenant, season_id, mode="ExclusiveLock"
            )
        with pytest.raises(HTTPException) as refused:
            await asyncio.wait_for(deleting, 15)
        assert refused.value.status_code == 409
        assert "farm_season_budget_lines" in refused.value.detail
        assert await a.fetchval("SELECT count(*) FROM seasons WHERE season_id = $1", season_id) == 1
        assert await _orphans(a, tenant) == 0

    _two_sessions(body)


def test_a_field_deletion_still_open_makes_the_ledger_insert_wait_and_then_refuses_it():
    async def body(a, b, tenant, field_id, season_id, spawn):
        async def insert():
            async with _read_committed(b):
                await _budget_line(b, tenant, season_id)

        async with _read_committed(a):
            await a.execute("DELETE FROM fields WHERE field_id = $1", field_id)  # not committed yet
            inserting = spawn(insert())
            await _wait_until_season_lock_blocks(
                inserting, b, a, tenant, season_id, mode="ShareLock"
            )
        with pytest.raises(asyncpg.ForeignKeyViolationError, match="season_not_found_for_tenant"):
            await asyncio.wait_for(inserting, 15)
        assert await _orphans(a, tenant) == 0
        assert (
            await a.fetchval(
                "SELECT count(*) FROM farm_season_budget_lines WHERE tenant_id = $1::uuid", tenant
            )
            == 0
        )

    _two_sessions(body)


def test_a_rolled_back_deletion_lets_the_waiting_ledger_insert_through():
    async def body(a, b, tenant, field_id, season_id, spawn):
        async def insert():
            async with _read_committed(b):
                await _budget_line(b, tenant, season_id)

        with pytest.raises(Rollback):
            async with _read_committed(a):
                await a.execute("DELETE FROM fields WHERE field_id = $1", field_id)
                inserting = spawn(insert())
                await _wait_until_season_lock_blocks(
                    inserting, b, a, tenant, season_id, mode="ShareLock"
                )
                raise Rollback
        await asyncio.wait_for(inserting, 15)
        assert await _orphans(a, tenant) == 0

    _two_sessions(body)


def test_two_open_ledger_writes_hold_shared_locks_without_blocking_each_other():
    async def body(a, b, tenant, field_id, season_id, _spawn):
        async with _read_committed(a):
            await _budget_line(a, tenant, season_id)
            async with _read_committed(b):
                # The first write is still uncommitted when the second takes the same lock.
                await asyncio.wait_for(_budget_line(b, tenant, season_id), 5)
                locks = await _season_locks(a, tenant, season_id)
                granted = {(row["pid"], row["mode"]) for row in locks if row["granted"]}
                assert (a.get_server_pid(), "ShareLock") in granted
                assert (b.get_server_pid(), "ShareLock") in granted
                assert all(row["granted"] for row in locks)
        assert (
            await a.fetchval(
                "SELECT count(*) FROM farm_season_budget_lines WHERE tenant_id = $1::uuid", tenant
            )
            == 2
        )
        assert await _orphans(a, tenant) == 0

    _two_sessions(body)
