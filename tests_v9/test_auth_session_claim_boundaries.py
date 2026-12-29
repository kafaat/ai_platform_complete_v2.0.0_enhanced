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


@pytest.mark.parametrize("endpoint", ["verify_request", "verify_confirm"])
def test_unbound_phone_is_explicitly_unsupported_before_any_side_effect(
    auth_session, monkeypatch, endpoint
):
    from types import SimpleNamespace

    main, _ = auth_session
    verification = importlib.import_module("routers.email_verify")

    async def forbidden(*args, **kwargs):
        raise AssertionError("unsupported phone verification must not touch storage or delivery")

    for name in ("check_ip_rate", "check_otp_request_rate", "send_otp", "audit_log"):
        monkeypatch.setattr(main, name, forbidden)
    monkeypatch.setattr(main, "_redis", None)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            getattr(verification, endpoint)(
                SimpleNamespace(channel="phone", code="123456"), None, {"sub": "7"}
            )
        )
    assert exc.value.status_code == 501
    assert exc.value.detail["code"] == "phone_verification_unavailable"
    assert exc.value.detail["supported"] is False


@pytest.mark.parametrize("legacy_phone_flag", [False, True])
def test_verification_status_advertises_actual_supported_channels(
    auth_session, monkeypatch, legacy_phone_flag
):
    from contextlib import asynccontextmanager

    main, _ = auth_session
    verification = importlib.import_module("routers.email_verify")

    class Connection:
        async def fetchrow(self, sql, user_id):
            assert user_id == 7
            return {"verified_email": False, "verified_phone": legacy_phone_flag}

    @asynccontextmanager
    async def acquire():
        yield Connection()

    monkeypatch.setattr(main, "_acquire", acquire)
    result = asyncio.run(verification.verify_status({"sub": "7"}))
    assert result["supported_channels"] == ["email"]
    assert result["unavailable_channels"]["phone"]["supported"] is False
    assert result["verified_email"] is False
    assert result["verified_phone"] is False


def test_email_verification_keeps_its_delivered_contract(auth_session, monkeypatch):
    from types import SimpleNamespace

    from starlette.requests import Request

    main, _ = auth_session
    verification = importlib.import_module("routers.email_verify")
    calls = []

    async def no_op(*args):
        pass

    class Redis:
        async def setex(self, key, ttl, code):
            calls.append(("stored", key, code))

    async def send(channel, destination, code):
        calls.append(("sent", channel, destination, code))
        return True

    for name in ("check_ip_rate", "check_otp_request_rate", "audit_log"):
        monkeypatch.setattr(main, name, no_op)
    monkeypatch.setattr(main, "_redis", Redis())
    monkeypatch.setattr(main, "send_otp", send)
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})
    result = asyncio.run(
        verification.verify_request(
            SimpleNamespace(channel="email"),
            request,
            {"sub": "7", "email": "fixture@example.invalid"},
        )
    )
    assert result["delivered"] is True
    assert calls[0][0] == "stored"
    assert calls[1][1:3] == ("email", "fixture@example.invalid")
    assert calls[0][2] == calls[1][3]


@pytest.mark.parametrize("failure", ["account_read", "access_signing"])
def test_refresh_preparation_failure_preserves_the_existing_token(
    auth_session, monkeypatch, failure
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from starlette.responses import Response

    main, session = auth_session

    class Redis:
        value = "7:tenant-a"

        async def get(self, key):
            assert key == "sahool:refresh:old"
            return self.value

    class Connection:
        async def fetchrow(self, sql, user_id):
            if failure == "account_read":
                raise ConnectionError("synthetic account store failure")
            return dict(
                id=7,
                email="fixture@example.invalid",
                role="farmer",
                full_name="Fixture",
                tenant_id="tenant-a",
                active=True,
                mfa_enabled=False,
            )

    @asynccontextmanager
    async def acquire():
        yield Connection()

    def signing_failure(*args):
        raise ConnectionError("synthetic signing failure")

    redis = Redis()
    monkeypatch.setattr(main, "_redis", redis)
    monkeypatch.setattr(main, "_acquire", acquire)
    monkeypatch.setattr(main, "create_access_token", signing_failure)
    with pytest.raises(ConnectionError):
        asyncio.run(session.refresh_token(SimpleNamespace(refresh_token="old"), None, Response()))
    assert redis.value == "7:tenant-a"


@pytest.mark.parametrize(
    "issued_tenant,current_tenant,accepted",
    [
        (None, None, True),
        ("tenant-a", "tenant-a", True),
        (None, "tenant-a", False),
        ("tenant-a", None, False),
        ("tenant-a", "tenant-b", False),
    ],
)
def test_login_refresh_preserves_current_account_tenant_identity(
    auth_session, monkeypatch, issued_tenant, current_tenant, accepted
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from starlette.requests import Request
    from starlette.responses import Response

    main, session = auth_session
    row = dict(
        id=7,
        email="fixture@example.invalid",
        role="farmer",
        full_name="Fixture",
        tenant_id=issued_tenant,
        active=True,
        password_hash="fixture-hash",
        mfa_enabled=False,
    )
    refresh_issues = []
    revoked = []

    class Connection:
        async def fetchrow(self, sql, *args):
            return row

    @asynccontextmanager
    async def acquire():
        yield Connection()

    async def no_op(*args, **kwargs):
        return None

    async def issue_refresh(user_id, tenant_id, *, previous_token=None):
        refresh_issues.append((user_id, tenant_id, previous_token))
        return "old" if previous_token is None else "next"

    async def revoke(token):
        revoked.append(token)

    expected_tenant = issued_tenant or "tenant_7"

    class Redis:
        async def get(self, key):
            assert key == "sahool:refresh:old"
            return f"7:{expected_tenant}"

    monkeypatch.setattr(main, "_acquire", acquire)
    monkeypatch.setattr(main, "_redis", Redis())
    monkeypatch.setattr(main, "verify_password", lambda *_: True)
    monkeypatch.setattr(main, "_mfa_required_but_missing", lambda *_: False)
    monkeypatch.setattr(main, "set_tile_auth_cookie", lambda *_: None)
    monkeypatch.setattr(main, "create_refresh_token", issue_refresh)
    monkeypatch.setattr(main, "revoke_refresh_token", revoke)
    for name in ("check_ip_rate", "check_lockout", "clear_failed_logins", "audit_log"):
        monkeypatch.setattr(main, name, no_op)
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})
    login = asyncio.run(
        session.login(
            SimpleNamespace(email=row["email"], password="fixture-password"), request, Response()
        )
    )
    assert login.tenant_id == expected_tenant
    assert refresh_issues == [(7, expected_tenant, None)]
    row["tenant_id"] = current_tenant
    call = session.refresh_token(SimpleNamespace(refresh_token="old"), request, Response())
    if accepted:
        refreshed = asyncio.run(call)
        assert refreshed.tenant_id == expected_tenant
        assert refresh_issues[-1] == (7, expected_tenant, "old")
        assert revoked == []
    else:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(call)
        assert exc.value.status_code == 401
        assert len(refresh_issues) == 1
        assert revoked == ["old"]


@pytest.mark.parametrize("ttl", [0, -1, True, 2**63, 2**100])
@pytest.mark.usefixtures("auth_session")
def test_refresh_ttl_is_rejected_before_any_redis_mutation(ttl):
    tokens = importlib.import_module("session_tokens")

    class Redis:
        async def eval(self, *args):
            raise AssertionError("invalid expiry must be rejected before any Redis mutation")

    with pytest.raises(ValueError, match="bounded seconds"):
        asyncio.run(
            tokens.store_refresh_token(
                Redis(),
                token="new",
                user_id=7,
                tenant_id="tenant-a",
                ttl=ttl,
                previous_token="old",
            )
        )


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


@pytest.mark.parametrize("backend", ["there", None])
def test_a_token_without_an_end_is_blocked_by_logout(auth_session, monkeypatch, backend):
    """The observe policy accepts it. It used to log out with a 200 and stay usable."""
    main, _ = auth_session
    monkeypatch.setenv("SAHOOL_ACCESS_TOKEN_CLAIM_POLICY", "observe")

    class Store(dict):
        async def setex(self, key, seconds, value):
            assert seconds >= 365 * 86400
            self[key] = value

        async def exists(self, key):
            return int(key in self)

    monkeypatch.setattr(main, "_redis", Store() if backend else None)
    claims = {
        "sub": "1",
        "role": "owner",
        "tenant_id": "tenant-1",
        "aud": "sahool",
        "iss": "sahool-auth",
        "jti": "fixture-no-end",
        "iat": int(time.time()),
    }
    token = main.jwt.encode(claims, main.JWT_SIGNING_KEY, algorithm=main.JWT_ALGORITHM)

    async def request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
            base_url="http://auth.local",
            headers={"Authorization": "Bearer " + token},
        ) as client:
            before = await client.get("/v1/auth/me")
            left = await client.post("/v1/auth/logout", json={})
            return before, left, await client.get("/v1/auth/me")

    before, left, after = asyncio.run(request())
    assert left.status_code == (200 if backend else 503)
    if backend:
        assert (before.status_code, after.status_code) == (200, 401)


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
