"""DATA-03 over HTTP: the two ledger write routes refuse a contradicting scope with 409.

``test_ledger_scope_tuple_consistency.py`` proves the rule and its loader. Nothing sent a
request, so removing the ``raise`` in ``farm_ledger_amounts.assert_scope_consistent`` failed
no test. These post to ``/api/v1/farm-ledger/operations`` and ``/api/v1/farm-ledger/revenues``
through the real FastAPI app with a NOSUPERUSER NOBYPASSRLS pool: a season of field A written
against field B is refused and stores nothing; the same body against field A is stored.

Requires ``TEST_DATABASE_ADMIN_URL`` (or ``TEST_DATABASE_URL``) with the migration manifest
applied; anything else is a declared skip, not a pass.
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
    import httpx
except ImportError:  # pragma: no cover
    asyncpg = httpx = None

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = (os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv("TEST_DATABASE_URL") or "").strip()
TABLES = ("fields", "seasons", "farm_operation_ledger", "farm_revenue_records")


def _why() -> str:
    if asyncpg is None:
        return "asyncpg or httpx is not installed"
    if not DSN:
        return "no TEST_DATABASE_ADMIN_URL / TEST_DATABASE_URL"

    async def probe():
        conn = await asyncpg.connect(DSN, timeout=5)
        try:
            for table in TABLES:
                if await conn.fetchval("SELECT to_regclass($1)", f"public.{table}") is None:
                    return f"schema not migrated ({table} missing)"
            if not await conn.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
            ):
                return "seeding needs a DSN whose role bypasses RLS (TEST_DATABASE_ADMIN_URL)"
            return ""
        finally:
            await conn.close()

    try:
        return asyncio.run(probe())
    except Exception as exc:  # noqa: BLE001 - an unreachable database is a declared skip
        return f"database unreachable: {type(exc).__name__}"


_WHY = _why()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"),
]


def _user(tenant: str):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(
        user_id=f"u-{uuid.uuid4().hex[:8]}",
        tenant_id=tenant,
        role=UserRole("owner"),
        name_ar="مالك",
    )


class Live:
    def __init__(self):
        self.tenant = str(uuid.uuid4())
        tag = uuid.uuid4().hex[:10]
        self.field_a, self.field_b = f"d03h-a-{tag}", f"d03h-b-{tag}"
        self.season_a = f"d03h-s-{tag}"
        self.role: str | None = None

    async def __aenter__(self):
        self.owner = o = await asyncpg.connect(DSN)
        if await o.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ):
            self.role = f"d03h_rls_{uuid.uuid4().hex[:10]}"
            await o.execute(
                f'CREATE ROLE "{self.role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                f'GRANT USAGE ON SCHEMA public TO "{self.role}";'
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{self.role}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{self.role}";'
            )
        role = self.role

        async def setup(conn):
            if role:
                await conn.execute(f'SET ROLE "{role}"')

        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2, setup=setup)
        for field_id in (self.field_a, self.field_b):
            await o.execute(
                "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
                field_id,
                self.tenant,
            )
        await o.execute(
            "INSERT INTO seasons (season_id, tenant_id, field_id, crops, status)"
            " VALUES ($1, $2::uuid, $3, '[]'::jsonb, 'active')",
            self.season_a,
            self.tenant,
            self.field_a,
        )
        return self

    async def rows(self, table: str) -> int:
        return await self.owner.fetchval(
            f"SELECT count(*) FROM {table} WHERE tenant_id = $1::uuid",  # noqa: S608 - constants
            self.tenant,
        )

    async def __aexit__(self, *exc):
        o = self.owner
        try:
            for table in ("farm_revenue_records", "farm_operation_ledger", "seasons", "fields"):
                await o.execute(
                    f"DELETE FROM {table} WHERE tenant_id = $1::uuid",  # noqa: S608 - constants
                    self.tenant,
                )
        finally:
            await self.pool.close()
            if self.role:
                await o.execute(f'DROP OWNED BY "{self.role}"; DROP ROLE "{self.role}"')
            await o.close()


def _run(monkeypatch, case):
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main

    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")

    async def body():
        async with Live() as live:
            monkeypatch.setattr(main, "_DB_POOL", live.pool)
            monkeypatch.setitem(
                main.app.dependency_overrides, main.get_current_user, lambda: _user(live.tenant)
            )

            async def post(path: str, payload: dict):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app), base_url="http://test"
                ) as client:
                    return await client.post(path, json=payload)

            await case(live, post)

    asyncio.run(body())


CASES = {
    "operations": (
        "/api/v1/farm-ledger/operations",
        "farm_operation_ledger",
        {"operation_date": "2026-01-10", "operation_type": "irrigation"},
    ),
    "revenues": (
        "/api/v1/farm-ledger/revenues",
        "farm_revenue_records",
        {"revenue_date": "2026-01-10", "amount": 10, "currency": "USD"},
    ),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_a_season_of_another_field_is_refused_409_and_nothing_is_stored(monkeypatch, name):
    path, table, payload = CASES[name]

    async def case(live, post):
        response = await post(
            path, {**payload, "field_id": live.field_b, "season_id": live.season_a}
        )
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "season_belongs_to_another_field"
        assert await live.rows(table) == 0

    _run(monkeypatch, case)


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_same_write_against_the_seasons_own_field_is_stored(monkeypatch, name):
    # The control: the refusal above comes from the contradiction, not from the body.
    path, table, payload = CASES[name]

    async def case(live, post):
        response = await post(
            path, {**payload, "field_id": live.field_a, "season_id": live.season_a}
        )
        assert response.status_code == 201, response.text
        assert await live.rows(table) == 1

    _run(monkeypatch, case)
