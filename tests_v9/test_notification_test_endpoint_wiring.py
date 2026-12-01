"""Exercise the test publisher through the agent's HTTP and JetStream wiring."""

from __future__ import annotations

import asyncio
import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from nats.aio.msg import Msg

from agents.notification import agent
from nats import errors

pytestmark = pytest.mark.unit

_PATH = "/notification/test"
_TOKEN = {"X-Agent-Token": "notification-test-only"}
_PARAMS = {"tenant_id": "tenant-a", "event_type": "alerts.weather"}
_IGNORED_PAYLOAD_TENANT = {"tenant_id": "tenant-b", "message": "تنبيه تجريبي"}


def _http_client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent")


def test_direct_entrypoint_serves_route_before_uvicorn_blocks(monkeypatch):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", _TOKEN["X-Agent-Token"])
    observed = []

    def serve(app, *, host, port):
        assert (host, port) == ("0.0.0.0", 8123)

        async def post():
            async with _http_client(app) as client:
                return await client.post(_PATH, params=_PARAMS, json={})

        observed.append(asyncio.run(post()).status_code)

    monkeypatch.setitem(sys.modules, "uvicorn", SimpleNamespace(run=serve))
    runpy.run_path(str(Path(agent.__file__)), run_name="__main__")

    assert observed == [403]


@pytest.fixture
async def publisher(monkeypatch):
    # Keep the application lifespan and JetStream publish path intact. Only the
    # broker I/O and unrelated background subscriptions are replaced.
    connect = AsyncMock()
    request = AsyncMock()
    monkeypatch.setattr(agent.NATS, "connect", connect)
    monkeypatch.setattr(agent.NATS, "close", AsyncMock())
    monkeypatch.setattr(agent.NATS, "is_connected", True)
    monkeypatch.setattr(agent.NATS, "request", request)
    monkeypatch.setattr(agent, "_subscription_loop", AsyncMock())
    monkeypatch.setattr(agent, "_nc", None)
    monkeypatch.setattr(agent, "_js", None)
    monkeypatch.setattr(agent, "NATS_URL", "nats://127.0.0.1:14222")
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", _TOKEN["X-Agent-Token"])
    async with agent.app.router.lifespan_context(agent.app), _http_client(agent.app) as client:
        connect.assert_awaited_once_with(agent.NATS_URL, max_reconnect_attempts=-1)
        yield client, request


async def test_imported_route_waits_for_jetstream_ack_and_keeps_envelope_tenant(publisher):
    client, request = publisher
    started = asyncio.Event()
    ack = asyncio.Event()

    async def accept(*args, **kwargs):
        started.set()
        await ack.wait()
        return Msg(_client=agent._nc, data=b'{"stream":"sahool","seq":1}')

    request.side_effect = accept
    task = asyncio.create_task(
        client.post(_PATH, params=_PARAMS, headers=_TOKEN, json=_IGNORED_PAYLOAD_TENANT)
    )
    waiter = asyncio.create_task(started.wait())
    try:
        done, _ = await asyncio.wait(
            [task, waiter],
            timeout=5,
            return_when=asyncio.FIRST_COMPLETED,
        )
        assert waiter in done and task not in done, "HTTP responded before broker acceptance"
    finally:
        waiter.cancel()
        ack.set()
        response = await asyncio.wait_for(task, timeout=5)

    assert response.status_code == 200
    assert response.json() == {"published": "sahool.alerts.weather"}
    request.assert_awaited_once()
    subject, payload = request.await_args.args
    assert subject == "sahool.alerts.weather"
    assert json.loads(payload) == {**_IGNORED_PAYLOAD_TENANT, "tenant_id": "tenant-a"}


@pytest.mark.parametrize(
    "failure", [errors.ConnectionClosedError, errors.NoRespondersError, errors.TimeoutError]
)
async def test_broker_failure_cannot_report_published(publisher, failure):
    client, request = publisher
    request.side_effect = failure

    response = await client.post(_PATH, params=_PARAMS, headers=_TOKEN, json={})

    assert response.status_code == 503
    assert "published" not in response.json()
    request.assert_awaited_once()


async def test_jetstream_api_rejection_cannot_report_published(publisher):
    client, request = publisher
    request.return_value = Msg(
        _client=agent._nc, data=b'{"error":{"code":400,"description":"stream mismatch"}}'
    )

    response = await client.post(_PATH, params=_PARAMS, headers=_TOKEN, json={})

    assert response.status_code == 503
    assert "published" not in response.json()
    request.assert_awaited_once()


async def test_disconnected_lifespan_client_rejects_publish(publisher, monkeypatch):
    client, request = publisher
    monkeypatch.setattr(agent.NATS, "is_connected", False)

    response = await client.post(_PATH, params=_PARAMS, headers=_TOKEN, json={})

    assert response.status_code == 503
    assert "published" not in response.json()
    request.assert_not_awaited()


@pytest.mark.parametrize("header", [{}, {"X-Agent-Token": "incorrect"}, _TOKEN])
async def test_missing_bad_or_unconfigured_service_token_rejects_publish(
    publisher, monkeypatch, header
):
    client, request = publisher
    if header == _TOKEN:
        monkeypatch.delenv("SAHOOL_AGENT_TOKEN")

    response = await client.post(_PATH, params=_PARAMS, headers=header, json={})

    assert response.status_code == 403
    request.assert_not_awaited()


@pytest.mark.parametrize(
    "params",
    [
        {**_PARAMS, "tenant_id": " "},
        {**_PARAMS, "event_type": "alerts.>"},
        {**_PARAMS, "event_type": "alerts..weather"},
        {**_PARAMS, "event_type": "notification.dead_letter"},
    ],
)
async def test_invalid_tenant_or_subject_rejects_publish(publisher, params):
    client, request = publisher

    response = await client.post(_PATH, params=params, headers=_TOKEN, json={})

    assert response.status_code == 400
    request.assert_not_awaited()
