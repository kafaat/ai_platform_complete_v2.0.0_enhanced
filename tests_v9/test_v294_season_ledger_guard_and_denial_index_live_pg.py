"""v294 on the migrated schema: the seasons delete guard (DATA-02) and the denial index (DATA-05).

Runs only against a database that carries the migration manifest. Every case runs inside a
transaction that is rolled back.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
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
