"""Verify effective specialty grants at the proposal read, including revocation."""

import os
from pathlib import Path
from uuid import uuid4

import pytest
from live_connection import rolled_back_connection

pytestmark = [pytest.mark.integration, pytest.mark.security]


@pytest.mark.asyncio
async def test_owner_still_needs_current_irrigation_specialty(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs migrated PG")
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    from api import platform_runtime
    from api.routers import internal_service as internal
    from api.routers import rbac
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import HTTPException

    monkeypatch.setenv("SAHOOL_ADVISOR_ENGINE_PROPOSALS", "true")
    tenant = str(uuid4())
    farm, field = uuid4().hex, uuid4().hex
    actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "specialist")
    admin = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "admin")
    async with rolled_back_connection() as db:
        monkeypatch.setattr(platform_runtime, "_DB_POOL", db)
        await db.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES ($1,$2::uuid,'test')", farm, tenant
        )
        await db.execute(
            """INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha,crop)
               VALUES ($1,$2::uuid,$3,'test',2,'wheat')""",
            field,
            tenant,
            farm,
        )
        actor.specialties = frozenset({"irrigation"})

        async def denied():
            result = await internal._stored_engine_proposals(actor, field)
            assert result["proposals"] == [] and result["sources_checked"] == []
            assert result["reason_codes"] == ["irrigation_specialty_required"]
            assert "verified_specialty" not in result

        await denied()
        async with platform_runtime.tenant_connection(admin) as conn:
            await rbac.grant_specialty(
                conn, admin, actor.user_id, "irrigation", reason="test authorized reader"
            )
        ok = await internal._stored_engine_proposals(actor, field)
        assert ok["verified_specialty"] == "irrigation" and ok["sources_checked"]
        with pytest.raises(HTTPException) as err:
            await internal._stored_engine_proposals(actor, uuid4().hex)
        assert err.value.status_code == 404
        async with platform_runtime.tenant_connection(admin) as conn:
            await rbac.revoke_specialty(
                conn, admin, actor.user_id, "irrigation", reason="test revoked reader"
            )
        await denied()
        with pytest.raises(HTTPException) as err:
            await internal._stored_engine_proposals(
                internal._service_user(tenant, "service:internal"), field
            )
        assert err.value.status_code == 401
