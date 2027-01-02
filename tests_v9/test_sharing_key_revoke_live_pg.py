"""Exercise sharing-key revocation with concurrent PostgreSQL transactions."""

from __future__ import annotations

import asyncio
import os
from uuid import UUID, uuid4

import pytest

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_pending_validation_observes_the_committed_revocation():
    import asyncpg
    from api.sharing import SharingKeyService, SharingScope

    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        if os.getenv("HIL_CERTIFICATION_REQUIRED") == "1":
            pytest.fail("TEST_DATABASE_URL is required for the sharing revocation check")
        pytest.skip("requires TEST_DATABASE_URL")
    tenant = str(uuid4())
    async with asyncpg.create_pool(url, min_size=2, max_size=2, statement_cache_size=0) as pool:
        async with pool.acquire() as owner, pool.acquire() as reader:
            for conn in (owner, reader):
                await conn.execute("SELECT set_config('app.current_tenant', $1, false)", tenant)
            service = SharingKeyService(pool, conn=owner)
            validator = SharingKeyService(pool, conn=reader)
            key = await service.create_key(tenant, "owner", SharingScope.READ, 1)
            task = None
            try:
                assert (await validator.validate_key(key.key_plaintext)).valid
                assert not await service.revoke_key(key.key_id, str(uuid4()))
                async with owner.transaction():
                    assert await service.revoke_key(key.key_id, tenant)
                    task = asyncio.create_task(validator.validate_key(key.key_plaintext))
                    async with asyncio.timeout(5):
                        while not await owner.fetchval(
                            "SELECT pg_backend_pid() = ANY(pg_blocking_pids($1))",
                            reader.get_server_pid(),
                        ):
                            assert not task.done(), "validation failed to wait for revocation"
                            await asyncio.sleep(0.01)
                result = await asyncio.wait_for(task, timeout=5)
                assert not result.valid and result.reason == "key revoked"
                assert not await service.revoke_key(key.key_id, tenant)
                assert (
                    await owner.fetchval(
                        "SELECT use_count FROM sharing_keys WHERE key_id=$1", UUID(key.key_id)
                    )
                    == 1
                )
            finally:
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                await owner.execute(
                    "DELETE FROM sharing_keys WHERE key_id=$1 AND tenant_id=$2",
                    UUID(key.key_id),
                    UUID(tenant),
                )


@pytest.mark.asyncio
async def test_sharing_key_creation_and_expiry_are_private_and_fail_closed(monkeypatch):
    from api import platform_runtime
    from api.api_models import SharingKeyCreateRequest
    from api.routers import sharing
    from api.sharing import SharingKeyService
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import Response
    from live_connection import rolled_back_connection

    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        if os.getenv("HIL_CERTIFICATION_REQUIRED") == "1":
            pytest.fail("TEST_DATABASE_URL is required for the sharing expiry check")
        pytest.skip("requires TEST_DATABASE_URL")
    user = UserSchema(user_id="owner", tenant_id=str(uuid4()), role=UserRole.OWNER, name_ar="مالك")
    async with rolled_back_connection() as pool:
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        assert await pool.fetchval("SELECT row_security_active('sharing_keys')")
        response = Response()
        result = await sharing.create_sharing_key(
            SharingKeyCreateRequest(scope="read", valid_days=1), response, user
        )
        assert response.headers["Cache-Control"] == "no-store"
        assert result["scope"] == "read" and result["key_plaintext"].startswith("shk_")
        async with platform_runtime.tenant_connection(user) as conn:
            assert await conn.fetchval("SELECT row_security_active('sharing_keys')")
            service = SharingKeyService(pool, conn=conn)
            key_id = UUID(result["key_id"])
            unknown = await service.validate_key("shk_" + uuid4().hex)
            assert not unknown.valid and unknown.reason == "key not found"
            assert (await service.validate_key(result["key_plaintext"])).valid
            await conn.execute(
                "UPDATE sharing_keys SET expires_at=clock_timestamp()-interval '1 second' "
                "WHERE key_id=$1",
                key_id,
            )
            expired = await service.validate_key(result["key_plaintext"])
            assert not expired.valid and expired.reason == "key expired"
            assert (
                await conn.fetchval("SELECT use_count FROM sharing_keys WHERE key_id=$1", key_id)
                == 1
            )
