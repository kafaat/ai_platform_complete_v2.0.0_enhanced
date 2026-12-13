"""Exercise duplicate advisory requests at the HTTP entry points."""

from __future__ import annotations

import asyncio
import json
from threading import Lock

import httpx
import pytest
from fastapi import HTTPException

from services.ai_agronomist import advisor_request, agent_stores, main
from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist.agent_stores import AdvisorReservationLost, RedisAdvisorRequestStore

pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-000000000001"
OTHER_TENANT = "00000000-0000-0000-0000-000000000002"
FIELD = "replay-field"
REQUEST = {"question": "ما حالة الحقل؟", "field_id": FIELD}
HEADERS = {"X-Tenant-Id": TENANT, "X-User-Id": "farmer-1", "Idempotency-Key": "operation-1"}


class ReplayRedis:
    """Model Redis SET NX/XX with expiry, and record which writes were confirmed by AOF."""

    def __init__(self):
        self.records = {}
        self.expiries = {}  # key -> seconds left; None means the key never expires
        self.waits = []
        self.fsyncs = 1
        self.lock = Lock()

    def pipeline(self, *, transaction):
        assert transaction is False
        return ReplayPipeline(self)

    def tick(self, seconds):
        """Let time pass: keys whose expiry ran out are gone, as on a real server."""
        with self.lock:
            for key, left in list(self.expiries.items()):
                if left is None:
                    continue
                if left <= seconds:
                    self.records.pop(key, None)
                    self.expiries.pop(key, None)
                else:
                    self.expiries[key] = left - seconds

    def get(self, key):
        with self.lock:
            return self.records.get(key)

    def set(self, key, value, *, nx=False, xx=False, ex=None, px=None, keepttl=False):
        with self.lock:
            if nx and key in self.records:
                return None
            if xx and key not in self.records:
                return None
            self.records[key] = value
            if not keepttl:
                self.expiries[key] = px / 1000 if px is not None else ex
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
    # First request: the claim, the effects phase, the response, the completed record.
    # The replay confirms the stored response once more. The conflict writes nothing.
    assert len(redis.waits) == 5
    # A completed request leaves two keys, and both expire with the retention period.
    assert len(redis.records) == 2
    assert set(redis.expiries.values()) == {30 * 24 * 3600}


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


async def test_a_missing_response_or_record_alone_cannot_reopen_request(advisor):
    client, redis, audit, _ = advisor
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    (response_key,) = [key for key in redis.records if key.endswith(":response")]
    (record_key,) = [key for key in redis.records if not key.endswith(":response")]

    response = redis.records.pop(response_key)
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 409
    redis.records[response_key] = response
    redis.records.pop(record_key)
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 409
    assert len(audit) == 1


async def test_a_completed_request_is_forgotten_only_after_the_retention_period(advisor):
    client, redis, audit, _ = advisor
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    redis.tick(30 * 24 * 3600 - 1)
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    assert len(audit) == 1
    redis.tick(1)
    assert not redis.records
    # The request was completed and its response kept for the whole period. Nothing is
    # left unsettled, so the key is new again.
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    assert len(audit) == 2


@pytest.mark.parametrize("status", [502, 503])
async def test_dependency_failure_before_any_owner_write_releases_the_key(
    monkeypatch, advisor, status
):
    client, redis, audit, _ = advisor
    healthy = main._build_evidence_response_runtime
    gates = []

    async def dependency_down(request, *, before_owner_write, **_):
        gates.append(before_owner_write)
        raise HTTPException(status, {"reason_code": "advisory_dependency_unavailable"})

    monkeypatch.setattr(main, "_build_evidence_response_runtime", dependency_down)
    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert first.status_code == status
    assert gates and gates[0] is not None
    # The released record lasts one millisecond; no reservation survives the failure.
    assert set(redis.expiries.values()) == {0.001}
    redis.tick(0.001)
    assert not redis.records

    monkeypatch.setattr(main, "_build_evidence_response_runtime", healthy)
    retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert retry.status_code == 200
    assert len(audit) == 1
    replay = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert replay.status_code == 200 and replay.json() == retry.json()
    assert len(audit) == 1


@pytest.mark.parametrize("owner_write", ["audit", "approval", "advice_event"])
async def test_failure_after_an_owner_write_never_reopens_by_time_alone(
    monkeypatch, advisor, owner_write
):
    client, redis, audit, _ = advisor
    approvals = []
    runs = []
    monkeypatch.setattr(main, "_save_pending_approval", approvals.append)

    async def fails_after_owner_write(
        request, *, save_agent_tool_audit, save_pending_approval, before_owner_write, **_
    ):
        runs.append(owner_write)
        if owner_write == "audit":
            save_agent_tool_audit({"field_id": request.field_id})
        elif owner_write == "approval":
            save_pending_approval({"id": "apr_1", "tenant_id": TENANT})
        else:
            before_owner_write()  # the runtime calls this before the platform's advice event
        raise HTTPException(503, "upstream_failed_after_the_write")

    monkeypatch.setattr(main, "_build_evidence_response_runtime", fails_after_owner_write)
    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert first.status_code == 503
    assert len(audit) + len(approvals) == (0 if owner_write == "advice_event" else 1)

    # The unsettled record has no expiry: neither the lease nor the retention period frees it.
    ((record_key, record),) = redis.records.items()
    assert json.loads(record)["phase"] == "effects"
    assert redis.expiries[record_key] is None
    for elapsed in (agent_stores._ADVISOR_RESERVATION_LEASE_S + 1, 365 * 24 * 3600):
        redis.tick(elapsed)
        retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
        assert retry.status_code == 409
        assert retry.json()["detail"] == "advisor_request_in_progress_or_unconfirmed"
    assert runs == [owner_write]


async def test_cancelled_request_without_owner_writes_reopens_only_after_its_lease(
    monkeypatch, advisor
):
    client, redis, audit, _ = advisor
    healthy = main._build_evidence_response_runtime
    entered = asyncio.Event()

    async def hangs_before_any_write(*_, **__):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(main, "_build_evidence_response_runtime", hangs_before_any_write)
    first = asyncio.create_task(client.post("/v1/chat", headers=HEADERS, json=REQUEST))
    await asyncio.wait_for(entered.wait(), timeout=2)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    monkeypatch.setattr(main, "_build_evidence_response_runtime", healthy)
    assert set(redis.expiries.values()) == {agent_stores._ADVISOR_RESERVATION_LEASE_S}
    redis.tick(agent_stores._ADVISOR_RESERVATION_LEASE_S - 1)
    held = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert held.status_code == 409 and not audit
    redis.tick(1)
    retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert retry.status_code == 200
    assert len(audit) == 1


async def test_owner_write_is_refused_once_the_lease_is_lost(monkeypatch, advisor):
    client, redis, audit, _ = advisor

    async def outlives_its_lease(request, *, save_agent_tool_audit, **_):
        redis.tick(agent_stores._ADVISOR_RESERVATION_LEASE_S)
        save_agent_tool_audit({"field_id": request.field_id})
        pytest.fail("the audit write ran without a held reservation")

    monkeypatch.setattr(main, "_build_evidence_response_runtime", outlives_its_lease)
    response = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert response.status_code == 503
    assert response.json()["detail"] == "advisor_idempotency_store_unavailable"
    assert not audit and not redis.records


def test_another_holders_token_cannot_move_or_release_a_reservation():
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = store.binding(TENANT, "farmer-1", "operation-1", "chat", {"question": "q"})
    cached, token = store.claim(key, digest)
    assert cached is None and token

    with pytest.raises(AdvisorReservationLost):
        store.begin_effects(key, digest, "another-token")
    assert store.release(key, digest, "another-token") is False
    with pytest.raises(RuntimeError, match="reservation changed"):
        store.complete(key, digest, "another-token", {"answer": "x"})
    assert json.loads(redis.records[key])["phase"] == "reserved"

    store.begin_effects(key, digest, token)
    assert store.release(key, digest, token) is False  # an owner-side write may exist
    assert json.loads(redis.records[key])["phase"] == "effects"


async def test_a_claim_written_before_phases_existed_is_read_as_unsettled(advisor):
    client, redis, audit, _ = advisor
    store = main._ADVISOR_REQUEST_STORE
    body = main.AdvisorQuery(**REQUEST).model_dump(mode="json") | {"tenant_id": TENANT}
    key, digest = store.binding(TENANT, "farmer-1", "operation-1", "chat", body)
    redis.records[key] = digest.encode()
    redis.expiries[key] = None

    retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert retry.status_code == 409
    assert retry.json()["detail"] == "advisor_request_in_progress_or_unconfirmed"
    other = await client.post("/v1/chat", headers=HEADERS, json={**REQUEST, "question": "آخر"})
    assert other.json()["detail"] == "idempotency_key_payload_conflict"
    assert not audit


async def test_an_oversized_response_is_answered_once_and_not_retained(monkeypatch, advisor):
    client, redis, audit, _ = advisor
    limit = agent_stores._ADVISOR_RESPONSE_MAX_BYTES

    async def large_answer(request, *, save_agent_tool_audit, **_):
        save_agent_tool_audit({"field_id": request.field_id})
        return {"answer_ar": "ن" * limit}

    monkeypatch.setattr(main, "_build_evidence_response_runtime", large_answer)
    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert first.status_code == 200
    assert len(first.json()["answer_ar"]) == limit

    (stored,) = [value for key, value in redis.records.items() if key.endswith(":response")]
    assert len(stored.encode()) < 200
    assert sum(len(str(value).encode()) for value in redis.records.values()) < 1024
    replay = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert replay.status_code == 409
    assert replay.json()["detail"] == "advisor_response_not_retained"
    assert len(audit) == 1


async def test_a_response_at_the_size_limit_is_retained(monkeypatch, advisor):
    client, redis, _, _ = advisor
    limit = agent_stores._ADVISOR_RESPONSE_MAX_BYTES
    envelope = len(json.dumps({"answer_ar": ""}).encode())

    async def answer_at_the_limit(*_, **__):
        return {"answer_ar": "a" * (limit - envelope)}

    monkeypatch.setattr(main, "_build_evidence_response_runtime", answer_at_the_limit)
    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    replay = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert first.status_code == replay.status_code == 200
    assert replay.json() == first.json()
    (stored,) = [value for key, value in redis.records.items() if key.endswith(":response")]
    assert len(stored.encode()) == limit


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
