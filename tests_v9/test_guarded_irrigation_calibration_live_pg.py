"""Exercise the guarded RAW lifecycle through FastAPI in a rolled-back RLS transaction."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from live_connection import LiveConnection, rolled_back_connection

pytestmark = [pytest.mark.integration, pytest.mark.security]


@asynccontextmanager
async def _seedable_connection():
    # The app has SELECT only on farm_access_grants. Keep even grant setup inside
    # rollback and run every HTTP request with the actual application role.
    import asyncpg

    if not os.getenv("TEST_DATABASE_ADMIN_URL"):
        pytest.skip("needs TEST_DATABASE_ADMIN_URL to seed grants")
    async with rolled_back_connection() as app:
        role = await app.fetchval("SELECT format('SET LOCAL ROLE %I',current_user)")
    conn = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"], timeout=5)
    outer = conn.transaction()
    await outer.start()
    try:
        db = LiveConnection(conn)
        db.application_role = role
        yield db
    finally:
        await outer.rollback()
        await conn.close()


@asynccontextmanager
async def _scenario(monkeypatch, *, seed_grant=False):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs a migrated TEST_DATABASE_URL")
    pytest.importorskip("asyncpg")
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    from api import platform_runtime
    from api.routers import calibration
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    tenant, farm, field, season = (str(uuid4()) for _ in range(4))
    async with _seedable_connection() if seed_grant else rolled_back_connection() as db:
        await db.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,'owner')", farm, tenant
        )
        await db.execute(
            """INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha,crop,gov,
                                  irrigation_type,lat,lon,elevation_m)
               VALUES($1,$2::uuid,$3,'test',2,'wheat','إب','drip',15,44,2200)""",
            field,
            tenant,
            farm,
        )
        await db.execute(
            """INSERT INTO seasons(season_id,tenant_id,field_id,crops,sowing_date,status)
               VALUES($1,$2::uuid,$3,'["wheat"]',CURRENT_DATE-30,'active')""",
            season,
            tenant,
            field,
        )
        await db.execute(
            """INSERT INTO calibration_override
               (tenant_id,region,override_values,source_ar,validated,created_by)
               VALUES($1::uuid,'ibb','{"raw_fraction":0.46}'::jsonb,'تجربة حقلية',true,'test')""",
            tenant,
        )
        monkeypatch.setattr(platform_runtime, "_DB_POOL", db)
        actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
        app = FastAPI()
        app.include_router(calibration.router)
        app.dependency_overrides[calibration.get_current_user] = lambda: actor
        change = {
            "action": "activate",
            "raw_fraction": 0.46,
            "evidence_ref": "trial-7",
            "evidence_sha256": "a" * 64,
            "valid_until": (datetime.now(UTC) + timedelta(days=10)).isoformat(),
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

            async def request(status=200, *, legacy=False, **overrides):
                body = {"action": "preview", "expected_season_id": season, "change": change}
                response = await client.post(
                    f"/api/v1/calibration/fields/{field}/irrigation-raw",
                    json={**(change if legacy else body), **overrides},
                )
                assert response.status_code == status, response.text
                return response.json()

            async def count():
                return await db.fetchval(
                    "SELECT count(*) FROM calibration_audit WHERE tenant_id=$1::uuid", tenant
                )

            yield request, count, db, actor, change


def test_preview_is_read_only_and_consumes_one_scope_once(monkeypatch):
    async def run():
        async with _scenario(monkeypatch) as (request, count, _, actor, change):
            preview = await request()
            assert preview["mode"] == "preview" and preview["actor_id"] == actor.user_id
            assert preview["tenant_id"] == actor.tenant_id and preview["farm_id"]
            assert preview["stage"] and preview["crop"] == "wheat" and preview["region"] == "ibb"
            assert preview["raw_fraction"] == 0.46 and preview["current_fraction"] is None
            assert preview["effect"] == {"takes_effect": None, "reason": "no_water_ledger"}
            assert "trial-7" not in str(preview) and "version" not in preview
            assert await count() == 0
            confirm = {"action": "confirm", "expected_scope_digest": preview["scope_digest"]}
            first = await request(**confirm)
            assert first["mode"] == "confirmed" and first["version"]
            await request(409, **confirm)
            again = await request()
            assert again["unchanged"] and again["current_fraction"] == 0.46
            same = await request(action="confirm", expected_scope_digest=again["scope_digest"])
            assert same["version"] == first["version"] and await count() == 1
            revoke = {"action": "revoke", "evidence_ref": "trial-8", "evidence_sha256": "b" * 64}
            removal = await request(change=revoke)
            assert removal["current_fraction"] == 0.46 and removal["raw_fraction"] is None
            assert await count() == 1
            confirm.update(expected_scope_digest=removal["scope_digest"], change=revoke)
            assert (await request(**confirm))["action"] == "revoke"
            await request(409, **confirm)
            assert await count() == 2
            legacy = await request(legacy=True)
            assert legacy["evidence_ref"] == change["evidence_ref"] and "mode" not in legacy
            assert await count() == 3

    asyncio.run(run())


@pytest.mark.parametrize("drift", ["actor", "input", "sowing", "override", "season", "access"])
def test_confirmation_rechecks_scope_under_lock(monkeypatch, drift):
    async def run():
        async with _scenario(monkeypatch) as (request, count, db, actor, change):
            from core.canonical_schemas import UserRole

            digest = (await request())["scope_digest"]
            if drift == "actor":
                actor.user_id = str(uuid4())
            elif drift == "access":
                actor.role = UserRole.AGRONOMIST  # permission, no grant on this farm
            elif drift == "input":
                change["evidence_ref"] = "another"
            elif drift == "sowing":
                await db.execute(
                    "UPDATE seasons SET sowing_date=sowing_date-1 WHERE tenant_id=$1::uuid",
                    actor.tenant_id,
                )
            elif drift == "season":
                await db.execute(
                    "UPDATE seasons SET status='closed' WHERE tenant_id=$1::uuid", actor.tenant_id
                )
            elif drift == "override":
                await db.execute(
                    "UPDATE calibration_override SET updated_at=clock_timestamp() WHERE tenant_id=$1::uuid",
                    actor.tenant_id,
                )
            await request(
                403 if drift == "access" else 409,
                action="confirm",
                expected_scope_digest=digest,
            )
            assert await count() == 0

    asyncio.run(run())


def test_invalid_envelopes_and_wrong_tenant_or_role_never_write(monkeypatch):
    async def run():
        async with _scenario(monkeypatch) as (request, count, _, actor, change):
            from core.canonical_schemas import UserRole

            await request(422, action="confirm")
            await request(422, expected_scope_digest="a" * 64)
            await request(422, change={**change, "action": "revoke"})
            await request(422, change={**change, "evidence_sha256": None})
            await request(409, change={**change, "raw_fraction": 0.55})
            await request(409, expected_season_id=str(uuid4()))
            actor.role = UserRole.VIEWER
            await request(403)
            actor.role = UserRole.OWNER
            actor.tenant_id = str(uuid4())
            await request(404)
            assert await count() == 0

    asyncio.run(run())


@pytest.mark.parametrize("revoke_grant", [False, True])
def test_scoped_nonowner_can_only_confirm_with_live_grant_and_consumed_review(
    monkeypatch, revoke_grant
):
    async def run():
        async with _scenario(monkeypatch, seed_grant=True) as (request, count, db, actor, change):
            from api.calibration_ingest import consume_stress_review
            from api.farm_scope import insert_tenant_grants
            from core.canonical_schemas import UserRole

            # With the optional RLS switch off, the endpoint itself still checks every grant.
            monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "off" if revoke_grant else "on")
            tenant = actor.tenant_id
            farm = await db.fetchval("SELECT farm_id FROM farms WHERE tenant_id=$1::uuid", tenant)
            await insert_tenant_grants(db, tenant, [(actor.user_id, farm, "reviewer")])
            await db.execute(db.application_role)
            assert not await db.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
            actor.role = UserRole.MANAGER if revoke_grant else UserRole.AGRONOMIST
            review = {
                "action": "activate",
                "review_id": str(uuid4()),
                "valid_until": change["valid_until"],
            }
            await request(409, change=review)
            await consume_stress_review(
                db,
                tenant,
                "ibb",
                "reviewer",
                {**review, "cohort_digest": "b" * 64},
                "test",
                {"raw_fraction": 0.46},
            )
            preview = await request(change=review)
            assert preview["raw_fraction"] == 0.46 and preview["farm_id"] == farm
            assert await count() == 1  # only the review
            if revoke_grant:
                await db.execute("RESET ROLE")
                await db.execute("SELECT set_config('app.current_role','owner',true)")
                await db.execute(
                    """UPDATE farm_access_grants SET is_active=FALSE WHERE tenant_id=$1::uuid
                       AND user_id=$2 AND farm_id=$3""",
                    tenant,
                    actor.user_id,
                    farm,
                )
                await db.execute(db.application_role)
            await request(
                403 if revoke_grant else 200,
                change=review,
                action="confirm",
                expected_scope_digest=preview["scope_digest"],
            )
            assert await count() == (1 if revoke_grant else 2)

    asyncio.run(run())


def test_farm_access_is_refreshed_after_waiting_for_the_saved_override(monkeypatch):
    async def run():
        async with _scenario(monkeypatch) as (request, count, _, _, _):
            from api import farm_scope

            preview = await request()
            load = farm_scope.require_server_farm_scope
            reads = 0

            async def access_changed(conn, user, *, refresh=False):
                nonlocal reads
                assert refresh
                reads += 1
                await load(conn, user, refresh=refresh)
                if reads == 2:
                    # Simulate loss of access during lock acquisition.
                    user.farm_access_all = False
                    user.farm_ids_access = []

            monkeypatch.setattr(farm_scope, "require_server_farm_scope", access_changed)
            await request(403, action="confirm", expected_scope_digest=preview["scope_digest"])
            assert reads == 2 and await count() == 0

    asyncio.run(run())


def test_guarded_calibration_rechecks_access_after_insert_before_return(monkeypatch):
    """An operator commits revocation on a second connection while the HTTP transaction is open."""
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")

    async def run():
        if not os.getenv("TEST_DATABASE_ADMIN_URL") or not os.getenv("TEST_DATABASE_URL"):
            pytest.skip("needs both application and operator roles")
        asyncpg = pytest.importorskip("asyncpg")
        admin = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"], timeout=5)
        farm = str(uuid4())
        seeded = False
        try:
            async with _scenario(monkeypatch, seed_grant=True) as (request, count, db, actor, _):
                from api import calibration_ingest
                from core.canonical_schemas import UserRole

                tenant = str(actor.tenant_id)
                async with admin.transaction():
                    await admin.execute(
                        "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,'scope')",
                        farm,
                        tenant,
                    )
                    await admin.execute(
                        "INSERT INTO farm_access_grants(tenant_id,user_id,farm_id,granted_by) "
                        "VALUES($1::uuid,$2,$3,'fixture')",
                        tenant,
                        actor.user_id,
                        farm,
                    )
                seeded = True
                await db.execute(
                    "UPDATE fields SET farm_id=$1 WHERE tenant_id=$2::uuid", farm, tenant
                )
                await db.execute(db.application_role)
                actor.role = UserRole.AGRONOMIST
                preview = await request()
                assert preview["farm_id"] == farm
                inserted, withdrawn = asyncio.Event(), asyncio.Event()
                record = calibration_ingest.record_irrigation_calibration

                async def after_insert(*args, **kwargs):
                    answer = await record(*args, **kwargs)
                    assert answer["version"] and await count() == 1
                    inserted.set()
                    await asyncio.wait_for(withdrawn.wait(), timeout=5)
                    return answer

                async def withdraw():
                    await asyncio.wait_for(inserted.wait(), timeout=5)
                    assert (
                        await admin.execute(
                            "UPDATE farm_access_grants SET is_active=false "
                            "WHERE tenant_id=$1::uuid AND farm_id=$2 AND user_id=$3",
                            tenant,
                            farm,
                            actor.user_id,
                        )
                        == "UPDATE 1"
                    )
                    withdrawn.set()

                monkeypatch.setattr(
                    calibration_ingest, "record_irrigation_calibration", after_insert
                )
                await asyncio.gather(
                    withdraw(),
                    request(403, action="confirm", expected_scope_digest=preview["scope_digest"]),
                )
                assert await count() == 0
        finally:
            try:
                if seeded:
                    async with admin.transaction():
                        await admin.execute(
                            "DELETE FROM farm_access_grants WHERE tenant_id=$1::uuid AND farm_id=$2",
                            tenant,
                            farm,
                        )
                        await admin.execute(
                            "DELETE FROM farms WHERE tenant_id=$1::uuid AND farm_id=$2",
                            tenant,
                            farm,
                        )
            finally:
                await admin.close()

    asyncio.run(run())
