"""Pin typed session replies and Redis revocation edge cases at the original call sites."""

from __future__ import annotations

import asyncio
import importlib
import json
import time

import httpx
import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def auth_session():
    from tests_v9.service_module import load_service_main

    main = load_service_main("services/auth", required_attrs=("get_current_user",))
    return main, importlib.import_module("routers.session")


@pytest.mark.parametrize("field", ["sub", "role", "tenant_id"])
@pytest.mark.parametrize("value", [" ", 1, True, ["owner"], {"id": "owner"}])
def test_me_rejects_nontext_or_blank_identity(auth_session, field, value):
    _, session = auth_session
    user = {"sub": "u-1", "role": "farmer", "tenant_id": "t-1", field: value}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(session.me(user))
    assert exc.value.status_code == 401


@pytest.mark.parametrize("field", ["email", "full_name"])
@pytest.mark.parametrize("value", [1, True, ["name"], {"ar": "name"}])
def test_me_rejects_nonstrings_in_descriptive_claims(auth_session, field, value):
    _, session = auth_session
    user = {"sub": "u-1", "role": "farmer", "tenant_id": "t-1", field: value}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(session.me(user))
    assert exc.value.status_code == 401


def test_me_retains_nullable_description_contract(auth_session):
    _, session = auth_session
    user = {"sub": "u-1", "role": "farmer", "tenant_id": "t-1", "full_name": "اسم"}
    assert asyncio.run(session.me(user)) == {**user, "email": None}


class _RedisExpiryRecorder:
    def __init__(self):
        self.calls = []

    async def setex(self, name, ttl, value):
        # Redis rejects zero/negative expiry instead of storing an expired entry.
        if not isinstance(ttl, int) or ttl <= 0:
            raise ValueError("invalid expire time")
        self.calls.append((name, ttl, value))


def test_revoke_jti_accepts_numeric_expiry_after_jwt_validation(auth_session, monkeypatch):
    main, _ = auth_session
    redis = _RedisExpiryRecorder()
    monkeypatch.setattr(main, "_redis", redis)
    asyncio.run(main.revoke_jti("fixture-jti", str(int(time.time()) + 60)))
    assert len(redis.calls) == 1
    key, ttl, value = redis.calls[0]
    assert (key, value) == ("sahool:jti:revoked:fixture-jti", "1")
    assert 55 <= ttl <= 60


def test_revoke_jti_does_not_send_expired_ttl_to_redis(auth_session, monkeypatch):
    main, _ = auth_session
    redis = _RedisExpiryRecorder()
    monkeypatch.setattr(main, "_redis", redis)
    asyncio.run(main.revoke_jti("already-expired-jti", int(time.time()) - 1))
    assert redis.calls == []


@pytest.mark.parametrize("backend", [None, "unreachable"])
def test_logout_clears_cookie_but_reports_unconfirmed_revocation(
    auth_session, monkeypatch, backend
):
    main, _ = auth_session

    class UnavailableRedis:
        async def setex(self, *args):
            raise ConnectionError("synthetic unavailable backend")

    monkeypatch.setattr(main, "_redis", None if backend is None else UnavailableRedis())
    token, _ = main.create_access_token(1, "fixture@example.invalid", "owner", "name", "tenant-1")

    async def request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://auth.local",
        ) as client:
            return await client.post(
                "/v1/auth/logout", headers={"Authorization": "Bearer " + token}, json={}
            )

    response = asyncio.run(request())
    assert response.status_code == 503
    assert "Max-Age=0" in response.headers.get("set-cookie", "")
    assert "unavailable backend" not in response.text


def test_logout_refresh_revocation_failure_is_not_reported_as_success(auth_session, monkeypatch):
    main, _ = auth_session

    class RefusedDelete:
        async def delete(self, *args):
            raise ConnectionError("synthetic unavailable backend")

    monkeypatch.setattr(main, "_redis", RefusedDelete())

    async def request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://auth.local",
        ) as client:
            return await client.post("/v1/auth/logout", json={"refresh_token": "fixture-refresh"})

    response = asyncio.run(request())
    assert response.status_code == 503
    assert "Max-Age=0" in response.headers.get("set-cookie", "")


@pytest.mark.parametrize("policy", ["enforce", "observe"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("iat", None),
        ("iat", []),
        ("iat", {}),
        ("iat", float("inf")),
        ("iat", float("-inf")),
        ("iss", ["sahool-auth"]),
        ("iss", {"issuer": "sahool-auth"}),
    ],
)
@pytest.mark.parametrize(
    "method,path,expected", [("GET", "/v1/auth/me", 401), ("POST", "/v1/auth/logout", 200)]
)
def test_malformed_signed_claims_are_refused_without_breaking_logout(
    auth_session, monkeypatch, policy, field, value, method, path, expected
):
    main, _ = auth_session
    monkeypatch.setenv("SAHOOL_ACCESS_TOKEN_CLAIM_POLICY", policy)
    monkeypatch.setattr(main, "_redis", None)
    claims = {
        "sub": "1",
        "role": "owner",
        "tenant_id": "tenant-1",
        "aud": "sahool",
        "iss": "sahool-auth",
        "jti": "fixture-invalid-claim",
        "iat": int(time.time()),
        "exp": int(time.time()) + 120,
        field: value,
    }
    # Sign raw claim bytes: PyJWT's high-level encoder refuses malformed issuers
    # before the application can exercise its decoder boundary.
    token = main.jwt.api_jws.encode(
        json.dumps(claims).encode(), main.JWT_SIGNING_KEY, algorithm=main.JWT_ALGORITHM
    )

    async def request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://auth.local",
        ) as client:
            return await client.request(method, path, headers={"Authorization": "Bearer " + token})

    response = asyncio.run(request())
    assert response.status_code == expected
    if method == "POST":
        assert "Max-Age=0" in response.headers.get("set-cookie", "")
