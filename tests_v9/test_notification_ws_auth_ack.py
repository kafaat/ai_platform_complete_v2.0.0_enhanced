"""The notification agent acknowledges a verified WebSocket auth frame.

The web client (frontend/src/services/websocket.ts, AUTH_ACK_TYPES) marks the channel
authenticated and flushes its outbox only after an explicit `auth_ok`/`authenticated`
frame. /ws/notifications is routed to agents/notification/agent.py, which verified the
JWT and registered the connection but never sent that frame, so the default web client
stayed unauthenticated. Owner review of 9 Dec 2026 (integration gap a).
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import time
import types

import jwt
import pytest

pytest.importorskip("fastapi")

pytestmark = [pytest.mark.unit, pytest.mark.security]

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JWT_SECRET = "test_secret_min_32_chars_for_sahool_v9"


def _load_agent(monkeypatch):
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    for name in ("asyncpg", "nats", "nats.aio", "nats.aio.client", "nats.js"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setattr(sys.modules["nats.aio.client"], "Client", object, raising=False)
    monkeypatch.setattr(sys.modules["nats.js"], "JetStreamContext", object, raising=False)
    # Queue provisioning is outside this handshake test (same isolation as
    # test_tts_notification_service_auth.test_ws_rejects_missing_and_invalid_auth_frame).
    consumers = types.ModuleType("shared.notification_consumers")
    consumers.SUBSCRIPTIONS = ()
    consumers.queue_name = lambda name: name
    consumers.validate_queue = lambda name: name
    monkeypatch.setitem(sys.modules, "shared.notification_consumers", consumers)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    spec = importlib.util.spec_from_file_location(
        "sahool_notif_agent_ws_ack", os.path.join(ROOT, "agents/notification/agent.py")
    )
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "sahool_notif_agent_ws_ack", mod)
    spec.loader.exec_module(mod)
    return mod


def _token(sub: str = "user-1") -> str:
    return jwt.encode(
        {
            "sub": sub,
            "iss": "sahool-auth",
            "tenant_id": "t1",
            "aud": "sahool",
            "exp": int(time.time()) + 300,
        },
        JWT_SECRET,
        algorithm="HS256",
    )


class FakeWS:
    def __init__(self, frames, *, fail_send=False):
        self._frames = list(frames)
        self.sent: list[dict] = []
        self.closed = None
        self.fail_send = fail_send
        self.registered_seen = None

    async def accept(self):
        pass

    async def receive_json(self):
        if self._frames:
            return self._frames.pop(0)
        raise ConnectionError("client closed")

    async def send_json(self, data):
        if self.fail_send:
            # Only the first send (the acknowledgement) fails; a handler that carried on after
            # closing would get its later frames through and show up in ``sent``.
            self.fail_send = False
            raise ConnectionError("socket gone")
        self.sent.append(data)

    async def close(self, code=1000, reason=""):
        self.closed = (code, reason)


def test_verified_auth_frame_gets_auth_ok_before_any_other_frame(monkeypatch):
    mod = _load_agent(monkeypatch)
    ws = FakeWS([{"type": "auth", "token": _token()}, {"type": "ping"}])
    asyncio.run(mod.ws_notifications(ws))
    assert ws.closed is None
    assert ws.sent[0] == {"type": "auth_ok"}
    assert ws.sent[1:] == [{"type": "pong"}]
    assert mod.manager.total_connections == 0  # disconnected when the client went away


def test_rejected_auth_frame_gets_no_acknowledgement(monkeypatch):
    mod = _load_agent(monkeypatch)
    for frame in ({"type": "auth", "token": "not-a-jwt"}, {"type": "ping"}):
        ws = FakeWS([frame])
        asyncio.run(mod.ws_notifications(ws))
        assert ws.closed is not None and ws.closed[0] == 1008
        assert {"type": "auth_ok"} not in ws.sent


def test_failed_acknowledgement_releases_the_connection(monkeypatch):
    mod = _load_agent(monkeypatch)
    ws = FakeWS([{"type": "auth", "token": _token("user-2")}, {"type": "ping"}], fail_send=True)
    asyncio.run(mod.ws_notifications(ws))
    assert mod.manager.total_connections == 0
    assert ws.closed == (1011, "Auth acknowledgement failed")
    # The handler stops after the 1011 close: the queued ping is never read or answered.
    assert ws.sent == []
    assert ws._frames == [{"type": "ping"}]


def test_connection_over_the_limit_gets_no_acknowledgement(monkeypatch):
    """Hospital/lab review of #1799 (W5): a refused connection is closed 1008 without auth_ok."""
    mod = _load_agent(monkeypatch)

    async def refuse(user_id, websocket, tenant_id=""):
        return False

    monkeypatch.setattr(mod.manager, "connect", refuse)
    ws = FakeWS([{"type": "auth", "token": _token("user-3")}, {"type": "ping"}])
    asyncio.run(mod.ws_notifications(ws))
    assert ws.closed is not None and ws.closed[0] == 1008
    assert ws.sent == []
