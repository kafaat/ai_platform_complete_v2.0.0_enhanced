"""Enrollment capabilities use auth's narrow Redis ACL, never a broad MFA grant."""

import asyncio
import importlib
import time

import pytest

from tests_v9.test_redis_acl_per_service import (
    _argv,
    _live_required,
    _login,
    _matrix,
    _password_for,
    _redis_server_bin,
    _running_server,
    _user_rules,
)


@pytest.mark.unit
def test_enrollment_keys_are_granted_only_to_auth():
    key = "sahool:mfa:enrollment:*"
    users = _matrix()["servers"]["sahool-redis-state"]["users"]
    assert key in users["sahool-auth"]["keys"]
    rules = _user_rules(_argv("sahool-redis-state"))
    assert "~" + key in rules["sahool-auth"]
    assert "~sahool:mfa:*" not in rules["sahool-auth"]
    assert {"get", "setex", "getdel"} <= set(users["sahool-auth"]["commands"])
    for name, user in users.items():
        if name != "sahool-auth":
            assert key not in user["keys"]


@pytest.mark.integration
def test_live_auth_enrollment_roundtrip_and_cross_namespace_denial(tmp_path):
    redis = pytest.importorskip("redis")
    binary = _redis_server_bin()
    if not binary:
        if _live_required():
            pytest.fail("REDIS_ACL_LIVE_REQUIRED=1 requires redis-server")
        pytest.skip("redis-server unavailable")
    users = _matrix()["servers"]["sahool-redis-state"]["users"]
    with _running_server(binary, "sahool-redis-state", tmp_path) as (port, _admin):
        with _login(
            port, "sahool-auth", _password_for(users["sahool-auth"]["password_env"])
        ) as auth:
            key = "sahool:mfa:enrollment:review-proof"
            assert auth.setex(key, 300, "digest")
            assert auth.get(key) == "digest"
            assert auth.getdel(key) == "digest"
            assert auth.getdel(key) is None
            for other in ("sahool:mfa:other:proof", "sahool:outside:proof"):
                with pytest.raises(redis.exceptions.NoPermissionError):
                    auth.setex(other, 300, "denied")
        name = "sahool-platform-denylist"
        with _login(port, name, _password_for(users[name]["password_env"])) as platform:
            with pytest.raises(redis.exceptions.NoPermissionError):
                platform.get(key)


@pytest.mark.integration
def test_live_auth_may_block_a_token_with_and_without_an_end(tmp_path):
    """A store in memory took the SET that this user is not granted: the logout then blocked nothing."""
    pytest.importorskip("redis")
    from redis import asyncio as aioredis

    from shared.security.token_revocation import JTI_REVOKED_KEY
    from tests_v9.service_module import load_service_main

    binary = _redis_server_bin()
    if not binary:
        if _live_required():
            pytest.fail("REDIS_ACL_LIVE_REQUIRED=1 requires redis-server")
        pytest.skip("redis-server unavailable")
    load_service_main("services/auth", required_attrs=("get_current_user",))
    revoke = importlib.import_module("session_tokens").revoke_access_jti
    users = _matrix()["servers"]["sahool-redis-state"]["users"]
    now = time.time()

    async def block(port):
        password = _password_for(users["sahool-auth"]["password_env"])
        async with aioredis.Redis(
            host="127.0.0.1", port=port, username="sahool-auth", password=password
        ) as auth:
            await revoke(auth, "ends", now + 60, now=now)
            await revoke(auth, "no-end", None, now=now)

    with _running_server(binary, "sahool-redis-state", tmp_path) as (port, admin):
        asyncio.run(block(port))
        name = "sahool-platform-denylist"
        with _login(port, name, _password_for(users[name]["password_env"])) as platform:
            for jti in ("ends", "no-end"):
                assert platform.exists(JTI_REVOKED_KEY.format(jti=jti)) == 1
        assert admin.ttl(JTI_REVOKED_KEY.format(jti="no-end")) > 365 * 86400
