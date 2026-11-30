"""DATA-02 over HTTP: ``DELETE /api/v1/fields/{field_id}`` on the migrated schema.

The other DATA-02 tests call the delete helper or run the DELETE in SQL. These send the request
through the real FastAPI app, with the pool running as a NOSUPERUSER NOBYPASSRLS role.

The field's season is ``closed`` so the 409 cannot come from the active-season refusal.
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
GUARD = "trg_seasons_refuse_delete_with_ledger_history"


def _why() -> str:
    if asyncpg is None:
        return "asyncpg or httpx is not installed"
    if not DSN:
        return "no TEST_DATABASE_ADMIN_URL / TEST_DATABASE_URL"

    async def probe():
        conn = await asyncpg.connect(DSN, timeout=5)
        try:
            for table in ("fields", "seasons", "farm_season_budget_lines", "events"):
                if await conn.fetchval("SELECT to_regclass($1)", f"public.{table}") is None:
                    return f"schema not migrated ({table} missing)"
            if not await conn.fetchval("SELECT 1 FROM pg_trigger WHERE tgname = $1", GUARD):
                return "v294 is not applied"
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
        self.tenant, self.other_tenant = str(uuid.uuid4()), str(uuid.uuid4())
        tag = uuid.uuid4().hex[:10]
        self.with_ledger, self.plain = f"d02h-led-{tag}", f"d02h-plain-{tag}"
        self.season, self.plain_season = f"d02h-s-{tag}", f"d02h-ps-{tag}"
        self.budget_line = f"d02h-b-{tag}"
        self.role: str | None = None

    async def __aenter__(self):
        self.owner = o = await asyncpg.connect(DSN)
        if await o.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ):
            self.role = f"d02h_rls_{uuid.uuid4().hex[:10]}"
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
        for field_id, season_id in (
            (self.with_ledger, self.season),
            (self.plain, self.plain_season),
        ):
            await o.execute(
                "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
                field_id,
                self.tenant,
            )
            await o.execute(
                "INSERT INTO seasons (season_id, tenant_id, field_id, crops, status)"
                " VALUES ($1, $2::uuid, $3, '[]'::jsonb, 'closed')",
                season_id,
                self.tenant,
                field_id,
            )
        await o.execute(
            "INSERT INTO farm_season_budget_lines"
            " (budget_line_id, tenant_id, season_id, category, planned_cost, currency)"
            " VALUES ($1, $2::uuid, $3, 'seed', 10, 'USD')",
            self.budget_line,
            self.tenant,
            self.season,
        )
        return self

    async def count(self, table: str, column: str, value: str) -> int:
        return await self.owner.fetchval(
            f"SELECT count(*) FROM {table} WHERE {column} = $1",  # noqa: S608 - test constants
            value,
        )

    async def deleted_events(self, field_id: str) -> int:
        return await self.owner.fetchval(
            "SELECT count(*) FROM events WHERE tenant_id = $1::uuid AND entity_id = $2"
            " AND event_type ILIKE '%field%deleted%'",
            self.tenant,
            field_id,
        )

    async def __aexit__(self, *exc):
        o = self.owner
        try:
            await o.execute(
                "DELETE FROM farm_season_budget_lines WHERE tenant_id = $1::uuid", self.tenant
            )
            await o.execute("DELETE FROM fields WHERE tenant_id = $1::uuid", self.tenant)
        finally:
            await self.pool.close()
            if self.role:
                await o.execute(f'DROP OWNED BY "{self.role}"; DROP ROLE "{self.role}"')
            await o.close()


def _run(monkeypatch, case):
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main

    async def body():
        async with Live() as live:
            monkeypatch.setattr(main, "_DB_POOL", live.pool)

            async def delete(field_id: str, tenant: str | None = None):
                monkeypatch.setitem(
                    main.app.dependency_overrides,
                    main.get_current_user,
                    lambda: _user(tenant or live.tenant),
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app), base_url="http://test"
                ) as client:
                    return await client.delete(f"/api/v1/fields/{field_id}")

            await case(live, delete)

    asyncio.run(body())


def test_delete_is_refused_409_for_ledger_history_and_nothing_is_removed_or_emitted(monkeypatch):
    async def case(live, delete):
        response = await delete(live.with_ledger)
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert "farm_season_budget_lines" in detail
        assert "موسم نشط" not in detail  # not the active-season refusal
        assert await live.count("fields", "field_id", live.with_ledger) == 1
        assert await live.count("seasons", "season_id", live.season) == 1
        assert await live.count("farm_season_budget_lines", "budget_line_id", live.budget_line) == 1
        # FIELD_DELETED is written before the DELETE in the same transaction: it rolled back.
        assert await live.deleted_events(live.with_ledger) == 0

    _run(monkeypatch, case)


def test_a_field_without_ledger_history_is_deleted_and_its_event_is_recorded(monkeypatch):
    async def case(live, delete):
        response = await delete(live.plain)
        assert response.status_code == 200, response.text
        assert response.json() == {"field_id": live.plain, "deleted": True}
        assert await live.count("fields", "field_id", live.plain) == 0
        assert await live.count("seasons", "season_id", live.plain_season) == 0
        # The control for the rollback assertion above: this is where the event appears.
        assert await live.deleted_events(live.plain) == 1
        assert await live.count("fields", "field_id", live.with_ledger) == 1

    _run(monkeypatch, case)


def test_another_tenant_gets_404_without_learning_about_the_ledger(monkeypatch):
    async def case(live, delete):
        response = await delete(live.with_ledger, tenant=live.other_tenant)
        assert response.status_code == 404, response.text
        missing = await delete(f"no-such-field-{uuid.uuid4().hex[:8]}", tenant=live.other_tenant)
        # Same answer as for a field that does not exist at all.
        assert response.json() == missing.json()
        assert "farm_season_budget_lines" not in response.text
        assert await live.count("fields", "field_id", live.with_ledger) == 1
        assert await live.count("farm_season_budget_lines", "budget_line_id", live.budget_line) == 1

    _run(monkeypatch, case)
