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
