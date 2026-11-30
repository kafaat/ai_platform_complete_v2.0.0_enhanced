"""DATA-02 — deleting a field must not orphan the ledger rows that name its seasons.

Runs the real ``api.field_context.delete_field_row`` on a real PostgreSQL, in a private schema
holding the relevant shape of the source migrations: ``seasons`` cascades with ``fields``
(v32/v47), and the ledger's ``season_id`` has no foreign key (v281 uses an INSERT/UPDATE
trigger). It is not a certification of the full MANIFEST.

Requires ``TEST_DATABASE_ADMIN_URL`` (or ``TEST_DATABASE_URL``); a missing database is a
declared skip, not a pass.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

try:
    import asyncpg
except ImportError:  # pragma: no cover - driver presence is environment-dependent
    asyncpg = None

DSN = (os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv("TEST_DATABASE_URL") or "").strip()

_SCHEMA_SQL = """
CREATE TABLE fields (field_id varchar(50) PRIMARY KEY, name text);
CREATE TABLE seasons (
    season_id varchar(50) PRIMARY KEY,
    field_id varchar(50) NOT NULL REFERENCES fields(field_id) ON DELETE CASCADE,
    status text NOT NULL
);
CREATE TABLE farm_operation_ledger (operation_id text PRIMARY KEY, season_id text);
CREATE TABLE farm_revenue_records (revenue_id text PRIMARY KEY, season_id text);
"""


def _run(scenario):
    if asyncpg is None or not DSN:
        pytest.skip("declared skip (not a pass): no live PostgreSQL DSN")

    async def _wrapped():
        conn = await asyncpg.connect(DSN)
        schema = "data02_" + uuid.uuid4().hex[:12]
        try:
            await conn.execute(f'CREATE SCHEMA "{schema}"')
            await conn.execute(f'SET search_path TO "{schema}"')
            await conn.execute(_SCHEMA_SQL)
            await conn.execute("INSERT INTO fields VALUES ('f_a', 'A'), ('f_b', 'B')")
            await conn.execute(
                "INSERT INTO seasons VALUES ('s_a', 'f_a', 'closed'), ('s_b', 'f_b', 'closed')"
            )
            return await scenario(conn)
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.close()

    return asyncio.run(_wrapped())


def test_a_field_whose_closed_season_has_ledger_rows_is_refused_409_and_nothing_is_deleted():
    from api import field_context
    from fastapi import HTTPException

    async def scenario(conn):
        await conn.execute(
            "INSERT INTO farm_operation_ledger VALUES ('op1', 's_a'), ('op2', 's_a')"
        )
        with pytest.raises(HTTPException) as caught:
            async with conn.transaction():
                await field_context.delete_field_row(conn, "f_a", "حذف الحقل")
        assert caught.value.status_code == 409, caught.value.detail
        assert "farm_operation_ledger" in caught.value.detail
        assert await conn.fetchval("SELECT count(*) FROM fields WHERE field_id = 'f_a'") == 1
        assert await conn.fetchval("SELECT count(*) FROM seasons WHERE season_id = 's_a'") == 1
        orphans = await conn.fetchval(
            "SELECT count(*) FROM farm_operation_ledger o"
            " WHERE NOT EXISTS (SELECT 1 FROM seasons s WHERE s.season_id = o.season_id)"
        )
        assert orphans == 0

    _run(scenario)


def test_every_present_ledger_table_protects_the_season_and_absent_ones_are_skipped():
    from api import field_context
    from fastapi import HTTPException

    async def scenario(conn):
        # Only two of the seven v281 tables exist in this schema; the other five are absent.
        await conn.execute("INSERT INTO farm_revenue_records VALUES ('rev1', 's_a')")
        with pytest.raises(HTTPException) as caught:
            async with conn.transaction():
                await field_context.delete_field_row(conn, "f_a", "دمج الحقول")
        assert caught.value.status_code == 409
        assert "farm_revenue_records" in caught.value.detail
        assert "دمج الحقول" in caught.value.detail

    _run(scenario)


def test_a_field_without_ledger_history_is_still_deleted_with_its_seasons():
    from api import field_context

    async def scenario(conn):
        await conn.execute("INSERT INTO farm_operation_ledger VALUES ('op1', 's_a')")
        async with conn.transaction():
            await field_context.delete_field_row(conn, "f_b", "حذف الحقل")
        assert await conn.fetchval("SELECT count(*) FROM fields WHERE field_id = 'f_b'") == 0
        assert await conn.fetchval("SELECT count(*) FROM seasons WHERE season_id = 's_b'") == 0
        # The other field's history is untouched.
        assert await conn.fetchval("SELECT count(*) FROM farm_operation_ledger") == 1

    _run(scenario)


def test_the_guarded_tables_are_exactly_the_v281_trigger_tables():
    from api import field_context

    migration = (
        Path(__file__).resolve().parents[1] / "migrations" / "v281_farm_ledger_season_reference.sql"
    ).read_text(encoding="utf-8")
    for table in field_context.LEDGER_SEASON_TABLES:
        assert f"'{table}'" in migration, table
    assert len(field_context.LEDGER_SEASON_TABLES) == 7
