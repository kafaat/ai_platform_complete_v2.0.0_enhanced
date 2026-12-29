"""اختبار إغلاق C4/M1: علم push الموبايل (default off) + سجلّ احتياطيّ دائم.

يقفل: `push_decision` (نقيّة) تختار send/record_only/skip بصدق؛ `mobile_push_enabled`
معطَّل افتراضيّاً؛ `_record_push_fallback` يُدِيم إيصالاً عند توفّر tenant_id ويرفض
الحدث عند غيابه؛ لا إقرار قبل دوام السجلّ. لا NATS/شبكة — وكيل مستورَد + pool وهميّ.
"""

from __future__ import annotations

import os
import sys

import pytest

pytestmark = pytest.mark.unit

ROOT = os.path.join(os.path.dirname(__file__), "..")
AGENT_DIR = os.path.join(ROOT, "agents", "notification")


@pytest.fixture(scope="module")
def agent_mod():
    for dep in ("fastapi", "nats", "asyncpg", "httpx", "prometheus_client"):
        pytest.importorskip(dep)
    if AGENT_DIR not in sys.path:
        sys.path.insert(0, AGENT_DIR)
    import agent as a

    return a


# ── push_decision (دالّة نقيّة) ──────────────────────────────────
def test_decision_skip_when_no_pref_or_token(agent_mod):
    d = agent_mod.push_decision
    assert d(flag_on=True, push_enabled=False, has_token=True, fcm_active=True) == "skip"
    assert d(flag_on=True, push_enabled=True, has_token=False, fcm_active=True) == "skip"


def test_decision_send_when_flag_and_fcm(agent_mod):
    d = agent_mod.push_decision
    assert d(flag_on=True, push_enabled=True, has_token=True, fcm_active=True) == "send"


def test_decision_record_only_when_flag_off_or_fcm_dormant(agent_mod):
    d = agent_mod.push_decision
    # رغبة المستخدم قائمة لكن العلم off ⇒ سجلّ احتياطيّ (لا إسقاط صامت)
    assert d(flag_on=False, push_enabled=True, has_token=True, fcm_active=True) == "record_only"
    # العلم on لكن FCM خامل ⇒ سجلّ احتياطيّ
    assert d(flag_on=True, push_enabled=True, has_token=True, fcm_active=False) == "record_only"
    assert d(flag_on=False, push_enabled=True, has_token=True, fcm_active=False) == "record_only"


# ── mobile_push_enabled (default off) ───────────────────────────
def test_mobile_push_disabled_by_default(agent_mod, monkeypatch):
    monkeypatch.delenv("FEATURE_MOBILE_PUSH", raising=False)
    assert agent_mod.mobile_push_enabled() is False


def test_mobile_push_enabled_on_truthy(agent_mod, monkeypatch):
    for val in ("1", "true", "on", "yes"):
        monkeypatch.setenv("FEATURE_MOBILE_PUSH", val)
        assert agent_mod.mobile_push_enabled() is True
    for val in ("", "0", "false", "off"):
        monkeypatch.setenv("FEATURE_MOBILE_PUSH", val)
        assert agent_mod.mobile_push_enabled() is False


# ── _record_push_fallback (سجلّ احتياطيّ دائم) ─────────────
class _FakeConn:
    def __init__(self, sink):
        self._sink = sink

    async def execute(self, sql, *args):
        self._sink.append((sql, args))

    def transaction(self):
        return self

    async def fetchval(self, sql, *args):
        return "queued"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _FakePool:
    def __init__(self, sink):
        self._sink = sink

    def acquire(self):
        return _FakeConn(self._sink)


@pytest.mark.asyncio
async def test_fallback_records_when_tenant_present(agent_mod, monkeypatch):
    """tenant_id موجود ⇒ صفّ push 'queued' يسجّله مالك الجدول (المنصّة، DW-01) بلا إرسال."""
    calls: list = []

    async def _platform(tenant, action, body):
        calls.append((tenant, action, body))
        return {"claimed": False, "status": "queued", "held": False}

    monkeypatch.setattr(agent_mod, "_platform_delivery_call", _platform)
    data = {
        "tenant_id": "11111111-1111-1111-1111-111111111111",
        "event_type": "irrigation_rec",
        "user_id": 7,
    }
    await agent_mod._record_push_fallback(data, reason="mobile_push_disabled_or_fcm_dormant")
    assert calls == [
        (
            data["tenant_id"],
            "claim",
            {
                "tenant_id": data["tenant_id"],
                "alert_key": agent_mod._delivery_key(data),
                "channel": "push",
                "reason": "mobile_push_disabled_or_fcm_dormant",
                "record_only": True,
            },
        )
    ]


@pytest.mark.asyncio
async def test_fallback_rejects_when_no_tenant(agent_mod, monkeypatch):
    """غياب tenant_id ⇒ رفض صريح قبل دوام السجلّ وإقرار الرسالة."""
    sink: list = []

    async def _fake_pool():
        return _FakePool(sink)

    monkeypatch.setattr(agent_mod, "get_pool", _fake_pool)
    with pytest.raises(agent_mod.InvalidNotification):
        await agent_mod._record_push_fallback({"event_type": "x"}, reason="r")
    assert sink == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "status", "pending"),
    [(True, "queued", ["push"]), (True, "sent", []), (False, "queued", [])],
)
async def test_dormant_provider_retains_only_enabled_unfinished_push(
    agent_mod, monkeypatch, enabled, status, pending
):
    async def claim(tenant, action, body):
        assert action == "claim" and body["record_only"] is True
        assert body["reason"] == (
            "fcm_temporarily_unavailable" if enabled else "mobile_push_disabled"
        )
        return {"claimed": False, "status": status}

    monkeypatch.setattr(agent_mod, "_platform_delivery_call", claim)
    monkeypatch.setattr(agent_mod, "mobile_push_enabled", lambda: enabled)
    monkeypatch.setattr(agent_mod, "fcm_push_active", lambda: False)
    data = {"tenant_id": "11111111-1111-1111-1111-111111111111", "user_id": 7}
    prefs = {"event_types": ["weather_alert"], "push_enabled": True, "push_token": "test"}
    result = await agent_mod._deliver_to_recipient(data, prefs, "weather_alert", "test", "", {})
    assert result == pending


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [None, "u42"])
async def test_channel_retry_does_not_repeat_the_in_app_notification(
    agent_mod, monkeypatch, target
):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    manager = SimpleNamespace(send_to_user=AsyncMock(), broadcast_tenant=AsyncMock())
    monkeypatch.setattr(agent_mod, "manager", manager)
    monkeypatch.setattr(agent_mod, "get_prefs", AsyncMock(return_value={"enabled": True}))
    monkeypatch.setattr(
        agent_mod, "get_tenant_subscribers", AsyncMock(return_value=[("u42", {"enabled": True})])
    )
    failed = AsyncMock(return_value=["push"])
    monkeypatch.setattr(agent_mod, "_deliver_to_recipient", failed)
    dead = AsyncMock()
    monkeypatch.setattr(agent_mod, "_dead_letter", dead)
    msg = SimpleNamespace(
        data=json.dumps(dict(tenant_id="tenant-A", user_id=target, event_type="alert")).encode(),
        metadata=SimpleNamespace(stream="N", sequence=SimpleNamespace(stream=17)),
        nak=AsyncMock(),
        ack=AsyncMock(),
    )
    for attempt in range(1, 11):
        msg.metadata.num_delivered = attempt
        await agent_mod.handle_msg(msg)
    assert manager.send_to_user.await_count == int(target is not None)
    assert manager.broadcast_tenant.await_count == int(target is None)
    assert failed.await_count == 10
    assert msg.nak.await_count == 9
    dead.assert_awaited_once_with(msg, "delivery_attempts_exhausted")
    msg.ack.assert_not_awaited()


@pytest.mark.asyncio
async def test_fcm_recovery_reports_sent_before_ack_without_repeating_websocket(
    agent_mod, monkeypatch
):
    """Retry the same JetStream message after FCM recovers and the device token changes."""
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock, call

    tenant = "11111111-1111-1111-1111-111111111111"
    event = {
        "tenant_id": tenant,
        "user_id": "u42",
        "event_type": "weather_alert",
        "title": "Weather",
        "message": "Rain",
    }
    prefs = {"event_types": ["weather_alert"], "push_enabled": True}
    lookup = AsyncMock(side_effect=[prefs | {"push_token": key} for key in ("old", "new")])
    manager = SimpleNamespace(send_to_user=AsyncMock(), broadcast_tenant=AsyncMock())
    dead = AsyncMock()
    monkeypatch.setenv("FEATURE_MOBILE_PUSH", "1")
    monkeypatch.setattr(agent_mod, "manager", manager)
    monkeypatch.setattr(agent_mod, "get_prefs", lookup)
    monkeypatch.setattr(agent_mod, "fcm_push_active", Mock(side_effect=[False, True]))
    monkeypatch.setattr(agent_mod, "_dead_letter", dead)

    platform = AsyncMock(
        side_effect=[
            {"claimed": False, "status": "queued"},
            {"claimed": True, "status": "queued", "claim_token": "attempt-2"},
            {"status": "sent"},
        ]
    )
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(agent_mod, "_platform_delivery_call", platform)
    monkeypatch.setattr(agent_mod, "send_push", send)
    msg = SimpleNamespace(
        data=json.dumps(event).encode(),
        metadata=SimpleNamespace(stream="N", sequence=SimpleNamespace(stream=17), num_delivered=1),
        nak=AsyncMock(),
        ack=AsyncMock(),
    )
    trace = Mock()
    trace.attach_mock(platform, "platform")
    trace.attach_mock(send, "push")
    trace.attach_mock(msg.nak, "nak")
    trace.attach_mock(msg.ack, "ack")
    scope = {"tenant_id": tenant, "alert_key": "notification:N:17:user:u42", "channel": "push"}
    queued = scope | {"record_only": True, "reason": "fcm_temporarily_unavailable"}

    await agent_mod.handle_msg(msg)
    assert trace.mock_calls == [call.platform(tenant, "claim", queued), call.nak(delay=30)]
    msg.nak.assert_awaited_once_with(delay=30)
    msg.ack.assert_not_awaited()
    manager.send_to_user.assert_awaited_once_with("u42", event | {"_delivery_id": "N:17"})

    msg.metadata.num_delivered = 2
    await agent_mod.handle_msg(msg)
    claimed = scope | {"record_only": False, "reason": None}
    reported = scope | {"claim_token": "attempt-2", "status": "sent", "error": None}
    assert trace.mock_calls[2:] == [
        call.platform(tenant, "claim", claimed),
        call.push("new", "Weather", "Rain"),
        call.platform(tenant, "report", reported),
        call.ack(),
    ]
    assert lookup.await_args_list == [call("u42", tenant), call("u42", tenant)]
    assert platform.await_count == 3
    send.assert_awaited_once_with("new", "Weather", "Rain")
    msg.ack.assert_awaited_once_with()
    manager.send_to_user.assert_awaited_once()
    manager.broadcast_tenant.assert_not_awaited()
    dead.assert_not_awaited()
