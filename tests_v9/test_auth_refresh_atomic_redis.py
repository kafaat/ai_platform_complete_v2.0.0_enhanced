"""Refresh replacement/index consistency on an owned, socket-only Redis process.

No shared TEST_REDIS_URL is used and no network listener is opened. Set
TEST_REDIS_SERVER_BIN to a local redis-server binary to run this integration witness.
Family reuse detection and lost-response recovery remain outside this bounded repair.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
import redis.asyncio as redis
from redis.exceptions import ResponseError

# The existing Unit Tests job installs a pinned Redis binary and sets the required
# flag; each witness owns a separate process just like test_redis_acl_per_service.py.
pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "refresh_atomic_native", ROOT / "services/auth/session_tokens.py"
)
tokens = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tokens)


@pytest.fixture(scope="module")
def owned_redis_socket():
    binary = (
        os.getenv("TEST_REDIS_SERVER_BIN")
        or os.getenv("REDIS_SERVER_BIN")
        or shutil.which("redis-server")
    )
    if not binary:
        if os.getenv("REDIS_ACL_LIVE_REQUIRED") == "1":
            pytest.fail("Redis is required by CI for the native refresh transaction witness")
        pytest.skip("local redis-server required for the native atomicity witness")
    with tempfile.TemporaryDirectory(prefix="sahool-refresh-") as temporary:
        directory = Path(temporary)
        socket_path = directory / "redis.sock"
        with (directory / "redis.log").open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                [
                    binary,
                    "--port",
                    "0",
                    "--unixsocket",
                    str(socket_path),
                    "--unixsocketperm",
                    "700",
                    "--save",
                    "",
                    "--appendonly",
                    "no",
                ],
                cwd=directory,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + 5
                while not socket_path.exists() and time.monotonic() < deadline:
                    if process.poll() is not None:
                        log.flush()
                        detail = (directory / "redis.log").read_text(encoding="utf-8")[-1500:]
                        pytest.fail("owned Redis exited before opening its local socket: " + detail)
                    time.sleep(0.02)
                assert socket_path.exists(), "owned Redis did not become ready"
                yield str(socket_path)
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


async def store(client, token, *, previous=None, tenant="tenant-a", ttl=90):
    return await tokens.store_refresh_token(
        client,
        token=token,
        user_id=7,
        tenant_id=tenant,
        ttl=ttl,
        previous_token=previous,
    )


async def test_real_redis_registers_token_and_user_index_together(owned_redis_socket):
    async with redis.Redis(unix_socket_path=owned_redis_socket, decode_responses=True) as client:
        await client.flushdb()
        assert await store(client, "first")
        assert await client.get("sahool:refresh:first") == "7:tenant-a"
        assert await client.smembers("sahool:user:refreshset:7") == {"first"}
        assert 0 < await client.ttl("sahool:user:refreshset:7") <= 90
        assert not await store(client, "first")


async def test_real_redis_concurrent_rotation_has_one_indexed_successor(owned_redis_socket):
    async with redis.Redis(unix_socket_path=owned_redis_socket, decode_responses=True) as client:
        await client.flushdb()
        assert await store(client, "old")
        results = await asyncio.gather(
            *(store(client, f"next-{i}", previous="old") for i in range(20))
        )
        assert sum(results) == 1
        successor = f"next-{results.index(True)}"
        assert await client.get("sahool:refresh:old") is None
        assert await client.smembers("sahool:user:refreshset:7") == {successor}
        assert await client.get(f"sahool:refresh:{successor}") == "7:tenant-a"
        assert (
            await client.ttl("sahool:user:refreshset:7")
            >= await client.ttl(f"sahool:refresh:{successor}")
            > 0
        )


async def test_real_redis_revoked_predecessor_cannot_be_replaced(owned_redis_socket):
    async with redis.Redis(unix_socket_path=owned_redis_socket, decode_responses=True) as client:
        await client.flushdb()
        await store(client, "old")
        await client.delete("sahool:refresh:old")
        assert not await store(client, "new", previous="old")
        assert await client.get("sahool:refresh:new") is None
        assert "new" not in await client.smembers("sahool:user:refreshset:7")


async def test_real_redis_user_revocation_cannot_leave_a_racing_successor(owned_redis_socket):
    async with redis.Redis(unix_socket_path=owned_redis_socket, decode_responses=True) as client:
        for index in range(20):
            await client.flushdb()
            await store(client, f"old-{index}")
            await asyncio.gather(
                store(client, f"new-{index}", previous=f"old-{index}"),
                tokens.revoke_user_refresh_tokens(client, 7),
            )
            assert await client.get(f"sahool:refresh:old-{index}") is None
            assert await client.get(f"sahool:refresh:new-{index}") is None
            assert not await client.exists("sahool:user:refreshset:7")


async def test_real_redis_rotation_requires_the_same_user_and_tenant_value(owned_redis_socket):
    async with redis.Redis(unix_socket_path=owned_redis_socket, decode_responses=True) as client:
        await client.flushdb()
        await store(client, "old")
        assert not await store(client, "new", previous="old", tenant="tenant-b")
        assert await client.get("sahool:refresh:old") == "7:tenant-a"
        assert await client.get("sahool:refresh:new") is None


async def test_real_redis_wrong_index_type_refuses_before_consuming_old_token(owned_redis_socket):
    async with redis.Redis(unix_socket_path=owned_redis_socket, decode_responses=True) as client:
        await client.flushdb()
        await store(client, "old")
        await client.delete("sahool:user:refreshset:7")
        await client.set("sahool:user:refreshset:7", "wrong-type")
        with pytest.raises(ResponseError, match="invalid type"):
            await store(client, "new", previous="old")
        assert await client.get("sahool:refresh:old") == "7:tenant-a"
        assert await client.get("sahool:refresh:new") is None


async def test_real_redis_shorter_token_ttl_does_not_expire_the_index_early(owned_redis_socket):
    async with redis.Redis(unix_socket_path=owned_redis_socket, decode_responses=True) as client:
        await client.flushdb()
        await store(client, "long", ttl=300)
        await store(client, "short", ttl=30)
        assert await client.ttl("sahool:user:refreshset:7") >= await client.ttl(
            "sahool:refresh:long"
        )
        assert await client.smembers("sahool:user:refreshset:7") == {"long", "short"}


@pytest.mark.parametrize("ttl", [0, -1, True, 2**63])
async def test_invalid_ttl_cannot_consume_existing_token(owned_redis_socket, ttl):
    async with redis.Redis(unix_socket_path=owned_redis_socket, decode_responses=True) as client:
        await client.flushdb()
        await store(client, "old")
        with pytest.raises(ValueError):
            await store(client, "new", previous="old", ttl=ttl)
        assert await client.get("sahool:refresh:old") == "7:tenant-a"
