"""D01 field water ledger source contracts on migrated, disposable PostgreSQL."""

import asyncio
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import sys
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sahool-platform"))
pytestmark = pytest.mark.integration


def _run(case):
    if not os.getenv("TEST_DATABASE_URL") or not os.getenv("TEST_DATABASE_ADMIN_URL"):
        pytest.skip("requires disposable PostgreSQL and an RLS role")
    import asyncpg
    import httpx
    from fastapi import FastAPI
    from api import platform_runtime
    from api.routers import irrigation, water_ledger
    from core.canonical_schemas import UserRole, UserSchema

    async def run():
        admin = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"])
        pool = await asyncpg.create_pool(os.environ["TEST_DATABASE_URL"], min_size=1, max_size=5)
        previous = platform_runtime._DB_POOL
        platform_runtime._DB_POOL = pool
        app = FastAPI()
        app.include_router(water_ledger.router)
        app.include_router(irrigation.router)
        tenants = [str(uuid4()) for _ in range(2)]
        fields = [f"f-{uuid4().hex}" for _ in range(3)]
        farms = [f"farm-{uuid4().hex}" for _ in range(3)]
        ids = [str(uuid4()) for _ in range(4)]
        actor = [0, 0, "owner"]

        def current():
            return UserSchema(ids[actor[1]], tenants[actor[0]], UserRole(actor[2]), "water")

        app.dependency_overrides[platform_runtime.get_current_user] = current
        try:
            assert not await pool.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
            for index, field in enumerate(fields):
                tenant = tenants[int(index == 2)]
                await admin.execute("INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2,'test')",
                                    farms[index], tenant)
                await admin.execute(
                    "INSERT INTO fields(field_id,tenant_id,farm_id,name) VALUES($1,$2,$3,'test')",
                    field, tenant, farms[index],
                )
            for person in ids[1:]:
                await admin.execute(
                    "INSERT INTO farm_access_grants(tenant_id,user_id,farm_id,granted_by) "
                    "VALUES ($1,$2,$3,'journey')", tenants[0], person, farms[0],
                )
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
                await case(client, admin, fields, actor)
        finally:
            platform_runtime._DB_POOL = previous
            for table in ("irrigation_water_quality_samples", "field_irrigation_source_assignments",
                          "irrigation_water_sources", "irrigation_projects", "commands",
                          "farm_access_grants", "fields", "farms"):
                await admin.execute(f"DELETE FROM {table} WHERE tenant_id=ANY($1::uuid[])", tenants)
            await pool.close()
            await admin.close()

    asyncio.run(run())


def path(field):
    return f"/api/v1/fields/{field}/water-ledger"


async def post(client, field, data, key=None):
    return await client.post(path(field), json=data, headers={"Idempotency-Key": key or str(uuid4())})


def registration(name):
    return dict(source_action="register", name=name, source_type="well",
                maximum_allowed_ec_ds_m="3", limit_ref="spec-1")


async def create(client, field, name):
    response = await post(client, field, registration(name))
    assert response.status_code == 200, response.text
    return response.json()["source_id"]


async def view(client, field):
    response = await client.get(path(field) + "?view=sources")
    assert response.status_code == 200, response.text
    return response.json()


def mix(version, *pairs):
    return {"source_action": "replace_mix", "expected_revision": version,
            "sources": [{"source_id": k, "mixing_ratio": v} for k, v in pairs]}


def test_d01_creation_replay_and_binding_only():
    async def case(client, db, fields, actor):
        field = fields[0]
        key = str(uuid4())
        req = registration("first")
        a = await post(client, field, req, key)
        assert a.status_code == 200, a.text
        assert a.json() == (await post(client, field, req, key)).json()
        assert (await post(client, field, registration("edited"), key)).status_code == 409
        assert (await client.post(path(field), json=req)).status_code == 400
        assert (await post(client, field, {**req, "ledger_date": "2026-01-01"})).status_code == 422
        state = await view(client, field)
        assert len(state["sources"]) == 1 and not state["assignments"]
        assert not await db.fetchval(
            "SELECT EXISTS (SELECT 1 FROM irrigation_water_allocations WHERE water_source_id=$1)",
            a.json()["source_id"],
        )
    _run(case)


def test_d01_refuses_cross_farm_and_tenant_and_retired():
    async def case(client, db, fields, actor):
        a, b, other = fields
        source = await create(client, a, "own")
        foreign = await create(client, b, "another farm")
        actor[:] = [1, 0, "owner"]
        alien = await create(client, other, "other tenant")
        actor[:] = [0, 1, "manager"]
        for field in (b, other):
            assert (await client.get(path(field) + "?view=sources")).status_code == 404
        await db.execute("UPDATE irrigation_projects SET lifecycle_state='retired' "
                         "WHERE id=(SELECT project_id FROM irrigation_water_sources WHERE id=$1)", source)
        state = await view(client, a)
        assert not state["sources"][0]["selectable"]
        for sid in (source, foreign, alien):
            result = await post(client, a, mix(state["revision"], (sid, 1)))
            assert result.status_code == 409
        assert not (await view(client, a))["assignments"]
    _run(case)


def test_d01_simultaneous_edits_and_half_open_history():
    async def case(client, db, fields, actor):
        f = fields[0]
        a, b = [await create(client, f, name) for name in ("a", "b")]
        initial = (await view(client, f))["revision"]
        for entries in [[], [(a, 50), (b, 50)], [(a, 0.2)], [(a, 0.5), (a, 0.5)]]:
            assert (await post(client, f, mix(initial, *entries))).status_code == 422
        first = await post(client, f, mix(initial, (a, "0.3"), (b, "0.7")))
        state = await view(client, f)
        assert first.json()["revision"] == state["revision"]
        assert [float(s["mixing_ratio"]) for s in state["assignments"]] == [0.3, 0.7]
        edits = await asyncio.gather(*(post(client, f, mix(state["revision"], (s, 1))) for s in (a, b)))
        assert sorted(r.status_code for r in edits) == [200, 409]
        latest = await view(client, f)
        assert len(latest["assignments"]) == 1
        assert latest["revision"] == next(r.json()["revision"] for r in edits if r.status_code == 200)
        assert await db.fetchval(
            "SELECT count(*) FROM field_irrigation_source_assignments WHERE field_id=$1 AND valid_to=$2",
            f, datetime.fromisoformat(latest["assignments"][0]["valid_from"]),
        ) == 2
    _run(case)
