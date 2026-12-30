"""Notification boundary regressions: identity, retry, receipts and readiness."""

from __future__ import annotations

import importlib.util
import json
import time
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
TENANT = "11111111-1111-1111-1111-111111111111"


@pytest.fixture
def agent():
    spec = importlib.util.spec_from_file_location(
        "notification_under_test", ROOT / "agents/notification/agent.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def keys(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    monkeypatch.setenv("JWT_PUBLIC_KEY", public)
    monkeypatch.setenv("SAHOOL_ENV", "production")
    monkeypatch.delenv("SAHOOL_ALLOW_HS256_IN_PROD", raising=False)
    return private


def claims(**overrides):
    return {
        "sub": "7",
        "tenant_id": TENANT,
        "iss": "sahool-auth",
        "aud": "sahool",
        "exp": int(time.time()) + 60,
        **overrides,
    }


def test_rs256_auth_token_accepted_in_production(agent, keys):
    assert agent._validate_ws_token(jwt.encode(claims(), keys, algorithm="RS256"))["sub"] == "7"


@pytest.mark.parametrize(
    "override", [{"iss": "other"}, {"aud": "other"}, {"exp": 1}, {"tenant_id": ""}]
)
def test_wrong_token_identity_rejected(agent, keys, override):
    with pytest.raises(ValueError):
        agent._validate_ws_token(jwt.encode(claims(**override), keys, algorithm="RS256"))


def test_hs256_never_falls_back_when_rsa_configured(agent, keys, monkeypatch):
    secret = "a-synthetic-development-secret-32-characters"
    monkeypatch.setenv("JWT_SECRET", secret)
    with pytest.raises(ValueError):
        agent._validate_ws_token(jwt.encode(claims(), secret, algorithm="HS256"))


def test_hs256_requires_explicit_production_migration(agent, monkeypatch):
    secret = "a-synthetic-development-secret-32-characters"
    monkeypatch.setenv("JWT_SECRET", secret)
    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("SAHOOL_ALLOW_HS256_IN_PROD", raising=False)
    monkeypatch.setenv("SAHOOL_ENV", "production")
    token = jwt.encode(claims(), secret, algorithm="HS256")
    with pytest.raises(ValueError, match="RS256"):
        agent._validate_ws_token(token)
    monkeypatch.setenv("SAHOOL_ALLOW_HS256_IN_PROD", "1")
    assert agent._validate_ws_token(token)["tenant_id"] == TENANT


@pytest.mark.asyncio
async def test_tenantless_and_wrong_tenant_user_events_do_not_escape(agent):
    ws = SimpleNamespace(send_json=AsyncMock())

    # A hashable websocket adapter, as real WebSocket objects are.
    class Socket:
        send_json = ws.send_json

    socket = Socket()
    await agent.manager.connect("7", socket, TENANT)
    with pytest.raises(agent.InvalidNotification):
        await agent.dispatch({"event_type": "field.created"})
    await agent.manager.send_to_user("7", {"tenant_id": "other"})
    assert not await agent.manager.connect("7", Socket(), "other")
    ws.send_json.assert_not_awaited()
    await agent.manager.send_to_user("7", {"tenant_id": TENANT})
    ws.send_json.assert_awaited_once()


def message(payload, attempts=1):
    return SimpleNamespace(
        data=json.dumps(payload).encode(),
        subject="sahool.task.assigned",
        metadata=SimpleNamespace(
            stream="sahool", sequence=SimpleNamespace(stream=123), num_delivered=attempts
        ),
        ack=AsyncMock(),
        nak=AsyncMock(),
        term=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_exception_naks_and_success_acks(agent, monkeypatch):
    msg = message({"tenant_id": TENANT})
    dispatch = AsyncMock(side_effect=RuntimeError("outage"))
    monkeypatch.setattr(agent, "dispatch", dispatch)
    await agent.handle_msg(msg)
    msg.ack.assert_not_awaited()
    msg.nak.assert_awaited_once()
    dispatch.side_effect = None
    await agent.handle_msg(msg)
    msg.ack.assert_awaited_once()


@pytest.mark.asyncio
async def test_poison_message_retained_before_termination(agent, monkeypatch):
    msg = message({"event_type": "field.created"})
    js = SimpleNamespace(publish=AsyncMock())
    monkeypatch.setattr(agent, "_js", js)
    await agent.handle_msg(msg)
    assert js.publish.call_args.args[0] == "sahool.notification.dead_letter"
    msg.term.assert_awaited_once()
    msg.ack.assert_not_awaited()
    js.publish.side_effect = RuntimeError("broker unavailable")
    msg.term.reset_mock()
    await agent.handle_msg(msg)
    msg.term.assert_not_awaited()
    msg.nak.assert_awaited_once()


class Connection:
    """A read-only connection for the preferences query; the agent writes no receipts."""

    def __init__(self):
        self.contexts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def transaction(self):
        return self

    async def execute(self, sql, *args):
        assert sql.startswith("SELECT set_config"), "the agent must not write through its pool"
        self.contexts.append(args)


class Platform:
    """Stand-in for the platform's delivery-attempt route (DW-01: the platform alone writes
    ``notification_delivery``). Report is answered with the shared rule (``is_written``); the
    live module ``test_notification_delivery_transitions_live_pg.py`` runs the route's SQL on
    PostgreSQL."""

    def __init__(self):
        self.statuses = {}
        self.errors = {}
        self.claims = {}
        self.tenants = []
        self.calls = []

    async def call(self, tenant, action, body):
        from shared.notification_delivery_state import is_written

        self.tenants.append(tenant)
        self.calls.append(action)
        key = (body["tenant_id"], body["alert_key"], body["channel"])
        assert body["tenant_id"] == tenant
        if action == "claim":
            if key not in self.statuses:
                self.statuses[key], self.errors[key] = "queued", body.get("reason")
            status = self.statuses[key]
            if body["record_only"] or status in {"sent", "delivered"} or key in self.claims:
                return {"claimed": False, "status": status, "held": key in self.claims}
            self.claims[key] = f"claim-{len(self.calls)}"
            return {"claimed": True, "status": status, "claim_token": self.claims[key]}
        assert action == "report" and self.claims.pop(key) == body["claim_token"]
        if is_written(self.statuses[key], body["status"], self.errors[key], body["error"]):
            self.statuses[key], self.errors[key] = body["status"], body["error"]
        return {"written": True, "status": self.statuses[key]}


def _install(agent, monkeypatch):
    platform = Platform()
    monkeypatch.setattr(agent, "_platform_delivery_call", platform.call)
    return platform


@pytest.mark.asyncio
async def test_partial_channel_failure_retries_only_failed_receipt(agent, monkeypatch):
    conn = _install(agent, monkeypatch)
    data = {"tenant_id": TENANT, "user_id": 7, "event_id": "event-1"}
    email, push = AsyncMock(return_value=True), AsyncMock(return_value=False)
    await agent._deliver_channel(data, "email", email)
    with pytest.raises(agent.DeliveryUnavailable):
        await agent._deliver_channel(data, "push", push)
    push.return_value = True
    await agent._deliver_channel(data, "email", email)
    await agent._deliver_channel(data, "push", push)
    email.assert_awaited_once()
    assert push.await_count == 2
    assert set(conn.statuses.values()) == {"sent"}
    assert set(conn.tenants) == {TENANT}
    assert not conn.claims, "every claim was reported"


@pytest.mark.asyncio
async def test_no_platform_credentials_cannot_claim_record_or_provider_success(agent, monkeypatch):
    monkeypatch.delenv("PLATFORM_TENANT_ASSERTION_KEY", raising=False)
    sender = AsyncMock(return_value=True)
    with pytest.raises(agent.DeliveryUnavailable):
        await agent._deliver_channel({"tenant_id": TENANT}, "push", sender)
    sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_subscriptions_not_ready_and_can_recover(agent, monkeypatch):
    js = SimpleNamespace(
        stream_info=AsyncMock(),
        subscribe=AsyncMock(side_effect=RuntimeError("unavailable")),
        consumer_info=AsyncMock(),
    )
    monkeypatch.setattr(agent, "_js", js)
    monkeypatch.setattr(agent, "_nc", SimpleNamespace(is_connected=True))
    await agent._ensure_subscriptions()
    with pytest.raises(agent.HTTPException) as exc:
        await agent.readyz()
    assert exc.value.status_code == 503
    assert len(exc.value.detail["missing"]) == len(agent.SUBSCRIPTIONS)
    js.subscribe.side_effect = None
    await agent._ensure_subscriptions()
    assert len(agent._subscriptions) == len(agent.SUBSCRIPTIONS)
    assert all(call.kwargs["manual_ack"] is True for call in js.subscribe.call_args_list)


def _rejecting_js(exc):
    return SimpleNamespace(
        stream_info=AsyncMock(), subscribe=AsyncMock(side_effect=exc), consumer_info=AsyncMock()
    )


@pytest.mark.asyncio
async def test_subscription_failure_logs_nats_rejection_reason(agent, monkeypatch, caplog):
    # nats-py يرفع nats.js.errors.Error واسمُ نوعه «Error» وحده؛ السببُ في description.
    # طباعةُ الاسم وحده أخفت «consumer is already bound» خلف النشر المتداوِل.
    from nats.js.errors import Error as JetStreamError

    rejection = JetStreamError("consumer is already bound to a subscription")
    monkeypatch.setattr(agent, "_js", _rejecting_js(rejection))
    with caplog.at_level("WARNING", logger="notification-agent"):
        await agent._ensure_subscriptions()
    records = [
        r.getMessage() for r in caplog.records if "Subscription unavailable" in r.getMessage()
    ]
    assert len(records) == len(agent.SUBSCRIPTIONS)
    assert all("consumer is already bound" in record for record in records)


@pytest.mark.asyncio
async def test_subscription_failure_logs_api_error_codes(agent, monkeypatch, caplog):
    from nats.js.errors import BadRequestError

    rejection = BadRequestError(code=400, err_code=10148, description="multi\nline " + "x" * 500)
    monkeypatch.setattr(agent, "_js", _rejecting_js(rejection))
    with caplog.at_level("WARNING", logger="notification-agent"):
        await agent._ensure_subscriptions()
    record = next(
        r.getMessage() for r in caplog.records if "Subscription unavailable" in r.getMessage()
    )
    assert "BadRequestError" in record and "code=400" in record and "err_code=10148" in record
    assert "\n" not in record and "x" * 201 not in record


@pytest.mark.asyncio
async def test_subscription_failure_keeps_non_nats_messages_redacted(agent, monkeypatch, caplog):
    monkeypatch.setattr(agent, "_js", _rejecting_js(RuntimeError("secret-ish")))
    with caplog.at_level("WARNING", logger="notification-agent"):
        await agent._ensure_subscriptions()
    records = [
        r.getMessage() for r in caplog.records if "Subscription unavailable" in r.getMessage()
    ]
    assert records and all("RuntimeError" in record for record in records)
    assert not any("secret-ish" in record for record in records)


@pytest.mark.asyncio
async def test_preferences_query_binds_tenant_and_user(agent, monkeypatch):
    conn = Connection()
    conn.fetchrow = AsyncMock(return_value=None)
    monkeypatch.setattr(
        agent, "get_pool", AsyncMock(return_value=SimpleNamespace(acquire=lambda: conn))
    )
    # الموضوع نصّيّ (UUID في المنصّة) ويُقرأ بـuser_ref كما تكتبه واجهة التفضيلات — لا
    # تحويل إلى int ولا عمود user_id القديم (Copilot على #997).
    subject = "8d3f2c1a-5b4e-4f6a-9c7d-2e1f0a9b8c7d"
    assert await agent.get_prefs(subject, TENANT) is None
    sql = conn.fetchrow.call_args.args[0]
    assert "user_ref=$2" in sql and "user_id=" not in sql
    assert conn.fetchrow.call_args.args[1:] == (TENANT, subject)
    assert conn.contexts == [(TENANT, subject)]


@pytest.mark.asyncio
async def test_one_failing_channel_does_not_block_the_healthy_ones(agent, monkeypatch):
    """C01 (unified forensic report v2): email failing must not prevent Telegram/Push.

    Before: the first failed channel raised out of ``dispatch`` and the healthy channels
    were never attempted; the whole event was redelivered until dead-lettered. Now every
    planned channel is attempted, the failures are raised together afterwards (so
    JetStream redelivers), and the receipts already ``sent`` are skipped on retry.
    """
    conn = _install(agent, monkeypatch)
    monkeypatch.setattr(agent.manager, "send_to_user", AsyncMock())
    monkeypatch.setattr(
        agent,
        "get_prefs",
        AsyncMock(
            return_value={
                "event_types": ["task.assigned"],
                "email_enabled": True,
                "email_address": "farmer@example.test",
                "telegram_enabled": True,
                "telegram_chat_id": "42",
                "push_enabled": False,
            }
        ),
    )
    email = AsyncMock(return_value=False)
    telegram = AsyncMock(return_value=True)
    monkeypatch.setattr(agent, "send_email_async", email)
    monkeypatch.setattr(agent, "send_telegram", telegram)
    data = {"tenant_id": TENANT, "user_id": "7", "event_type": "task.assigned", "event_id": "e-1"}

    # Attempt 1: email fails, Telegram still delivered; the failure is reported afterwards.
    with pytest.raises(agent.DeliveryUnavailable, match="channels_failed:email"):
        await agent.dispatch(dict(data))
    telegram.assert_awaited_once()
    assert conn.statuses[(TENANT, agent._delivery_key(data), "email")] == "failed"
    assert conn.statuses[(TENANT, agent._delivery_key(data), "telegram")] == "sent"

    # Attempt 2 (redelivery, email still down): Telegram is NOT resent.
    with pytest.raises(agent.DeliveryUnavailable, match="channels_failed:email"):
        await agent.dispatch(dict(data))
    telegram.assert_awaited_once()
    assert email.await_count == 2

    # Attempt 3 (provider recovered): the event settles with every receipt sent.
    email.return_value = True
    await agent.dispatch(dict(data))
    telegram.assert_awaited_once()
    assert email.await_count == 3
    assert set(conn.statuses.values()) == {"sent"}


@pytest.mark.asyncio
async def test_logical_event_republication_sends_once_across_stream_sequences(agent, monkeypatch):
    """C03: distinct broker messages for one logical event share the durable receipt."""
    conn = _install(agent, monkeypatch)
    sender = AsyncMock(return_value=True)
    event = {"tenant_id": TENANT, "user_id": "7", "event_id": "logical-1"}
    await agent._deliver_channel({**event, "_delivery_id": "sahool:12"}, "email", sender)
    await agent._deliver_channel({**event, "_delivery_id": "sahool:99"}, "email", sender)
    sender.assert_awaited_once()
    assert len(conn.statuses) == 1


@pytest.mark.asyncio
async def test_broker_redelivery_without_event_identity_sends_once(agent, monkeypatch):
    """Legacy messages still deduplicate by their stable stream identity."""
    _install(agent, monkeypatch)
    sender = AsyncMock(return_value=True)
    event = {"tenant_id": TENANT, "user_id": "7", "_delivery_id": "sahool:12"}
    await agent._deliver_channel(event, "email", sender)
    await agent._deliver_channel(dict(event), "email", sender)
    sender.assert_awaited_once()
    await agent._deliver_channel({**event, "_delivery_id": "sahool:99"}, "email", sender)
    assert sender.await_count == 2


@pytest.mark.asyncio
async def test_logical_event_receipts_isolate_tenant_user_and_channel(agent, monkeypatch):
    """A sent receipt never suppresses a different tenant, recipient, or channel."""
    conn = _install(agent, monkeypatch)
    sender = AsyncMock(return_value=True)
    event = {"tenant_id": TENANT, "user_id": "7", "event_id": "logical-1", "_delivery_id": "s:1"}
    await agent._deliver_channel(event, "email", sender)
    await agent._deliver_channel(
        {**event, "tenant_id": "22222222-2222-2222-2222-222222222222"}, "email", sender
    )
    await agent._deliver_channel({**event, "user_id": "8"}, "email", sender)
    await agent._deliver_channel(event, "push", sender)
    await agent._deliver_channel({**event, "event_id": "logical-2"}, "email", sender)
    assert sender.await_count == 5
    assert len(conn.statuses) == 5


@pytest.mark.asyncio
async def test_nats_client_reconnects_forever_and_healthz_reports_closed_client(
    agent, keys, monkeypatch
):
    """nats-py defaults to 60 reconnects then closes for good; /healthz must not hide that."""
    connects = []

    class FakeNATS:
        is_closed = False
        is_connected = True

        async def connect(self, *args, **kwargs):
            connects.append((args, kwargs))

        def jetstream(self):
            return _rejecting_js(RuntimeError("offline"))

        async def close(self):
            self.is_closed = True

    monkeypatch.setattr(agent, "NATS", FakeNATS)
    async with agent.lifespan(agent.app):
        assert connects and connects[0][1].get("max_reconnect_attempts") == -1
        assert (await agent.health())["status"] == "ok"
        agent._nc.is_closed = True
        with pytest.raises(agent.HTTPException) as exc:
            await agent.health()
        assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_concurrent_get_pool_creates_a_single_pool(agent, monkeypatch):
    import asyncio

    created = []

    async def create_pool(*args, **kwargs):
        await asyncio.sleep(0.01)
        pool = object()
        created.append(pool)
        return pool

    monkeypatch.setattr(agent, "DB_URL", "postgresql://db.invalid/sahool")
    monkeypatch.setattr(agent, "_pool", None)
    monkeypatch.setattr(agent.asyncpg, "create_pool", create_pool)
    pools = await asyncio.gather(*(agent.get_pool() for _ in range(9)))
    assert len(created) == 1
    assert all(pool is created[0] for pool in pools)


def test_email_html_escapes_event_supplied_text(agent):
    page = agent.make_html("<script>t()</script>", "a<b>&", {"<k>": "<img src=x>"})
    assert "<script>" not in page and "<img" not in page and "<k>" not in page
    assert "&lt;script&gt;t()&lt;/script&gt;" in page
    assert "a&lt;b&gt;&amp;" in page


@pytest.mark.asyncio
async def test_telegram_html_escapes_event_supplied_text(agent, monkeypatch):
    _install(agent, monkeypatch)
    monkeypatch.setattr(agent.manager, "send_to_user", AsyncMock())
    monkeypatch.setattr(
        agent,
        "get_prefs",
        AsyncMock(
            return_value={
                "event_types": ["task.assigned"],
                "telegram_enabled": True,
                "telegram_chat_id": "42",
            }
        ),
    )
    telegram = AsyncMock(return_value=True)
    monkeypatch.setattr(agent, "send_telegram", telegram)
    await agent.dispatch(
        {
            "tenant_id": TENANT,
            "user_id": "7",
            "event_type": "task.assigned",
            "event_id": "e-html",
            "title": "<a href='x'>t</a>",
            "message": "1 < 2 & 3 > 2",
            "data": {"<i>k</i>": "<b>v</b>"},
        }
    )
    text = telegram.call_args.args[1]
    assert text.startswith("<b>&lt;a href='x'&gt;t&lt;/a&gt;</b>\n")
    assert "1 &lt; 2 &amp; 3 &gt; 2" in text
    assert "• &lt;i&gt;k&lt;/i&gt;: &lt;b&gt;v&lt;/b&gt;" in text


# ── DW-01: the platform's attempt route (claim/report), without a database ───────────────────
PLATFORM = ROOT / "services" / "sahool-platform"


@pytest.fixture
def notifications_router():
    import sys

    # The notification rollout job runs this file with the agent's dependencies alone; the
    # platform's route is tested where the platform is installed (the unit suite).
    pytest.importorskip("numpy", reason="needs the platform's dependencies")
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main  # noqa: F401 - the router's models are rebuilt by the app import
    from api.routers import notifications

    return notifications


@pytest.mark.parametrize(
    ("action", "payload"),
    [
        ("claim", {"tenant_id": TENANT, "channel": "push"}),  # no alert_key
        ("report", {}),
        # The claim duration cap: an attempt may hold a row for at most ten minutes.
        ("claim", {"tenant_id": TENANT, "alert_key": "k", "channel": "push", "claim_seconds": 601}),
        ("claim", {"tenant_id": TENANT, "alert_key": "k", "channel": "push", "claim_seconds": 4}),
    ],
)
async def test_a_malformed_attempt_payload_is_422_not_500(notifications_router, action, payload):
    """The payload is validated inside the handler; a pydantic error escaping it was a 500."""
    from fastapi import HTTPException

    req = notifications_router.DeliveryAttemptRequest(action=action, payload=payload)
    with pytest.raises(HTTPException) as exc:
        await notifications_router.notification_delivery_attempt(req, request=None)
    assert exc.value.status_code == 422, exc.value.detail
    assert all(e["loc"][:2] == ["body", "payload"] for e in exc.value.detail), exc.value.detail


async def test_the_python_claim_check_refuses_a_wrong_token_on_its_own(
    notifications_router, monkeypatch
):
    """Each claim layer alone: here the SQL layer is stubbed to accept any token, so only the
    handler's own comparison stands between a stale/forged token and a write. Its live twin,
    with the SQL layer alone, is in test_notification_delivery_transitions_live_pg.py."""
    from contextlib import asynccontextmanager
    from datetime import datetime

    from fastapi import HTTPException

    N = notifications_router
    held = "00000000-0000-0000-0000-0000000000aa"
    sent: list[str] = []

    class Conn:
        async def fetchrow(self, sql, *args):
            sent.append(sql)
            if "FOR UPDATE" in sql:
                return {"status": "queued", "error": None, "claim_token": held}
            # A report statement that does not check the token: it writes for anyone.
            return {"delivery_id": 1, "status": "sent", "updated_at": datetime.now(UTC)}

        async def execute(self, sql, *args):
            sent.append(sql)

    @asynccontextmanager
    async def connection(_actor):
        yield Conn()

    events = AsyncMock()
    monkeypatch.setattr(N, "tenant_connection", connection)
    monkeypatch.setattr(N, "verify_platform_internal_tenant", lambda _r, t: t)
    monkeypatch.setattr(N, "_emit_domain_event", events)
    req = N.DeliveryReportRequest(
        tenant_id=TENANT,
        alert_key="k",
        channel="push",
        claim_token="00000000-0000-0000-0000-0000000000bb",
        status="sent",
    )
    with pytest.raises(HTTPException) as exc:
        await N.report_notification_delivery(req, None)
    assert (exc.value.status_code, exc.value.detail) == (409, "notification_delivery_claim_lost")
    assert N._REPORT_SQL not in sent, "the report statement ran for a token that holds no claim"
    assert not any(s.lstrip().upper().startswith("UPDATE") for s in sent), sent
    events.assert_not_awaited()

    # The holder's own token goes through the same stub: the refusal above is the check, not
    # the stub.
    sent.clear()
    out = await N.report_notification_delivery(req.model_copy(update={"claim_token": held}), None)
    assert out == {"written": True, "status": "sent"}, out


async def test_the_agent_cannot_report_delivered(notifications_router, monkeypatch):
    """`delivered` is the user's receipt (the public route), never the agent's report: refused
    with 422 before any statement, even when the claim token is the holder's."""
    from contextlib import asynccontextmanager
    from datetime import datetime

    from fastapi import HTTPException

    N = notifications_router
    held = "00000000-0000-0000-0000-0000000000aa"
    sent: list[str] = []

    class Conn:
        async def fetchrow(self, sql, *args):
            sent.append(sql)
            if "FOR UPDATE" in sql:
                return {"status": "queued", "error": None, "claim_token": held}
            return {"delivery_id": 1, "status": args[4], "updated_at": datetime.now(UTC)}

        async def execute(self, sql, *args):
            sent.append(sql)

    @asynccontextmanager
    async def connection(_actor):
        yield Conn()

    monkeypatch.setattr(N, "tenant_connection", connection)
    monkeypatch.setattr(N, "verify_platform_internal_tenant", lambda _r, t: t)
    monkeypatch.setattr(N, "_emit_domain_event", AsyncMock())
    req = N.DeliveryReportRequest(
        tenant_id=TENANT, alert_key="k", channel="push", claim_token=held, status="delivered"
    )
    with pytest.raises(HTTPException) as exc:
        await N.report_notification_delivery(req, None)
    assert (exc.value.status_code, exc.value.detail) == (422, "agent_reports_sent_or_failed_only")
    assert sent == [], sent


@pytest.fixture
def push_wanted(agent, monkeypatch):
    """A user who wants push and whose Firebase is not usable at this moment."""
    platform = _install(agent, monkeypatch)
    prefs = {"event_types": ["task.assigned"], "push_enabled": True, "push_token": "device-1"}
    monkeypatch.setattr(agent, "get_prefs", AsyncMock(return_value=prefs))
    monkeypatch.setattr(agent.manager, "send_to_user", AsyncMock())
    monkeypatch.setattr(agent, "fcm_push_active", lambda: False)
    return platform


PUSH_EVENT = {
    "tenant_id": TENANT,
    "user_id": "7",
    "event_type": "task.assigned",
    "event_id": "push-1",
}


@pytest.mark.asyncio
async def test_push_stays_owed_while_firebase_is_unavailable(agent, monkeypatch, push_wanted):
    """The operator switched push on: the message is retried, not acknowledged and lost."""
    monkeypatch.setenv("FEATURE_MOBILE_PUSH", "1")
    msg = message(PUSH_EVENT)
    await agent.handle_msg(msg)
    msg.ack.assert_not_awaited()
    msg.nak.assert_awaited_once()
    # Firebase is back: the same event is delivered once and settles.
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(agent, "send_push", send)
    monkeypatch.setattr(agent, "fcm_push_active", lambda: True)
    again = message(PUSH_EVENT, attempts=2)
    await agent.handle_msg(again)
    send.assert_awaited_once()
    again.ack.assert_awaited_once()
    assert set(push_wanted.statuses.values()) == {"sent"}


@pytest.mark.asyncio
async def test_push_the_operator_switched_off_is_recorded_and_settles(
    agent, monkeypatch, push_wanted
):
    """Switched off is a decision, not an outage: recorded with its reason, never retried."""
    monkeypatch.delenv("FEATURE_MOBILE_PUSH", raising=False)
    monkeypatch.setattr(agent, "fcm_push_active", lambda: True)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(agent, "send_push", send)
    msg = message(PUSH_EVENT)
    await agent.handle_msg(msg)
    send.assert_not_awaited()
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    assert set(push_wanted.errors.values()) == {"mobile_push_disabled"}


@pytest.mark.asyncio
async def test_redelivery_does_not_repeat_the_live_screen_message(agent, monkeypatch):
    """The live channel has no receipt, so a redelivered event must not reach it again."""
    _install(agent, monkeypatch)
    monkeypatch.setattr(agent, "get_prefs", AsyncMock(return_value=None))
    monkeypatch.setattr(agent, "get_tenant_subscribers", AsyncMock(return_value=[]))
    one, everyone = AsyncMock(), AsyncMock()
    monkeypatch.setattr(agent.manager, "send_to_user", one)
    monkeypatch.setattr(agent.manager, "broadcast_tenant", everyone)
    shared = {k: v for k, v in PUSH_EVENT.items() if k != "user_id"}
    for attempts in (1, 2, 3):
        await agent.handle_msg(message(PUSH_EVENT, attempts))
        await agent.handle_msg(message(shared, attempts))
    one.assert_awaited_once()
    everyone.assert_awaited_once()
    assert "_stream_redelivery" not in one.await_args.args[1]
