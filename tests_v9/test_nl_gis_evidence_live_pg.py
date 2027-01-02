"""NL-GIS via ASGI with real tenant transactions and audit rows.

Authentication is injected at the permission boundary. Raster responses are
fixtures. A single restricted connection must be released before image reads.
"""

import os
import sys
from datetime import UTC, datetime, timedelta
from inspect import signature
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

pytestmark = pytest.mark.integration
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["disabled", "valid", "invalid", "outage", "direction", "period"]
)
async def test_query_asgi_common_mask(monkeypatch, scenario):
    admin_url, app_url = os.getenv("TEST_DATABASE_ADMIN_URL"), os.getenv("TEST_DATABASE_URL")
    if not admin_url or not app_url:
        if os.getenv("FRESHNESS_CERTIFICATION_REQUIRED"):
            pytest.fail("NL-GIS certification requires both admin and restricted DSNs")
        pytest.skip("requires isolated PostgreSQL with tenant RLS")
    import api.main  # noqa: F401
    import asyncpg
    from api import platform_runtime
    from api.routers import nl_gis as nl
    from core.canonical_schemas import UserRole, UserSchema

    tenants = [str(uuid4()), str(uuid4())]
    fields = [f"gis_{uuid4().hex[:12]}" for _ in tenants]
    actors = [
        UserSchema(user_id="7", tenant_id=t, role=UserRole.OWNER, name_ar="u") for t in tenants
    ]
    app = FastAPI()
    app.include_router(nl.router)
    dependency = signature(nl.nl_gis_query_endpoint).parameters["user"].default.dependency
    monkeypatch.setenv("FEATURE_NATURAL_LANGUAGE_GIS", str(scenario != "disabled"))
    query = {
        "direction": "اعرض الحقول التي انخفض فيها NDVI شمال الوادي",
        "period": "اعرض الحقول التي انخفض فيها NDVI خلال آخر 30 يوم",
    }.get(scenario, "انخفض NDVI في حقول البن بإب بنسبة ٢٠٪")
    calls = []
    today = datetime.now(UTC).date()

    async with asyncpg.create_pool(app_url, min_size=1, max_size=1) as pool:
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        async with pool.acquire() as conn:
            assert await conn.fetchval(
                "SELECT row_security_active('fields'::regclass) AND row_security_active('nl_gis_audit'::regclass)"
            )

        async def read(field_id, **kwargs):
            calls.append(
                (field_id, kwargs["tenant_id"], kwargs["common_mask"], pool.get_idle_size())
            )
            if scenario == "outage":
                return None
            mask = {
                "status": "ok",
                "field_mask_basis": "saved_field_geometry",
                "common_coverage_ratio": 0.6,
                "min_common_coverage": 0.5,
            }
            return [
                {
                    "datetime": (
                        today - timedelta(days=0 if scenario == "invalid" else age)
                    ).isoformat(),
                    "mean": 0.5,
                    "common_mask_mean": mean,
                    "common_mask": mask,
                }
                for age, mean in [(0, 0.3), (7, 0.5)]
            ]

        monkeypatch.setattr(nl, "latest_index_points", read)
        admin = await asyncpg.connect(admin_url)
        try:
            await admin.executemany(
                "INSERT INTO fields(field_id,name,tenant_id,crop,gov) VALUES ($1,$1,$2::uuid,$3,$4)",
                [(f, t, "بن", "إب") for f, t in zip(fields, tenants, strict=True)],
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                for user, field in zip(actors, fields, strict=True):

                    def identity(actor=user):
                        return actor

                    app.dependency_overrides[dependency] = identity
                    calls.clear()
                    response = await client.post("/api/v1/nl-gis/query", json={"query": query})
                    async with platform_runtime.tenant_connection(user) as conn:
                        rows = await conn.fetch(
                            "SELECT tenant_id::text, result_status, result_count, read_only FROM nl_gis_audit "
                            "WHERE tenant_id=ANY($1::uuid[])",
                            tenants,
                        )
                    if scenario == "disabled":
                        assert response.status_code == 404 and not calls and not rows
                        continue
                    assert response.status_code == 200
                    data = response.json()
                    assert data["tenant_id"] == user.tenant_id
                    if scenario in ("direction", "period"):
                        assert data["status"] == "unsupported" and not data["items"] and not calls
                        expected = ("unsupported", None)
                    else:
                        assert data["read_only"]
                        assert calls == [(field, user.tenant_id, True, 1)]
                        if scenario == "valid":
                            assert data["status"] == "ok"
                            assert [(x["field_id"], x["drop_pct"]) for x in data["items"]] == [
                                (field, 40.0)
                            ]
                            expected = ("ok", 1)
                        else:
                            assert data["items"] == [] and data["status"] == (
                                "partial" if scenario == "invalid" else "needs_data"
                            )
                            expected = ("needs_data", 0 if scenario == "invalid" else None)
                    assert [tuple(row) for row in rows] == [(user.tenant_id, *expected, True)]
        finally:
            await admin.execute("DELETE FROM nl_gis_audit WHERE tenant_id=ANY($1::uuid[])", tenants)
            await admin.execute("DELETE FROM fields WHERE tenant_id=ANY($1::uuid[])", tenants)
            await admin.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "configured,n,expected",
    [
        ("100", 100, 100),
        ("100", 101, 100),
        ("101", 101, 50),
        ("0", 60, 50),
        ("true", 60, 50),
        ("", 60, 50),
    ],
)
async def test_ndvi_sql_budget(monkeypatch, configured, n, expected):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        if os.getenv("FRESHNESS_CERTIFICATION_REQUIRED"):
            pytest.fail("NL-GIS certification requires the restricted DSN")
        pytest.skip("requires isolated PostgreSQL")
    import api.main  # noqa: F401
    import asyncpg
    from api.routers import nl_gis as nl

    monkeypatch.setenv("NL_GIS_NDVI_SCAN_FIELDS", configured)
    conn = await asyncpg.connect(url)
    try:
        async with conn.transaction():
            await conn.execute(
                "CREATE TEMP TABLE fields(field_id text, name text, crop text, gov text) ON COMMIT DROP"
            )
            await conn.execute(
                "INSERT INTO pg_temp.fields SELECT lpad(i::text,3,'0'), 'field', 'بن', 'إب' "
                "FROM generate_series(1,$1::int) i",
                n,
            )
            await conn.execute(
                "INSERT INTO pg_temp.fields VALUES ('000','a','قمح','إب'), ('001a','b','بن','عدن')"
            )
            selected = await nl._dispatch_ndvi_drop(conn, {"crop": "بن", "region": "إب"})
            assert selected["scan_limit"] == expected
            assert [r["field_id"] for r in selected["fields"]] == [
                f"{i:03d}" for i in range(1, min(n, expected + 1) + 1)
            ]
    finally:
        await conn.close()
