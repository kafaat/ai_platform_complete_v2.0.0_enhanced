"""Exercise duplicate advisory requests at the HTTP entry points."""

from __future__ import annotations

import asyncio
from threading import Lock

import httpx
import pytest
from fastapi import HTTPException

from services.ai_agronomist import advisor_request, main
from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist.agent_stores import RedisAdvisorRequestStore

pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-000000000001"
OTHER_TENANT = "00000000-0000-0000-0000-000000000002"
FIELD = "replay-field"
REQUEST = {"question": "ما حالة الحقل؟", "field_id": FIELD}
HEADERS = {"X-Tenant-Id": TENANT, "X-User-Id": "farmer-1", "Idempotency-Key": "operation-1"}


class ReplayRedis:
    """Model Redis SET NX and record which writes were confirmed by AOF."""

    def __init__(self):
        self.records = {}
        self.expiries = {}
        self.waits = []
        self.fsyncs = 1
        self.lock = Lock()

    def pipeline(self, *, transaction):
        assert transaction is False
        return ReplayPipeline(self)

    def get(self, key):
        with self.lock:
            return self.records.get(key)

    def set(self, key, value, *, nx=False, xx=False, ex=None, keepttl=False):
        with self.lock:
            if nx and key in self.records:
                return None
            if xx and key not in self.records:
                return None
            self.records[key] = value
            if not keepttl:
                self.expiries[key] = ex
            return True

    def execute_command(self, *command):
        assert command == ("WAITAOF", 1, 0, 2000)
        self.waits.append(command)
        return [self.fsyncs, 0]


class ReplayPipeline:
    def __init__(self, redis):
        self.redis = redis
        self.commands = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def set(self, *args, **kwargs):
        self.commands.append((self.redis.set, args, kwargs))

    def execute_command(self, *args):
        self.commands.append((self.redis.execute_command, args, {}))

    def execute(self):
        return [command(*args, **kwargs) for command, args, kwargs in self.commands]


@pytest.fixture
async def advisor(monkeypatch):
    redis = ReplayRedis()
    monkeypatch.setattr(main, "_ADVISOR_REQUEST_STORE", RedisAdvisorRequestStore(redis))
    audit = []
    owner_checks = []

    async def reauthorize(**kwargs):
        owner_checks.append(kwargs)

    async def execute(request, *, endpoint_mode, save_agent_tool_audit, **_):
        save_agent_tool_audit({"field_id": request.field_id, "outcome": "called"})
        return {"mode": endpoint_mode, "field_id": request.field_id, "version": len(audit)}

    monkeypatch.setattr(main, "_save_agent_tool_audit", audit.append)
    monkeypatch.setattr(main, "_build_evidence_response_runtime", execute)
    monkeypatch.setattr(advisor_request, "authorize_advisor_replay", reauthorize)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://advisor"
    ) as client:
        yield client, redis, audit, owner_checks


@pytest.mark.parametrize("has_store", [False, True])
async def test_liveness_advertises_replay_support_without_running_the_advisor(
    advisor, monkeypatch, has_store
):
    client, _, audit, owner_checks = advisor
    if not has_store:
        monkeypatch.setattr(main, "_ADVISOR_REQUEST_STORE", None)

    response = await client.get("/healthz")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["request_replay_supported"] is has_store
    assert not audit and not owner_checks


@pytest.mark.parametrize("route", ["query", "chat", "explain", "recommend"])
async def test_completed_request_replays_without_another_tool_record(advisor, route):
    client, redis, audit, owner_checks = advisor
    path = f"/v1/{route}"
    first = await client.post(path, headers=HEADERS, json=REQUEST)
    replay = await client.post(path, headers=HEADERS, json={**REQUEST, "tenant_id": TENANT})
    conflict = await client.post(path, headers=HEADERS, json={**REQUEST, "question": "سؤال آخر"})

    assert first.status_code == replay.status_code == 200
    assert replay.json() == first.json()
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "idempotency_key_payload_conflict"
    assert len(audit) == 1
    assert (
        owner_checks
        == [{"tenant_id": TENANT, "field_id": FIELD, "voice_read_only": False, "actor_headers": {}}]
        * 3
    )
    assert len(redis.waits) == 3
    assert set(redis.expiries.values()) == {None, 30 * 24 * 3600}


async def test_conflicts_and_scope_use_authenticated_identity(advisor):
    client, _, audit, _ = advisor
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    changed_route = await client.post("/v1/explain", headers=HEADERS, json=REQUEST)
    assert changed_route.status_code == 409
    for header, value in (("X-User-Id", "farmer-2"), ("X-Tenant-Id", OTHER_TENANT)):
        response = await client.post("/v1/chat", headers={**HEADERS, header: value}, json=REQUEST)
        assert response.status_code == 200
    assert len(audit) == 3


@pytest.mark.parametrize(
    ("key", "headers", "body", "status", "detail"),
    [
        ("operation-1", {"X-User-Id": ""}, {}, 403, "missing_user"),
        ("operation-1", {}, {"tenant_id": OTHER_TENANT}, 403, "tenant_mismatch"),
        (
            "operation-1",
            {},
            {"current_field_state": {}},
            403,
            "current_field_state_requires_service_token",
        ),
        ("other,key", {}, {}, 400, "invalid_idempotency_key"),
        ("a" * 129, {}, {}, 400, "invalid_idempotency_key"),
    ],
)
async def test_invalid_requests_do_not_create_a_reservation(
    advisor, key, headers, body, status, detail
):
    client, redis, audit, _ = advisor
    response = await client.post(
        "/v1/chat", headers={**HEADERS, **headers, "Idempotency-Key": key}, json={**REQUEST, **body}
    )
    assert response.status_code == status
    assert response.json()["detail"] == detail
    assert not audit and not redis.records


async def test_repeated_key_headers_are_rejected(advisor):
    client, redis, audit, _ = advisor
    response = await client.post(
        "/v1/chat", headers=[*HEADERS.items(), ("Idempotency-Key", "operation-1")], json=REQUEST
    )
    assert response.status_code == 400
    assert not audit and not redis.records


async def test_in_flight_and_cancelled_requests_do_not_run_twice(monkeypatch, advisor):
    client, _, audit, _ = advisor
    entered = asyncio.Event()

    async def execute(request, *, save_agent_tool_audit, **_):
        save_agent_tool_audit({"field_id": request.field_id})
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(main, "_build_evidence_response_runtime", execute)
    first = asyncio.create_task(client.post("/v1/chat", headers=HEADERS, json=REQUEST))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        repeated = await asyncio.wait_for(
            client.post("/v1/chat", headers=HEADERS, json=REQUEST), timeout=2
        )
        assert repeated.status_code == 409
    finally:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert retry.status_code == 409
    assert retry.json()["detail"] == "advisor_request_in_progress_or_unconfirmed"
    assert len(audit) == 1


async def test_unconfirmed_reservation_prevents_effects(advisor):
    client, redis, audit, _ = advisor
    redis.fsyncs = 0
    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert first.status_code == 503
    assert retry.status_code == 409
    assert not audit


async def test_unavailable_receipt_write_does_not_repeat_effects(monkeypatch, advisor):
    client, _, audit, _ = advisor

    def lost_connection(*_):
        raise OSError("lost connection before storing response")

    monkeypatch.setattr(main._ADVISOR_REQUEST_STORE, "complete", lost_connection)
    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert first.status_code == 503
    assert first.json()["detail"] == "advisor_idempotency_result_unconfirmed"
    assert retry.status_code == 409
    assert len(audit) == 1


async def test_receipt_is_not_returned_before_disk_confirmation(advisor):
    client, redis, audit, _ = advisor
    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert first.status_code == 200
    redis.fsyncs = 0
    retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert retry.status_code == 503
    redis.fsyncs = 1
    confirmed = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert confirmed.status_code == 200
    assert confirmed.json() == first.json()
    assert len(audit) == 1


async def test_expired_response_cannot_reopen_request(advisor):
    client, redis, audit, _ = advisor
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    for key, expires in redis.expiries.items():
        if expires is not None:
            redis.records.pop(key)
    retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert retry.status_code == 409
    assert len(audit) == 1


async def test_denied_field_access_leaves_new_key_unused(monkeypatch, advisor):
    client, redis, audit, _ = advisor
    authorization = "Bearer gateway-session"
    headers = {**HEADERS, "Authorization": authorization}
    permitted = False

    async def authorize(**kwargs):
        assert kwargs["actor_headers"] == {
            "Authorization": authorization,
            "X-User-Id": "farmer-1",
        }
        if not permitted:
            raise HTTPException(404, "field_not_found")

    monkeypatch.setattr(advisor_request, "authorize_advisor_replay", authorize)
    denied = await client.post("/v1/chat", headers=headers, json=REQUEST)
    assert denied.status_code == 404
    assert not audit and not redis.records and not redis.waits

    permitted = True
    accepted = await client.post("/v1/chat", headers=headers, json=REQUEST)
    assert accepted.status_code == 200
    assert len(audit) == 1
    assert all(authorization not in record for record in redis.records.values())


async def test_replay_revalidates_current_field_access(monkeypatch, advisor):
    client, _, audit, _ = advisor
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200

    async def field_unavailable(**_):
        raise HTTPException(404, "field_not_found")

    monkeypatch.setattr(advisor_request, "authorize_advisor_replay", field_unavailable)
    retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert retry.status_code == 404
    assert len(audit) == 1


async def test_voice_replay_checks_the_current_owner_policy(monkeypatch):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(runtime, "AGENT_TOKEN", "test-service-token")
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", "a" * 32)
    envelope = {
        "tenant_id": TENANT,
        "contract": "sahool.ai_policy_envelope",
        "contract_version": 2,
        "version": "v52",
        "policy_mode": "local_only",
        "allowed_tools": [],
        "external_llm_allowed": False,
        "external_tts_allowed": False,
    }
    owner_supports_replay = True

    def owner(request):
        assert request.method == "GET"
        assert request.url.path == f"/internal/fields/{FIELD}/state"
        assert dict(request.url.params) == {
            "tenant_id": TENANT,
            "replay_authorization": "true",
            "engine_proposals": "true",
            "ai_context": "true",
        }
        assert request.headers["X-Agent-Token"] == "test-service-token"
        if not owner_supports_replay:
            return httpx.Response(200, json={"engine_proposals": {"status": "disabled"}})
        return httpx.Response(
            200,
            json={
                "status": "authorized",
                "tenant_id": TENANT,
                "field_id": FIELD,
                "ai_policy_envelope": envelope,
            },
        )

    transport = httpx.MockTransport(owner)
    monkeypatch.setattr(runtime.httpx, "AsyncClient", lambda: real_client(transport=transport))
    await runtime.authorize_advisor_replay(tenant_id=TENANT, field_id=FIELD, voice_read_only=True)
    envelope["policy_mode"] = "full_external"
    with pytest.raises(HTTPException, match="voice_local_policy_required") as failure:
        await runtime.authorize_advisor_replay(
            tenant_id=TENANT, field_id=FIELD, voice_read_only=True
        )
    assert failure.value.status_code == 403
    owner_supports_replay = False
    with pytest.raises(HTTPException, match="advisor_replay_authorization_unavailable") as failure:
        await runtime.authorize_advisor_replay(
            tenant_id=TENANT, field_id=FIELD, voice_read_only=True
        )
    assert failure.value.status_code == 503


async def test_owner_replay_receipt_must_confirm_the_delegated_actor(monkeypatch):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(runtime, "AGENT_TOKEN", "test-service-token")
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", "a" * 32)
    actor_headers = {"Authorization": "Bearer gateway-session", "X-User-Id": "farmer-1"}
    receipt = {"status": "authorized", "tenant_id": TENANT, "field_id": FIELD}

    def owner(request):
        assert request.headers["Authorization"] == actor_headers["Authorization"]
        assert request.headers["X-User-Id"] == actor_headers["X-User-Id"]
        return httpx.Response(200, json=receipt)

    transport = httpx.MockTransport(owner)
    monkeypatch.setattr(runtime.httpx, "AsyncClient", lambda: real_client(transport=transport))

    async def authorize():
        await runtime.authorize_advisor_replay(
            tenant_id=TENANT,
            field_id=FIELD,
            voice_read_only=False,
            actor_headers=actor_headers,
        )

    with pytest.raises(HTTPException, match="advisor_replay_authorization_unavailable"):
        await authorize()
    receipt["user_id"] = "farmer-2"
    with pytest.raises(HTTPException, match="advisor_replay_authorization_unavailable"):
        await authorize()
    receipt["user_id"] = "farmer-1"
    await authorize()


async def test_requests_without_key_keep_the_existing_behavior(monkeypatch, advisor):
    client, _, audit, _ = advisor
    monkeypatch.setattr(main, "_ADVISOR_REQUEST_STORE", None)
    legacy_headers = {"X-Tenant-Id": TENANT}
    for _ in range(2):
        assert (
            await client.post("/v1/chat", headers=legacy_headers, json=REQUEST)
        ).status_code == 200
    assert len(audit) == 2
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 503
    assert len(audit) == 2
