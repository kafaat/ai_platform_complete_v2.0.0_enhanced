"""R-DX04: the field list's keyset page walks every row once, on migrated Postgres (live PG).

Drives the real ``GET /api/v1/fields`` over HTTP into the platform app through a NOBYPASSRLS
role. Seeds seven fields for one tenant (equal names on two farms, so the (name, field_id)
order is what keeps the walk stable) and one for another tenant:

  - no parameter returns every row of the tenant, in (name, field_id) order, with no
    ``X-Next-Cursor`` header (the positive control: the default contract is unchanged);
  - ``limit=3`` pages through the same rows, each exactly once, following the header until it
    disappears; the other tenant's field never appears.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

_CERTIFICATION_REQUIRED = os.getenv("FIELDS_LIST_PAGE_CERTIFICATION_REQUIRED") == "1"


def _require(module: str):
    if _CERTIFICATION_REQUIRED:
        return importlib.import_module(module)
    return pytest.importorskip(module)


asyncpg = _require("asyncpg")
httpx = _require("httpx")
_require("fastapi")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
# (name, farm index): equal names live on different farms (one name per farm is unique).
SEEDS = [
    ("حقل ب", 0),
    ("حقل أ", 0),
    ("حقل ب", 1),
    ("Alpha", 0),
    ("حقل أ", 1),
    ("zeta", 0),
    ("Alpha", 1),
]


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        if await conn.fetchval("SELECT to_regclass('public.fields')") is None:
            return "schema not migrated (fields missing)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(f"FIELDS_LIST_PAGE_CERTIFICATION_REQUIRED=1 but no database: {_WHY}")
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


async def _walk(monkeypatch) -> dict:
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main
    from core.canonical_schemas import UserRole, UserSchema

    tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
    prefix = f"dx04-{uuid.uuid4().hex[:8]}-"
    owner = await asyncpg.connect(DSN)
    role = None
    if await owner.fetchval(
        "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
    ):
        role = f"dx04_rls_{uuid.uuid4().hex[:10]}"
        await owner.execute(
            f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
            f'GRANT USAGE ON SCHEMA public TO "{role}";'
            f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{role}";'
            f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{role}";'
        )

    async def setup(conn):
        if role:
            await conn.execute(f'SET ROLE "{role}"')

    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2, setup=setup)
    monkeypatch.setattr(main, "_DB_POOL", pool)
    monkeypatch.setattr(main, "_RATE_LIMIT_PER_MIN", 0, raising=False)
    farms = [f"{prefix}farm0", f"{prefix}farm1"]
    await owner.executemany(
        "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, $1)",
        [(farm, tenant) for farm in farms],
    )
    await owner.executemany(
        "INSERT INTO fields (field_id, name, tenant_id, farm_id) VALUES ($1, $2, $3::uuid, $4)",
        [(f"{prefix}{i}", name, tenant, farms[farm]) for i, (name, farm) in enumerate(SEEDS)]
        + [(f"{prefix}foreign", "Alpha", other, None)],
    )
    expected = [
        r["field_id"]
        for r in await owner.fetch(
            "SELECT field_id FROM fields WHERE tenant_id = $1::uuid ORDER BY name, field_id",
            tenant,
        )
    ]
    main.app.dependency_overrides[main.get_current_user] = lambda: UserSchema(
        user_id="0", tenant_id=tenant, role=UserRole.OWNER, name_ar="u"
    )
    out: dict = {"expected": expected}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://platform",
            timeout=60,
        ) as client:
            full = await client.get("/api/v1/fields")
            out["full"] = (full.status_code, full.headers.get("x-next-cursor"), full.json())
            pages, cursor = [], None
            for _ in range(10):
                params = {"limit": 3, **({"cursor": cursor} if cursor else {})}
                page = await client.get("/api/v1/fields", params=params)
                pages.append((page.status_code, [f["field_id"] for f in page.json()]))
                cursor = page.headers.get("x-next-cursor")
                if not cursor:
                    break
            out["pages"] = pages
    finally:
        main.app.dependency_overrides.pop(main.get_current_user, None)
        await pool.close()
        try:
            for table in ("fields", "farms"):
                await owner.execute(
                    f"DELETE FROM {table} WHERE tenant_id = ANY($1::uuid[])", [tenant, other]
                )
        finally:
            if role:
                await owner.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')
            await owner.close()
    return out


def test_keyset_pages_cover_the_default_list_exactly_once(monkeypatch):
    out = asyncio.run(_walk(monkeypatch))
    expected = out["expected"]
    assert len(expected) == len(SEEDS)

    status, next_cursor, body = out["full"]
    assert status == 200
    assert next_cursor is None, "the default list is complete and announces no next page"
    assert [f["field_id"] for f in body] == expected

    assert [status for status, _ in out["pages"]] == [200, 200, 200]
    assert [len(ids) for _, ids in out["pages"]] == [3, 3, 1]
    walked = [fid for _, ids in out["pages"] for fid in ids]
    assert walked == expected, "every row once, in (name, field_id) order, tenant only"
