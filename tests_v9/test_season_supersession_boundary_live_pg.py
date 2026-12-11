"""Creating an active season bounds the undated season it closes (live PG).

Devin on #1782: `create_season` closed the field's active season without an end date, and the
season water window (`frontend/src/lib/seasonWaterEvidence.ts::seasonWaterPeriod`) withholds
every window that an unbounded closed season could overlap, so the new season never got water
evidence. The route now records the day before the new sowing date as the predecessor's end,
when that day is consistent with the predecessor's own dates, and leaves it NULL otherwise.

Drives the real route on a real asyncpg pool under the restricted NOBYPASSRLS role
(`TEST_DATABASE_URL`); `tenant_connection` is not replaced. The field is seeded by the schema
owner (`TEST_DATABASE_ADMIN_URL`) and removed afterwards. SEASON_SUPERSESSION_CERTIFICATION_REQUIRED=1
turns a missing database into a failure instead of a skip.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.integration]

_REQUIRED = os.getenv("SEASON_SUPERSESSION_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
except ImportError:
    if _REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = os.getenv("TEST_DATABASE_URL", "")
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", DSN)


async def _probe() -> str:
    if not DSN:
        return "TEST_DATABASE_URL missing"
    try:
        admin = await asyncpg.connect(ADMIN_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        has = await admin.fetchval("SELECT to_regclass('seasons')")
        return "" if has else "seasons not present"
    finally:
        await admin.close()


@pytest.fixture(scope="module", autouse=True)
def require_live_database():
    # Probe only when pytest runs these integration cases, after marker selection.
    reason = asyncio.run(_probe())
    if reason:
        if _REQUIRED:
            pytest.fail(f"SEASON_SUPERSESSION_CERTIFICATION_REQUIRED=1 but {reason}")
        pytest.skip(reason)


@pytest.fixture
def live(monkeypatch):
    monkeypatch.syspath_prepend(str(PLATFORM))
    from api import platform_runtime
    from api.routers import fields
    from api.season_models import SeasonCreateRequest

    tenant = str(uuid.uuid4())
    field_id = f"fld_ssb_{uuid.uuid4().hex[:10]}"
    user = SimpleNamespace(tenant_id=tenant, user_id=uuid.uuid4(), role="owner")

    async def admin_exec(sql, *args):
        admin = await asyncpg.connect(ADMIN_DSN)
        try:
            return await admin.fetch(sql, *args)
        finally:
            await admin.close()

    asyncio.run(
        admin_exec(
            "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
            field_id,
            tenant,
        )
    )

    async def run(steps):
        pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        try:
            monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
            role = await pool.fetchrow(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
            assert not role["rolsuper"] and not role["rolbypassrls"], "needs the app role"
            return await steps()
        finally:
            await pool.close()

    async def create(**body):
        req = SeasonCreateRequest(initial_status="active", crops=["wheat"], **body)
        result = await fields.create_season(field_id, req, idem=None, user=user)
        return result["season_id"] if isinstance(result, dict) else result.season_id

    async def seasons():
        rows = await admin_exec(
            "SELECT season_id, status, sowing_date, season_end FROM seasons WHERE field_id = $1",
            field_id,
        )
        return {r["season_id"]: dict(r) for r in rows}

    yield SimpleNamespace(run=run, create=create, seasons=seasons)

    asyncio.run(admin_exec("DELETE FROM seasons WHERE field_id = $1", field_id))
    asyncio.run(admin_exec("DELETE FROM fields WHERE field_id = $1", field_id))


def test_the_closed_undated_season_ends_the_day_before_the_new_sowing(live):
    async def steps():
        old = await live.create(sowing_date="2026-03-01")
        new = await live.create(sowing_date="2026-11-01")
        return old, new, await live.seasons()

    old, new, rows = asyncio.run(live.run(steps))
    assert rows[old]["status"] == "closed"
    assert rows[old]["season_end"] == date(2026, 10, 31)
    assert rows[new]["status"] == "active" and rows[new]["season_end"] is None


def test_a_dated_end_is_kept(live):
    async def steps():
        old = await live.create(sowing_date="2026-03-01", season_end="2026-07-15")
        await live.create(sowing_date="2026-11-01")
        return old, await live.seasons()

    old, rows = asyncio.run(live.run(steps))
    assert rows[old]["season_end"] == date(2026, 7, 15)


@pytest.mark.parametrize(
    "new_sowing",
    [None, "2026-03-01", "2026-02-01"],
    ids=["new-season-undated", "same-day", "before-old-sowing"],
)
def test_no_trustworthy_boundary_leaves_the_end_unset(live, new_sowing):
    async def steps():
        old = await live.create(sowing_date="2026-03-01")
        body = {"sowing_date": new_sowing} if new_sowing else {}
        await live.create(**body)
        return old, await live.seasons()

    old, rows = asyncio.run(live.run(steps))
    assert rows[old]["status"] == "closed"
    assert rows[old]["season_end"] is None
