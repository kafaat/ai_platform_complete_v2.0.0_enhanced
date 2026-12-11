"""The harvest lot list filters by season and status in SQL before LIMIT/OFFSET (live PG).

#1763 moved the season filter into `list_harvest_lots`' WHERE clause, so a season's lots are
not lost behind newer lots of another season on the first page. This drives the real route
function against a migrated PostgreSQL through the restricted NOBYPASSRLS application role
(`TEST_DATABASE_URL`): the app pool is a real asyncpg pool and `tenant_connection` is not
replaced, so tenant isolation comes from RLS, not from the test. Rows are seeded by the schema
owner (`TEST_DATABASE_ADMIN_URL`) with fresh ids and removed afterwards.

Replaces the SQLite stand-in carried in #1763 (owner decision on carrier C3, 2026-12-07: no new
fake connections). HARVEST_SEASON_FILTER_CERTIFICATION_REQUIRED=1 turns a missing database into
a failure instead of a skip.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.integration]

_REQUIRED = os.getenv("HARVEST_SEASON_FILTER_CERTIFICATION_REQUIRED") == "1"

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

_RUN = uuid.uuid4().hex[:8]
TENANTS = {"a": str(uuid.uuid4()), "b": str(uuid.uuid4())}
FIELDS = {"pivot-a": f"fld_hsf_a_{_RUN}", "pivot-b": f"fld_hsf_b_{_RUN}"}
SEASONS = {"wheat-2025": f"ssn_hsf_25_{_RUN}", "wheat-2026": f"ssn_hsf_26_{_RUN}"}
# (name, tenant, field, season, status, harvest_date) — the same rows the SQLite double used.
LOTS = [
    (f"new-{i:03}", "a", "pivot-a", "wheat-2026", "stored", date(2026, 10, 1)) for i in range(110)
] + [
    ("old-2", "a", "pivot-a", "wheat-2025", "stored", date(2025, 10, 2)),
    ("old-1", "a", "pivot-a", "wheat-2025", "sold", date(2025, 10, 1)),
    ("unbound", "a", "pivot-a", None, "stored", date(2026, 11, 1)),
    ("other-field", "a", "pivot-b", "wheat-2025", "stored", date(2025, 12, 1)),
    ("foreign", "b", "pivot-a", "wheat-2025", "stored", date(2025, 12, 1)),
]


def _lot_id(name: str) -> str:
    return f"hsf-{_RUN}-{name}"


async def _probe() -> str:
    if not DSN:
        return "TEST_DATABASE_URL missing"
    try:
        admin = await asyncpg.connect(ADMIN_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        has = await admin.fetchval(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'harvest_lots' AND column_name = 'season_id'"
        )
        return "" if has else "harvest_lots.season_id not present"
    finally:
        await admin.close()


@pytest.fixture(scope="module", autouse=True)
def require_live_database():
    # Probe only when pytest runs these integration cases, after marker selection.
    reason = asyncio.run(_probe())
    if reason:
        if _REQUIRED:
            pytest.fail(f"HARVEST_SEASON_FILTER_CERTIFICATION_REQUIRED=1 but {reason}")
        pytest.skip(reason)


async def _seed() -> None:
    admin = await asyncpg.connect(ADMIN_DSN)
    try:
        async with admin.transaction():
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid), "
                "($3, $3, $2::uuid)",
                FIELDS["pivot-a"],
                TENANTS["a"],
                FIELDS["pivot-b"],
            )
            # One active season per field (uq_seasons_one_active): the 2025 one is closed.
            for name, season in SEASONS.items():
                await admin.execute(
                    "INSERT INTO seasons (season_id, tenant_id, field_id, crops, status) "
                    "VALUES ($1, $2::uuid, $3, '[\"wheat\"]'::jsonb, $4)",
                    season,
                    TENANTS["a"],
                    FIELDS["pivot-a"],
                    "active" if name == "wheat-2026" else "closed",
                )
            await admin.executemany(
                "INSERT INTO harvest_lots (harvest_lot_id, tenant_id, field_id, season_id, "
                "status, harvest_date, quantity_kg) VALUES ($1, $2::uuid, $3, $4, $5, $6, 100)",
                [
                    (
                        _lot_id(name),
                        TENANTS[tenant],
                        FIELDS[field],
                        SEASONS.get(season) if season else None,
                        status,
                        harvested,
                    )
                    for name, tenant, field, season, status, harvested in LOTS
                ],
            )
    finally:
        await admin.close()


async def _cleanup() -> None:
    admin = await asyncpg.connect(ADMIN_DSN)
    try:
        await admin.execute(
            "DELETE FROM harvest_lots WHERE harvest_lot_id LIKE $1", f"hsf-{_RUN}-%"
        )
        await admin.execute(
            "DELETE FROM seasons WHERE season_id = ANY($1::text[])", list(SEASONS.values())
        )
        await admin.execute(
            "DELETE FROM fields WHERE field_id = ANY($1::text[])", list(FIELDS.values())
        )
    finally:
        await admin.close()


@pytest.fixture(scope="module", autouse=True)
def _seeded(require_live_database):
    asyncio.run(_seed())
    yield
    asyncio.run(_cleanup())


@pytest.fixture
def owner(monkeypatch):
    monkeypatch.syspath_prepend(str(PLATFORM))
    from api import platform_runtime
    from api.routers import harvest_traceability

    return SimpleNamespace(runtime=platform_runtime, route=harvest_traceability)


@pytest.mark.parametrize(
    ("tenant", "field", "season", "status", "offset", "expected"),
    [
        ("a", "pivot-a", "wheat-2025", None, 0, ["old-2"]),
        ("a", "pivot-a", "wheat-2025", None, 1, ["old-1"]),
        ("a", "pivot-a", "wheat-2025", "sold", 0, ["old-1"]),
        ("a", "pivot-a", "missing", None, 0, []),
        ("a", "pivot-a", None, None, 0, ["unbound"]),
        ("b", "pivot-a", "wheat-2025", None, 0, ["foreign"]),
        ("b", "pivot-b", "wheat-2025", None, 0, []),
        ("a", "pivot-b", "wheat-2025", None, 0, ["other-field"]),
    ],
)
def test_owner_filters_before_pagination(
    owner, monkeypatch, tenant, field, season, status, offset, expected
):
    async def scenario():
        pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        try:
            monkeypatch.setattr(owner.runtime, "_DB_POOL", pool)
            role = await pool.fetchrow(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
            assert not role["rolsuper"] and not role["rolbypassrls"], "needs the app role"
            return await owner.route.list_harvest_lots(
                field_id=FIELDS[field],
                season_id=SEASONS.get(season, season) if season else None,
                status=status,
                limit=1,
                offset=offset,
                user=SimpleNamespace(tenant_id=TENANTS[tenant], user_id=uuid.uuid4(), role="owner"),
            )
        finally:
            await pool.close()

    rows = asyncio.run(scenario())
    got = [row["harvest_lot_id"] if isinstance(row, dict) else row.harvest_lot_id for row in rows]
    assert got == [_lot_id(name) for name in expected]
