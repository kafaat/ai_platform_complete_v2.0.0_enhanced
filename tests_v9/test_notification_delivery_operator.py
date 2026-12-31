"""A trusted export is authenticated separately from the operator recording the receipt."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import secrets
import sys
from functools import partial
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts.ops import notification_delivery as operator


@pytest.fixture
def evidence(monkeypatch):
    signer = Ed25519PrivateKey.generate()
    pin = base64.b64encode(signer.public_key().public_bytes_raw()).decode()
    monkeypatch.setenv("SAHOOL_NOTIFICATION_RECEIPT_PUBLIC_KEY", pin)
    monkeypatch.setenv("SAHOOL_PLATFORM_URL", "https://notification.test")
    monkeypatch.setenv("SAHOOL_OPERATOR_TOKEN", secrets.token_hex(24))
    tenant = str(uuid4())
    record = {
        "tenant_id": tenant,
        "provider": "isolated",
        "provider_receipt_id": uuid4().hex,
        "observed_at": "2025-01-01T00:00:00Z",
        "alert_key": "alert-" + uuid4().hex,
        "channel": "push",
        "status": "sent",
        "error": None,
    }

    def signed(**changes):
        observed = {**record, **changes}
        canonical = json.dumps(
            observed, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
        sig = signer.sign(b"sahool.notification.delivery.v1\n" + canonical)
        return json.dumps(
            {"receipt": observed, "signature": base64.b64encode(sig).decode()}
        ).encode()

    return record, signed


@pytest.mark.unit
@pytest.mark.parametrize(
    "failure", ["signature", "tenant", "provider", "queued", "future", "error"]
)
def test_unverified_receipt_fails_before_any_http(evidence, failure):
    record, signed = evidence
    samples = {
        "signature": signed().replace(b'"sent"', b'"delivered"'),
        "tenant": signed(tenant_id=str(uuid4())),
        "provider": signed(provider_receipt_id=""),
        "queued": signed(status="queued"),
        "future": signed(observed_at="2099-01-01T00:00:00Z"),
        "error": signed(error="failure"),
    }
    transport = httpx.MockTransport(lambda request: pytest.fail("unexpected outbound request"))
    with pytest.raises((operator.Refused, operator.InvalidSignature)):
        asyncio.run(operator.run(record["tenant_id"], samples[failure], transport=transport))


@pytest.mark.unit
@pytest.mark.parametrize(
    "failure",
    ["account", "redirect", "status", "channel", "alert_key", "error", "delivery_id", "tenant_id"],
)
def test_cli_refuses_unmatched_confirmations_and_never_prints_credentials(
    monkeypatch, capsys, evidence, failure
):
    record, signed = evidence
    sent = []
    token = os.environ["SAHOOL_OPERATOR_TOKEN"]

    def reply(request):
        assert request.headers["Authorization"] == "Bearer " + token
        if request.url.path == "/api/v1/me":
            tenant = str(uuid4()) if failure == "account" else record["tenant_id"]
            return httpx.Response(200, json={"tenant_id": tenant, "user_id": "u1"})
        assert request.url.path == "/api/v1/notifications/delivery"
        sent.append(json.loads(request.content))
        if failure == "redirect":
            return httpx.Response(307, headers={"Location": "https://other.test/"})
        data = {"delivery_id": str(uuid4()), **sent[0], failure: "private-response"}
        return httpx.Response(200, json=data)

    monkeypatch.setattr(
        operator, "run", partial(operator.run, transport=httpx.MockTransport(reply))
    )
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(signed())))
    assert operator.main(["--tenant", record["tenant_id"]]) == 1
    out, err = capsys.readouterr()
    assert not out and err
    assert all(
        value not in err for value in (token, "private-response", record["provider_receipt_id"])
    )
    expected = {k: record[k] for k in ("alert_key", "status", "channel", "error")}
    assert sent == ([] if failure == "account" else [expected])


@pytest.mark.integration
@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL") or not os.getenv("TEST_DATABASE_ADMIN_URL"),
    reason="requires the migrated field copy with separate application and fixture roles",
)
def test_signed_receipt_under_platform_auth_and_real_rls(monkeypatch, evidence):
    import asyncpg
    from fastapi import FastAPI

    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services/sahool-platform")
    )
    monkeypatch.delenv("DENYLIST_REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    from api import platform_runtime as runtime
    from api.routers import me, notifications
    from core.canonical_schemas import UserRole, UserSchema

    app = FastAPI()
    app.include_router(me.router)
    app.include_router(notifications.router)
    secret = secrets.token_hex(32)
    monkeypatch.setattr(runtime, "JWT_SECRET", secret)
    monkeypatch.setattr(runtime, "JWT_VERIFY_KEY", secret)
    monkeypatch.setattr(runtime, "JWT_VERIFY_ALGORITHM", "HS256")
    monkeypatch.setattr(runtime, "_DENYLIST", runtime.InMemoryDenylist())
    record, signed = evidence
    tenant = record["tenant_id"]
    actor = UserSchema("reviewer", tenant, UserRole.MANAGER, "operator")
    transport = httpx.ASGITransport(app=app)

    async def scenario():
        async with asyncpg.create_pool(
            os.environ["TEST_DATABASE_URL"], min_size=1, max_size=3
        ) as pool:
            assert not await pool.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
            monkeypatch.setattr(runtime, "_DB_POOL", pool)
            with pytest.raises(operator.Refused, match="401"):
                await operator.run(tenant, signed(), transport=transport)
            monkeypatch.setenv("SAHOOL_OPERATOR_TOKEN", runtime.create_token(actor))
            first = await operator.run(tenant, signed(), transport=transport)
            assert first["status"] == "sent"
            assert first == await operator.run(tenant, signed(), transport=transport)
            confirmed = await operator.run(tenant, signed(status="delivered"), transport=transport)
            assert confirmed == {**first, "status": "delivered"}
            with pytest.raises(operator.Refused, match="409"):
                await operator.run(tenant, signed(), transport=transport)
            async with runtime.tenant_connection(actor) as conn:
                rows = await conn.fetch(
                    "SELECT status FROM notification_delivery WHERE alert_key=$1",
                    record["alert_key"],
                )
                assert [row["status"] for row in rows] == ["delivered"]
                assert (
                    await conn.fetchval(
                        "SELECT count(*) FROM events WHERE entity_type='notification_delivery' AND entity_id=$1",
                        first["delivery_id"],
                    )
                    == 2
                )
            other = UserSchema("operator", str(uuid4()), UserRole.MANAGER, "other")
            async with runtime.tenant_connection(other) as conn:
                assert not await conn.fetchval(
                    "SELECT 1 FROM notification_delivery WHERE alert_key=$1", record["alert_key"]
                )

    asyncio.run(scenario())
