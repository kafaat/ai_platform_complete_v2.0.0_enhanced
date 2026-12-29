import json
import time
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from realtime_session import provisioning
from realtime_session.session_runtime import create_app

PATH = "/api/v1/realtime/device-provisioning"


@pytest.mark.parametrize("reject", [False, True])
def test_device_secret_is_delivered_only_to_the_bound_receiver(tmp_path, monkeypatch, reject):
    sid = uuid4().hex
    origin = "https://ui.example"
    device = dict(field_id="field", device_id="sensor", client_id=str(uuid4()), tenant_id="t",
                  farm_id="farm", mac="aa:00:01:02:03:04")
    config = tmp_path / "managed.json"
    config.write_text(json.dumps(dict(origin=origin, devices=[device], management="https://secure.example",
                                      receiver="https://receiver.example", receiver_bearer="delivery-only")))
    monkeypatch.setenv("SAHOOL_DEVICE_PROVISIONING_FILE", str(config))
    monkeypatch.setenv("PLATFORM_API_URL", "https://platform.example")
    monkeypatch.setenv("SAHOOL_REALTIME_ENABLED", "0")
    calls = []

    def respond(req):
        calls.append((req.method, req.url.path))
        if req.url.host == "receiver.example":
            assert req.headers["authorization"] == "Bearer delivery-only"
            assert json.loads(req.content)["websocket"]["token"] == "private-wire"
            return httpx.Response(200, json=dict(accepted=not reject, session_id=sid, client_id=device["client_id"]))
        assert req.headers["authorization"] == "Bearer caller"
        if req.url.path == "/api/v1/me":
            return httpx.Response(200, json=dict(tenant_id="t", user_id="u", ai_policy_envelope={
                "tenant_id": "t", "contract": "sahool.ai_policy_envelope", "contract_version": 2, "allowed_tools": [],
            }))
        if req.url.host == "platform.example":
            return httpx.Response(200, json={**device, "links": {"leases": True}})
        assert "origin" not in req.headers and req.url.host == "secure.example"
        if req.method == "DELETE":
            return httpx.Response(200, json={})
        return httpx.Response(201, json=dict(
            device_id=device["mac"], client_id=device["client_id"], session_id=sid,
            expires_at=time.time()+299, voice_read_only=True,
            websocket=dict(url="wss://voice.example/xiaozhi/v1/", token="private-wire", version=1),
        ))

    real = httpx.AsyncClient
    monkeypatch.setattr(provisioning.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(respond), **kw))
    headers = {"Origin": origin, "Authorization": "Bearer caller"}
    body = dict(field_id="field", device_id="sensor", action="grant", consent=True, voice_consent=True)
    with TestClient(create_app()) as client:
        assert client.post(PATH, json=body, headers={**headers, "Origin": "https://wrong.example"}).status_code == 403
        assert not calls
        assert client.post(PATH, json={**body, "device_id": "other"}, headers=headers).status_code == 403
        assert client.post(PATH, json={**body, "voice_consent": False}, headers=headers).status_code == 403
        assert not any(method != "GET" for method, _ in calls)
        response = client.post(PATH, json=body, headers=headers)
        assert response.headers["cache-control"] == "no-store"
        assert "private-wire" not in response.text and "delivery-only" not in response.text
        if reject:
            assert response.status_code == 503
        else:
            assert response.status_code == 200 and set(response.json()) == {"session_id", "status", "expires_at"}
            assert client.post(PATH, headers=headers, json={**body, "action": "revoke", "session_id": sid}).json() == {"status": "closed"}
        assert calls[-1] == ("DELETE", "/api/v1/realtime/xiaozhi/leases/" + sid)
