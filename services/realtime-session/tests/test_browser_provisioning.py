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
    device = dict(
        field_id="field",
        device_id="sensor",
        client_id=str(uuid4()),
        tenant_id="t",
        farm_id="farm",
        mac="aa:00:01:02:03:04",
    )
    config = tmp_path / "managed.json"
    config.write_text(
        json.dumps(
            dict(
                origin=origin,
                devices=[device],
                management="https://secure.example",
                receiver="https://receiver.example",
                receiver_bearer="delivery-only",
            )
        )
    )
    monkeypatch.setenv("SAHOOL_DEVICE_PROVISIONING_FILE", str(config))
    monkeypatch.setenv("PLATFORM_API_URL", "https://platform.example")
    monkeypatch.setenv("SAHOOL_REALTIME_ENABLED", "0")
    calls = []

    def respond(req):
        calls.append((req.method, req.url.path))
        if req.url.host == "receiver.example":
            assert req.headers["authorization"] == "Bearer delivery-only"
            assert json.loads(req.content)["websocket"]["token"] == "private-wire"
            return httpx.Response(
                200, json=dict(accepted=not reject, session_id=sid, client_id=device["client_id"])
            )
        assert req.headers["authorization"] == "Bearer caller"
        if req.url.path == "/api/v1/me":
            return httpx.Response(
                200,
                json=dict(
                    tenant_id="t",
                    user_id="u",
                    ai_policy_envelope={
                        "tenant_id": "t",
                        "contract": "sahool.ai_policy_envelope",
                        "contract_version": 2,
                        "allowed_tools": [],
                    },
                ),
            )
        if req.url.host == "platform.example":
            return httpx.Response(200, json={**device, "links": {"leases": True}})
        assert "origin" not in req.headers and req.url.host == "secure.example"
        if req.method == "DELETE":
            return httpx.Response(200, json={})
        return httpx.Response(
            201,
            json=dict(
                device_id=device["mac"],
                client_id=device["client_id"],
                session_id=sid,
                expires_at=time.time() + 299,
                voice_read_only=True,
                websocket=dict(
                    url="wss://voice.example/xiaozhi/v1/", token="private-wire", version=1
                ),
            ),
        )

    real = httpx.AsyncClient
    monkeypatch.setattr(
        provisioning.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(respond), **kw),
    )
    headers = {"Origin": origin, "Authorization": "Bearer caller"}
    body = dict(
        field_id="field", device_id="sensor", action="grant", consent=True, voice_consent=True
    )
    with TestClient(create_app()) as client:
        assert (
            client.post(
                PATH, json=body, headers={**headers, "Origin": "https://wrong.example"}
            ).status_code
            == 403
        )
        assert not calls
        assert (
            client.post(PATH, json={**body, "device_id": "other"}, headers=headers).status_code
            == 403
        )
        assert (
            client.post(PATH, json={**body, "voice_consent": False}, headers=headers).status_code
            == 403
        )
        assert not any(method != "GET" for method, _ in calls)
        response = client.post(PATH, json=body, headers=headers)
        assert response.headers["cache-control"] == "no-store"
        assert "private-wire" not in response.text and "delivery-only" not in response.text
        if reject:
            assert response.status_code == 503
        else:
            assert response.status_code == 200 and set(response.json()) == {
                "session_id",
                "status",
                "expires_at",
            }
            assert client.post(
                PATH, headers=headers, json={**body, "action": "revoke", "session_id": sid}
            ).json() == {"status": "closed"}
        assert calls[-1] == ("DELETE", "/api/v1/realtime/xiaozhi/leases/" + sid)


def test_scoped_broker_real_private_gateway_claim_and_revoke(monkeypatch):
    """Only identity, farm reads and the physical receiver are external doubles."""
    import asyncio
    from pathlib import Path

    # Load the same voice package mounted by the gateway runtime in isolation.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "realtime-agent"))
    from realtime_session.contracts import SessionError
    from realtime_session.platform import PlatformAuthority
    from realtime_session.xiaozhi_gateway import create_gateway
    from realtime_session.xiaozhi_leases import DeviceLeases

    monkeypatch.setenv("PLATFORM_API_URL", "https://platform.example")
    binding = dict(
        field_id="field",
        device_id="sensor",
        client_id=str(uuid4()),
        tenant_id="t",
        farm_id="farm",
        mac="aa:00:01:02:03:04",
    )
    config = dict(
        management="https://gateway.example",
        devices=[binding],
        receiver="https://receiver.example",
        receiver_bearer="delivery",
    )
    delivered = []

    async def send(req):
        if req.url.host == "gateway.example":
            return await gateway.handle_async_request(req)
        if req.url.host == "receiver.example":
            assert req.headers["authorization"] == "Bearer delivery"
            item = json.loads(req.content)
            delivered.append(item)
            return httpx.Response(
                200,
                json={
                    "accepted": True,
                    "session_id": item["session_id"],
                    "client_id": item["client_id"],
                },
            )
        assert req.url.host == "platform.example"
        if req.url.path == "/api/v1/me":
            actor = "u" if req.headers["authorization"] == "Bearer caller" else "other"
            return httpx.Response(
                200,
                json=dict(
                    tenant_id="t",
                    user_id=actor,
                    ai_policy_envelope={
                        "tenant_id": "t",
                        "contract": "sahool.ai_policy_envelope",
                        "contract_version": 2,
                        "allowed_tools": [],
                        "version": "v52",
                        "policy_mode": "local_only",
                        "external_llm_allowed": False,
                        "external_tts_allowed": False,
                    },
                ),
            )
        return httpx.Response(200, json={**binding, "links": {"leases": True}})

    gateway = None

    async def case():
        nonlocal gateway
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            authority = PlatformAuthority("https://platform.example", client)
            leases = DeviceLeases(authority)
            app = create_gateway(leases=leases, providers=object(), recognizer=object())
            gateway = httpx.ASGITransport(app=app)
            try:
                grant = provisioning.ProvisionRequest(
                    action="grant",
                    field_id="field",
                    device_id="sensor",
                    consent=True,
                    voice_consent=True,
                )
                lookup = provisioning.ProvisionRequest(
                    action="availability", field_id="field", device_id="sensor"
                )
                available = {"available": True}
                assert await provisioning.broker(client, config, lookup, "caller") == available
                assert not delivered
                result = await provisioning.broker(client, config, grant, "caller")
                assert set(result) == {"session_id", "expires_at", "status"}
                item = delivered[0]
                token = item["websocket"]["token"]
                args = (token, item["device_id"], item["client_id"])
                lease = await leases.claim(*args)
                assert lease.session_id == result["session_id"]
                assert await provisioning.broker(client, config, lookup, "caller") == result
                assert await provisioning.broker(client, config, lookup, "other") == available
                assert len(delivered) == 1
                for field, cid in (("other", lease.client_id), ("field", str(uuid4()))):
                    status = await leases.current_owned("caller", field, lease.device_id, cid)
                    assert status == {"status": "inactive"}
                with pytest.raises(SessionError):
                    await leases.claim(*args)
                revoke = grant.model_copy(
                    update={"action": "revoke", "session_id": lease.session_id}
                )
                assert await provisioning.broker(client, config, revoke, "caller") == {
                    "status": "closed"
                }
                assert await provisioning.broker(client, config, lookup, "caller") == available
                with pytest.raises(SessionError):
                    await leases.fetch(lease)
            finally:
                leases.close()

    asyncio.run(case())


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"links": {"leases": False}}, 403),
        ({"links": {}}, 403),
        ({"links": {"leases": "true"}}, 403),
        ({"device_id": "pump"}, 403),
        ({"tenant_id": "other"}, 403),
        ({"farm_id": "other"}, 404),
        (None, 404),
    ],
)
def test_no_lease_is_issued_unless_the_farm_allows_this_device(tmp_path, monkeypatch, change, code):
    device = dict(
        field_id="field",
        device_id="sensor",
        client_id=str(uuid4()),
        tenant_id="t",
        farm_id="farm",
        mac="aa:00:01:02:03:04",
    )
    config = tmp_path / "managed.json"
    config.write_text(
        json.dumps(
            dict(
                origin="https://ui.example",
                devices=[device],
                management="https://secure.example",
                receiver="https://receiver.example",
                receiver_bearer="delivery-only",
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SAHOOL_DEVICE_PROVISIONING_FILE", str(config))
    monkeypatch.setenv("PLATFORM_API_URL", "https://platform.example")
    monkeypatch.setenv("SAHOOL_REALTIME_ENABLED", "0")
    outside = []

    def respond(req):
        if req.url.host != "platform.example":
            outside.append(str(req.url))
            return httpx.Response(500)
        if req.url.path == "/api/v1/me":
            policy = dict(
                tenant_id="t",
                contract="sahool.ai_policy_envelope",
                contract_version=2,
                allowed_tools=[],
            )
            return httpx.Response(
                200, json=dict(tenant_id="t", user_id="u", ai_policy_envelope=policy)
            )
        if change is None and "view" not in req.url.params:
            return httpx.Response(404, json={"detail": "field unavailable"})
        return httpx.Response(200, json={**device, "links": {"leases": True}, **(change or {})})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        provisioning.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(respond), **kw),
    )
    with TestClient(create_app()) as client:
        answer = client.post(
            PATH,
            json=dict(
                field_id="field",
                device_id="sensor",
                action="grant",
                consent=True,
                voice_consent=True,
            ),
            headers={"Origin": "https://ui.example", "Authorization": "Bearer caller"},
        )
    assert answer.status_code == code, answer.text
    assert outside == []
