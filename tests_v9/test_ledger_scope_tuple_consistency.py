"""DATA-03 — tenant-owned references must also agree with each other.

The ledger write checked field, season, farm and production unit one by one. Every id could
belong to the tenant while the tuple named field A with a season of field B. The decision is
a pure function; its loader is exercised on a real PostgreSQL (declared skip without one).
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

from core.farm_operations_ledger import ledger_scope_conflict, scope_conflict  # noqa: E402

NONE = {
    "field_id": None,
    "farm_id": None,
    "field_farm_id": None,
    "season_field_id": None,
    "season_field_farm_id": None,
    "project_farm_id": None,
    "unit_field_id": None,
    "unit_farm_id": None,
}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        ({"field_id": "f_a", "season_field_id": "f_b"}, "season_belongs_to_another_field"),
        ({"field_id": "f_a", "season_field_id": "f_a"}, None),
        (
            {"field_id": "f_a", "field_farm_id": "farm_1", "farm_id": "farm_2"},
            "field_belongs_to_another_farm",
        ),
        # Farm-only posting against a season of a field on another farm.
        ({"farm_id": "farm_2", "season_field_farm_id": "farm_1"}, "season_belongs_to_another_farm"),
        # Farm derived from the field when the request names none.
        (
            {"field_id": "f_a", "field_farm_id": "farm_1", "project_farm_id": "farm_2"},
            "season_belongs_to_another_farm",
        ),
        # A farm-level season project accepts any field of its farm (multi-field project).
        ({"field_id": "f_a", "field_farm_id": "farm_1", "project_farm_id": "farm_1"}, None),
        ({"field_id": "f_c", "field_farm_id": "farm_1", "project_farm_id": "farm_1"}, None),
        ({"field_id": "f_a", "unit_field_id": "f_b"}, "production_unit_belongs_to_another_field"),
        (
            {"farm_id": "farm_1", "unit_farm_id": "farm_2"},
            "production_unit_belongs_to_another_farm",
        ),
        # Unit and season only (no field or farm in the request) must still agree.
        (
            {"unit_field_id": "f_b", "season_field_id": "f_a"},
            "production_unit_and_season_belong_to_different_fields",
        ),
        (
            {"unit_farm_id": "farm_2", "season_field_farm_id": "farm_1"},
            "production_unit_and_season_belong_to_different_farms",
        ),
        (
            {"unit_farm_id": "farm_2", "project_farm_id": "farm_1"},
            "production_unit_and_season_belong_to_different_farms",
        ),
        ({"unit_field_id": "f_a", "unit_farm_id": "farm_1", "season_field_id": "f_a"}, None),
        # A farm-level unit under a multi-field project of the same farm stays accepted.
        ({"unit_farm_id": "farm_1", "project_farm_id": "farm_1"}, None),
        # Unknown sides constrain nothing: no invented conflict from missing data.
        ({"field_id": "f_a", "project_farm_id": "farm_2"}, None),
        ({"season_field_id": "f_b"}, None),
        ({}, None),
    ],
)
def test_contradicting_references_are_refused_and_unknowns_are_not(facts, expected):
    assert ledger_scope_conflict(**{**NONE, **facts}) == expected


_SCHEMA_SQL = """
CREATE TABLE fields (field_id varchar(50) PRIMARY KEY, farm_id varchar(50));
CREATE TABLE farms (farm_id varchar(50) PRIMARY KEY, tenant_id uuid);
CREATE TABLE seasons (season_id varchar(50) PRIMARY KEY, tenant_id uuid, field_id varchar(50));
CREATE TABLE farm_season_projects (season_id text PRIMARY KEY, tenant_id uuid, farm_id text);
CREATE TABLE farm_production_units (
    production_unit_id text PRIMARY KEY, tenant_id uuid, farm_id text, field_id text
);
"""
DSN = (os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv("TEST_DATABASE_URL") or "").strip()


@pytest.mark.integration
def test_the_loader_reads_owners_from_postgres_and_isolates_tenants():
    try:
        import asyncpg
    except ImportError:  # pragma: no cover
        asyncpg = None
    if asyncpg is None or not DSN:
        pytest.skip("declared skip (not a pass): no live PostgreSQL DSN")
    tenant, other = str(uuid.uuid4()), str(uuid.uuid4())

    async def scenario():
        conn = await asyncpg.connect(DSN)
        schema = "data03_" + uuid.uuid4().hex[:12]
        try:
            await conn.execute(f'CREATE SCHEMA "{schema}"')
            await conn.execute(f'SET search_path TO "{schema}"')
            await conn.execute(_SCHEMA_SQL)
            await conn.execute(
                "INSERT INTO fields VALUES ('f_a','farm_1'),('f_b','farm_1'),('f_z','farm_2')"
            )
            await conn.execute(
                "INSERT INTO seasons VALUES ('s_a',$1::uuid,'f_a'),('s_b',$1::uuid,'f_b'),"
                "('s_other',$2::uuid,'f_b')",
                tenant,
                other,
            )
            await conn.execute("INSERT INTO farms VALUES ('farm_1',$1::uuid)", tenant)
            await conn.execute(
                "INSERT INTO farm_season_projects VALUES ('proj_1',$1::uuid,'farm_1')", tenant
            )
            await conn.execute(
                "INSERT INTO farm_production_units VALUES ('u_b',$1::uuid,'farm_1','f_b')", tenant
            )

            async def judge(**kw):
                return await scope_conflict(conn, tenant, **kw)

            assert await judge(field_id="f_a", season_id="s_a") is None
            assert await judge(field_id="f_a", season_id="s_b") == "season_belongs_to_another_field"
            assert (
                await judge(field_id=None, season_id="s_a", farm_id="farm_2")
                == "season_belongs_to_another_farm"
            )
            assert await judge(field_id="f_a", season_id="proj_1") is None
            assert await judge(field_id="f_b", season_id="proj_1") is None
            assert (
                await judge(field_id="f_z", season_id="proj_1") == "season_belongs_to_another_farm"
            )
            assert (
                await judge(field_id="f_a", season_id=None, production_unit_id="u_b")
                == "production_unit_belongs_to_another_field"
            )
            # Another tenant's season is not read as this tenant's fact.
            assert await judge(field_id="f_a", season_id="s_other") is None
            # Unit and season alone: the unit is on f_b, the season on f_a.
            assert (
                await judge(field_id=None, season_id="s_a", production_unit_id="u_b")
                == "production_unit_and_season_belong_to_different_fields"
            )
            assert await judge(field_id=None, season_id="s_b", production_unit_id="u_b") is None
            assert await judge(field_id=None, season_id="proj_1", production_unit_id="u_b") is None

            # The simple farm book runs the same rule before its INSERT (it checked only that
            # the season exists in the tenant).
            from api.routers import simple_farm_book
            from fastapi import HTTPException

            def entry(**kw):
                base = {"farm_id": "farm_1", "field_id": None, "season_id": None}
                return SimpleNamespace(**{**base, "task_id": None, "party_id": None, **kw})

            with pytest.raises(HTTPException) as refused:
                await simple_farm_book._assert_scope(
                    conn, tenant, entry(field_id="f_a", season_id="s_b")
                )
            assert refused.value.status_code == 409
            assert refused.value.detail == "season_belongs_to_another_field"
            await simple_farm_book._assert_scope(
                conn, tenant, entry(field_id="f_a", season_id="s_a")
            )
            await simple_farm_book._assert_scope(
                conn, tenant, entry(field_id="f_b", season_id="proj_1")
            )
            with pytest.raises(HTTPException) as unknown:
                await simple_farm_book._assert_scope(
                    conn, tenant, entry(field_id="f_a", season_id="s_missing")
                )
            assert unknown.value.status_code == 404
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.close()

    asyncio.run(scenario())
