"""PERF-03 — the field list pages and searches on the server; totals describe the tenant.

``GET /api/v1/fields`` returned every row with its polygon and the client searched and summed
locally. The route now serves a bounded page ordered by ``(name, field_id)``, searches in SQL,
can leave geometry out, and reports whole-tenant totals separately from the page.
The real route function runs here against a real PostgreSQL.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

DSN = (os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv("TEST_DATABASE_URL") or "").strip()
TENANT = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"


@pytest.mark.unit
def test_search_text_is_bound_and_wildcards_are_literals():
    from api.field_models import field_list_query

    select, where, args = field_list_query(TENANT, q=None, include_geometry=True)
    assert where == "WHERE tenant_id = $1::uuid" and args == [TENANT]
    assert " geometry, " in select

    hostile = "50%_x' OR 1=1 --"
    select, where, args = field_list_query(TENANT, q=hostile, include_geometry=False)
    assert hostile not in where and "OR 1=1" not in where
    assert args == [TENANT, "%50\\%\\_x' OR 1=1 --%"]
    assert "NULL::jsonb AS geometry" in select
    assert where.count("ILIKE $2") == 5


@pytest.mark.unit
def test_blank_search_is_no_search():
    from api.field_models import field_list_query

    assert field_list_query(TENANT, q="   ", include_geometry=True)[1:] == (
        "WHERE tenant_id = $1::uuid",
        [TENANT],
    )


@pytest.mark.integration
def test_pages_reach_every_field_once_search_finds_later_rows_and_totals_ignore_the_page(
    monkeypatch,
):
    try:
        import asyncpg
    except ImportError:  # pragma: no cover
        asyncpg = None
    if asyncpg is None or not DSN:
        pytest.skip("declared skip (not a pass): no live PostgreSQL DSN")
    from api.routers import fields as route

    async def scenario():
        conn = await asyncpg.connect(DSN)
        schema = "perf03_" + uuid.uuid4().hex[:12]
        try:
            await conn.execute(f'CREATE SCHEMA "{schema}"')
            await conn.execute(f'SET search_path TO "{schema}"')
            await conn.execute(
                "CREATE TABLE fields (field_id text PRIMARY KEY, tenant_id uuid, farm_id text,"
                " name text, area_ha double precision, crop text, soil_type text, manager text,"
                " field_code text, description text, water_source text, ownership_type text,"
                " country text, region text, lat double precision, lon double precision,"
                " geometry jsonb)"
            )
            await conn.execute(
                "CREATE TABLE field_state (field_id text, tenant_id uuid, validity text,"
                " execution_mode text, soil_age_days int)"
            )
            # 1001 fields sharing one name: only field_id orders them. Three crops, 2 ha each.
            await conn.execute(
                "INSERT INTO fields (field_id, tenant_id, farm_id, name, area_ha, crop,"
                " field_code, region, geometry)"
                " SELECT 'f' || lpad(g::text, 4, '0'), $1::uuid, 'farm', 'حقل', 2.0,"
                " (ARRAY['wheat','coffee','qat'])[1 + g % 3],"
                " CASE WHEN g = 1001 THEN 'ZZ-100%' ELSE 'C' || g END,"
                " CASE WHEN g = 990 THEN 'Ibb_north' ELSE 'Sanaa' END,"
                """ '{"type":"Polygon","coordinates":[]}'::jsonb"""
                " FROM generate_series(1, 1001) g",
                TENANT,
            )
            await conn.execute(
                "INSERT INTO fields (field_id, tenant_id, name, area_ha, crop)"
                " VALUES ('other', $1::uuid, 'حقل', 999.0, 'mango')",
                OTHER,
            )
            await conn.execute(
                "INSERT INTO field_state (field_id, tenant_id, validity, execution_mode)"
                " SELECT 'f' || lpad(g::text, 4, '0'), $1::uuid, 'valid',"
                " CASE WHEN g <= 7 THEN 'auto' ELSE 'manual' END FROM generate_series(1, 20) g",
                TENANT,
            )

            @asynccontextmanager
            async def tenant_connection(user):
                yield conn

            monkeypatch.setattr(route, "tenant_connection", tenant_connection)
            user = SimpleNamespace(tenant_id=TENANT)

            from api.field_models import FieldListParams

            async def page(**kw):
                params = {"limit": 200, "offset": 0, "q": None, "include_geometry": False, **kw}
                return await route.list_fields(page=FieldListParams(**params), user=user)

            whole = {"field_count": 1001, "area_ha": 2002.0, "crop_count": 3, "ready_count": 7}

            seen: list[str] = []
            offset, pages = 0, 0
            while True:
                out = await page(offset=offset)
                assert len(out.items) <= 200 and out.total == 1001
                assert out.totals.model_dump() == whole  # never the page's own sum
                assert all(item.geometry is None for item in out.items)
                seen.extend(item.field_id for item in out.items)
                pages += 1
                if out.next_cursor is None:
                    break
                offset = int(out.next_cursor)
            assert pages == 6
            assert seen == sorted(seen) and len(set(seen)) == 1001
            assert "other" not in seen

            # The requested size is capped; an oversized limit cannot return the whole table.
            assert len((await page(limit=100000)).items) == 200
            assert (await page(limit=0)).limit == 1

            # A field on the last page is found by search on the first request.
            out = await page(q="zz-100")
            assert [i.field_id for i in out.items] == ["f1001"] and out.total == 1
            assert out.totals.model_dump() == whole
            # "%" and "_" in the search are literals, not wildcards.
            assert (await page(q="100%")).total == 1
            assert (await page(q="%")).total == 1
            assert (await page(q="Ibb_north")).total == 1
            assert (await page(q="IbbXnorth")).total == 0
            assert (await page(q="coffee")).total == 334

            with_geometry = await page(limit=2, include_geometry=True)
            assert with_geometry.items[0].geometry == {"type": "Polygon", "coordinates": []}

            # Without ``limit`` the full list is returned as before, in the same stable order.
            legacy = await route.list_fields(
                page=FieldListParams(limit=None, q=None, include_geometry=True), user=user
            )
            assert isinstance(legacy, list) and [f.field_id for f in legacy] == seen
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.close()

    asyncio.run(scenario())
