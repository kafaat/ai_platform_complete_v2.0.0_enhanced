"""Exercise duplicate advisory requests at the HTTP entry points."""

from __future__ import annotations

import asyncio
import json
from threading import RLock

import httpx
import pytest
from fastapi import HTTPException

from services.ai_agronomist import advisor_request, agent_stores, main
from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist.agent_stores import (
    AdvisorReplayCapacityFull,
    AdvisorRequestUnconfirmed,
    AdvisorReservationLost,
    AdvisorResponseNotRetained,
    RedisAdvisorRequestStore,
)
from tests_v9.conftest import make_token
from tests_v9.test_redis_acl_per_service import _live_binary, _login, _password_for, _running_server

pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-000000000001"
OTHER_TENANT = "00000000-0000-0000-0000-000000000002"
FIELD = "replay-field"
REQUEST = {"question": "ما حالة الحقل؟", "field_id": FIELD}
HEADERS = {"X-Tenant-Id": TENANT, "X-User-Id": "farmer-1", "Idempotency-Key": "operation-1"}


class ReplayRedis:
    """Model slot changes and expiry, including WATCH invalidation and same-socket WAITAOF."""

    def __init__(self):
        self.connection_pool = self
        self.records = {}
        self.revisions = {}
        self.expiries = {}
        self.waits = []
        self.fsyncs = 1
        self.wait_outcomes = {}
        self.before_exec = None
        self.transaction_sizes = []
        self.lock = RLock()

    @property
    def request_records(self):
        return {key: value for key, value in self.records.items() if ":admission:" not in key}

    def get_connection(self):
        return ReplayConnection(self)

    def release(self, connection):
        assert connection.commands is None and not connection.watched

    def tick(self, seconds):
        with self.lock:
            for key, left in list(self.expiries.items()):
                if left is None:
                    continue
                if left <= seconds:
                    self.records.pop(key, None)
                    self.expiries.pop(key, None)
                    self.revisions[key] = self.revisions.get(key, 0) + 1
                else:
                    self.expiries[key] = left - seconds

    def set(self, key, value, *options):
        if "NX" in options and key in self.records:
            return None
        if "XX" in options and key not in self.records:
            return None
        self.records[key] = value.decode() if isinstance(value, bytes) else value
        self.revisions[key] = self.revisions.get(key, 0) + 1
        if "EX" in options:
            self.expiries[key] = options[options.index("EX") + 1]
        elif "PX" in options:
            self.expiries[key] = options[options.index("PX") + 1] / 1000
        elif "KEEPTTL" not in options:
            self.expiries[key] = None
        return "OK"


class ReplayConnection:
    def __init__(self, redis):
        self.redis = redis
        self.watched = {}
        self.commands = None
        self.wrote = False

    def disconnect(self):
        self.commands = None
        self.watched.clear()

    def send_command(self, command, *args, check_health):
        assert not check_health
        self.pending = (command, args)

    def read_response(self):
        command, args = self.pending
        redis = self.redis
        with redis.lock:
            if command == "WATCH":
                self.watched.update((key, redis.revisions.get(key, 0)) for key in args)
                return "OK"
            if command == "GET":
                return redis.records.get(args[0])
            if command == "MULTI":
                assert self.watched and self.commands is None
                self.commands = []
                return "OK"
            if command == "SET":
                assert self.commands is not None
                self.commands.append(args)
                return "QUEUED"
            if command == "EXEC":
                if redis.before_exec is not None:
                    hook, redis.before_exec = redis.before_exec, None
                    hook()
                changed = any(redis.revisions.get(key, 0) != n for key, n in self.watched.items())
                commands = self.commands
                self.disconnect()
                if changed:
                    return None
                self.wrote = True
                redis.transaction_sizes.append(len(commands))
                return [redis.set(*item) for item in commands]
            if command == "WAITAOF":
                assert self.wrote and self.commands is None and args == (1, 0, 2000)
                redis.waits.append(args)
                outcome = redis.wait_outcomes.pop(len(redis.waits), redis.fsyncs)
                if callable(outcome):
                    outcome = outcome()
                if isinstance(outcome, Exception):
                    raise outcome
                return [outcome, 0]
            assert command == "UNWATCH"
            self.watched.clear()
            return "OK"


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
    # Claim, effects, atomic completion, and one acknowledgement for the replay.
    assert len(redis.waits) == 4
    assert len(redis.request_records) == 2
    assert {redis.expiries[key] for key in redis.request_records} == {None, 30 * 24 * 3600}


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

    def lost_connection(*_, **__):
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
    (response_key,) = [key for key in redis.request_records if key.endswith(":response")]
    (record_key,) = [key for key in redis.request_records if not key.endswith(":response")]

    response = redis.records.pop(response_key)
    expired = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert expired.status_code == 409
    assert expired.json()["detail"] == "advisor_response_not_retained"

    redis.records[response_key] = response
    redis.records.pop(record_key)
    orphaned = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert orphaned.status_code == 409
    assert orphaned.json()["detail"] == "advisor_request_in_progress_or_unconfirmed"
    assert len(audit) == 1


async def test_response_expiry_never_reopens_a_completed_request(advisor):
    client, redis, audit, _ = advisor
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    redis.tick(30 * 24 * 3600 - 1)
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    assert len(audit) == 1
    redis.tick(1)
    (record_key,) = redis.request_records
    assert redis.expiries[record_key] is None
    assert json.loads(redis.records[record_key])["phase"] == "completed"
    expired = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert expired.status_code == 409
    assert expired.json()["detail"] == "advisor_response_not_retained"
    assert len(audit) == 1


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
    # The release is immediately reusable, including before the short marker expires.
    (record_key,) = redis.request_records
    assert redis.expiries[record_key] == 0.001
    assert json.loads(redis.records[record_key])["phase"] == "released"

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
    ((record_key, record),) = redis.request_records.items()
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
    assert {redis.expiries[key] for key in redis.request_records} == {
        agent_stores._ADVISOR_RESERVATION_LEASE_S
    }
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
    assert not audit and not redis.request_records


def test_another_holders_token_cannot_move_or_release_a_reservation():
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = store.binding(TENANT, "farmer-1", "operation-1", "chat", {"question": "q"})
    cached, token = store.claim(key, digest, TENANT)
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

    ((record_key, stored),) = redis.request_records.items()
    assert json.loads(stored)["response_not_retained"] is True
    assert redis.expiries[record_key] is None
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
    # A real signed session: the advisor verifies it (F180-N06) before forwarding it unchanged.
    authorization = "Bearer " + make_token(user_id="farmer-1", role="farmer", tenant_id=TENANT)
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


def _scoped_key(store, key, tenant=TENANT):
    return store.binding(tenant, "farmer-1", key, "chat", {"question": "q"})


def _slot(size=0, tenant=TENANT):
    return [size, int(agent_stores._now() // 86400), RedisAdvisorRequestStore._tenant_tag(tenant)]


@pytest.fixture
def one_shard(monkeypatch):
    """Every key in one shard: two requests a tenant, five in all."""
    monkeypatch.setattr(agent_stores, "_ADVISOR_SHARDS", 1)
    monkeypatch.setattr(agent_stores, "_ADVISOR_SHARD_ENTRIES", 5)
    monkeypatch.setattr(agent_stores, "_ADVISOR_TENANT_ENTRIES", 2)
    redis = ReplayRedis()
    return redis, RedisAdvisorRequestStore(redis)


def _run(store, name, tenant=TENANT, *, settled=True, answer=None):
    key = _scoped_key(store, name, tenant)
    _, token = store.claim(*key, tenant)
    store.begin_effects(*key, token)
    store.complete(*key, token, answer or {"answer": name}, settlement_confirmed=settled)
    return key


@pytest.mark.parametrize("settled", [True, False])
def test_a_tenant_that_fills_its_share_leaves_the_others_theirs(one_shard, settled, caplog):
    """ADVISOR-REPLAY-LEDGER-LIFETIME-CAPACITY-01, with settled and with unconfirmed markers."""
    redis, store = one_shard
    phase = "completed" if settled else "effects"
    done = [_run(store, name, settled=settled) for name in ("first", "second")]
    assert {json.loads(redis.records[key])["phase"] for key, _ in done} == {phase}

    third = _scoped_key(store, "third")
    with pytest.raises(AdvisorReplayCapacityFull, match="tenant share"):
        store.claim(*third, TENANT)
    assert third[0] not in redis.records
    assert TENANT not in caplog.text and "tenant share full" in caplog.text

    assert store.claim(*_scoped_key(store, "first", OTHER_TENANT), OTHER_TENANT)[1]
    # What ran is answered from its record and never runs again, however full the share is.
    assert store.claim(*done[0], TENANT) == ({"answer": "first"}, None)
    redis.tick(agent_stores._ADVISOR_RESPONSE_TTL_S)
    with pytest.raises(AdvisorResponseNotRetained if settled else AdvisorRequestUnconfirmed):
        store.claim(*done[0], TENANT)


def test_the_shard_bounds_all_tenants_together(one_shard):
    _, store = one_shard
    tenants = [f"tenant-{number}" for number in range(3)]
    for tenant in tenants[:2]:
        for name in ("first", "second"):
            _run(store, name, tenant)
    _run(store, "first", tenants[2])
    with pytest.raises(AdvisorReplayCapacityFull, match="shard"):
        store.claim(*_scoped_key(store, "second", tenants[2]), tenants[2])


@pytest.mark.parametrize("settled", [True, False])
def test_a_slot_is_free_again_after_its_answer_expired_and_its_marker_stays(
    one_shard, monkeypatch, settled
):
    redis, store = one_shard
    now = agent_stores._now()
    monkeypatch.setattr(agent_stores, "_now", lambda: now)
    old = [_run(store, name, settled=settled) for name in ("first", "second")]
    fresh = _scoped_key(store, "third")

    now += agent_stores._ADVISOR_RESPONSE_TTL_S
    redis.tick(agent_stores._ADVISOR_RESPONSE_TTL_S)
    with pytest.raises(AdvisorReplayCapacityFull):
        store.claim(*fresh, TENANT)
    now += 86400
    assert store.claim(*fresh, TENANT)[1]
    assert json.loads(redis.records[store._admission_key(fresh[0])]) == {fresh[0]: _slot()}
    for key in old:
        assert redis.expiries[key[0]] is None
        with pytest.raises(AdvisorResponseNotRetained if settled else AdvisorRequestUnconfirmed):
            store.claim(*key, TENANT)


def test_a_released_request_takes_its_own_slot_again_in_a_full_share(one_shard):
    redis, store = one_shard
    _run(store, "first")
    again = _scoped_key(store, "second")
    _, token = store.claim(*again, TENANT)
    assert store.release(*again, token)
    redis.tick(0.001)
    assert store.claim(*again, TENANT)[1]


def test_a_tenant_retains_answers_within_its_own_bytes(one_shard, monkeypatch):
    redis, store = one_shard
    answer = {"answer": "x" * 100}
    size = len(json.dumps(answer).encode())
    monkeypatch.setattr(agent_stores, "_ADVISOR_TENANT_RESPONSE_BYTES", size)
    monkeypatch.setattr(agent_stores, "_ADVISOR_SHARD_RESPONSE_BYTES", 2 * size)
    kept = _run(store, "first", answer=answer)
    dropped = _run(store, "second", answer=answer)
    other = _run(store, "first", OTHER_TENANT, answer=answer)
    third = _run(store, "first", "third-tenant", answer=answer)
    assert store.claim(*kept, TENANT) == (answer, None)
    assert store.claim(*other, OTHER_TENANT) == (answer, None)
    for key, tenant in ((dropped, TENANT), (third, "third-tenant")):
        with pytest.raises(AdvisorResponseNotRetained):
            store.claim(*key, tenant)
    slots = json.loads(redis.records[store._admission_key(kept[0])])
    assert slots[kept[0]] == _slot(size) and slots[dropped[0]] == _slot()


def test_bytes_counted_for_an_answer_not_yet_stored_are_not_given_away(one_shard, monkeypatch):
    """A completion counts its bytes before it stores the answer; another must not take them."""
    redis, store = one_shard
    answer = {"answer": "x" * 100}
    size = len(json.dumps(answer).encode())
    monkeypatch.setattr(agent_stores, "_ADVISOR_TENANT_RESPONSE_BYTES", size)
    first, second = (_scoped_key(store, name) for name in ("first", "second"))
    tokens = [store.claim(*key, TENANT)[1] for key in (first, second)]
    for key, token in zip((first, second), tokens, strict=True):
        store.begin_effects(*key, token)
    account = store._account_response

    def another_completes_in_between(*args):
        retained = account(*args)
        monkeypatch.setattr(store, "_account_response", account)
        store.complete(*second, tokens[1], answer)
        return retained

    monkeypatch.setattr(store, "_account_response", another_completes_in_between)
    store.complete(*first, tokens[0], answer)
    assert store.claim(*first, TENANT) == (answer, None)
    with pytest.raises(AdvisorResponseNotRetained):
        store.claim(*second, TENANT)
    assert [name for name in redis.records if name.endswith(":response")] == [
        f"{first[0]}:response"
    ]


@pytest.mark.parametrize("days", [1, 29])
def test_bytes_of_a_retained_answer_stay_counted_on_later_days(one_shard, monkeypatch, days):
    """Given back while the answer is still stored, they would let the shared Redis fill."""
    _, store = one_shard
    now = agent_stores._now()
    monkeypatch.setattr(agent_stores, "_now", lambda: now)
    answer = {"answer": "x" * 100}
    monkeypatch.setattr(
        agent_stores, "_ADVISOR_TENANT_RESPONSE_BYTES", len(json.dumps(answer).encode())
    )
    kept = _run(store, "first", answer=answer)
    now += days * 86400
    later = _run(store, "second", answer=answer)
    assert store.claim(*kept, TENANT) == (answer, None)
    with pytest.raises(AdvisorResponseNotRetained):
        store.claim(*later, TENANT)


def test_bytes_of_a_completion_that_died_are_free_again_with_its_slot(one_shard, monkeypatch):
    _, store = one_shard
    now = agent_stores._now()
    monkeypatch.setattr(agent_stores, "_now", lambda: now)
    answer = {"answer": "x" * 100}
    size = len(json.dumps(answer).encode())
    monkeypatch.setattr(agent_stores, "_ADVISOR_TENANT_RESPONSE_BYTES", size)
    died = _scoped_key(store, "first")
    _, token = store.claim(*died, TENANT)
    store.begin_effects(*died, token)
    assert store._account_response(store._admission_key(died[0]), died[0], size)
    now += (agent_stores._ADVISOR_SLOT_DAYS + 1) * 86400
    later = _run(store, "second", answer=answer)
    assert store.claim(*later, TENANT) == (answer, None)
    with pytest.raises(AdvisorRequestUnconfirmed):
        store.claim(*died, TENANT)


def test_two_completions_never_count_over_each_other(one_shard):
    redis, store = one_shard
    first, second = (_scoped_key(store, name) for name in ("first", "second"))
    admission_key = store._admission_key(first[0])
    for key in (first, second):
        store.claim(*key, TENANT)
    redis.before_exec = lambda: store._account_response(admission_key, second[0], 7)
    assert store._account_response(admission_key, first[0], 5)
    assert json.loads(redis.records[admission_key]) == {first[0]: _slot(5), second[0]: _slot(7)}


def test_a_request_asked_again_on_a_later_day_is_dated_that_day(one_shard, monkeypatch):
    """With its first day, a running request would lose its slot before it completes."""
    redis, store = one_shard
    now = agent_stores._now()
    monkeypatch.setattr(agent_stores, "_now", lambda: now)
    key = _scoped_key(store, "first")
    store.claim(*key, TENANT)
    redis.tick(agent_stores._ADVISOR_RESERVATION_LEASE_S)
    now += 30 * 86400
    assert store.claim(*key, TENANT)[1]
    assert json.loads(redis.records[store._admission_key(key[0])]) == {key[0]: _slot()}


@pytest.mark.parametrize(
    "change",
    [
        lambda key, slot: [],
        lambda key, slot: {key: 5},
        lambda key, slot: {key: slot[:2]},
        lambda key, slot: {key: [True, *slot[1:]]},
        lambda key, slot: {key: [-1, *slot[1:]]},
        lambda key, slot: {key: [agent_stores._ADVISOR_RESPONSE_MAX_BYTES + 1, *slot[1:]]},
        lambda key, slot: {f"other:{key}": slot},
        lambda key, slot: {f"{key[:-1]}{n}": slot for n in range(6)},
        lambda key, slot: {f"{key[:-1]}{n}": [250 * 1024, *slot[1:]] for n in range(5)},
    ],
)
def test_a_damaged_list_of_slots_is_refused_and_never_replaced(one_shard, change):
    """Read as empty, it would give every tenant its share a second time."""
    redis, store = one_shard
    key = _scoped_key(store, "first")
    damaged = json.dumps(change(key[0], _slot()))
    redis.set(store._admission_key(key[0]), damaged)
    with pytest.raises(RuntimeError, match="invalid advisor request admission ledger"):
        store.claim(*key, TENANT)
    assert redis.records == {store._admission_key(key[0]): damaged}


def test_the_lists_of_the_former_version_neither_block_nor_change(one_shard):
    redis, store = one_shard
    former = f"{agent_stores._ADVISOR_REQUEST_KEY}admission:00"
    full = json.dumps({f"{agent_stores._ADVISOR_REQUEST_KEY}{n:064x}": 0 for n in range(128)})
    redis.set(former, full)
    assert store.claim(*_scoped_key(store, "first"), TENANT)[1]
    assert redis.records[former] == full


def test_a_request_is_never_counted_against_nobody(one_shard):
    redis, store = one_shard
    with pytest.raises(ValueError, match="against its tenant"):
        store.claim(*_scoped_key(store, "first"), "")
    assert not redis.records


def test_the_shares_keep_the_ledger_inside_the_shared_redis():
    """A quarter each: no tenant's share is the shard, and the retained answers stay 32 MiB."""
    shards = agent_stores._ADVISOR_SHARDS
    assert 256 % shards == 0  # the shard is read from two hex digits of the key
    assert 4 * agent_stores._ADVISOR_TENANT_ENTRIES == agent_stores._ADVISOR_SHARD_ENTRIES
    assert 4 * agent_stores._ADVISOR_TENANT_RESPONSE_BYTES == (
        agent_stores._ADVISOR_SHARD_RESPONSE_BYTES
    )
    assert shards * agent_stores._ADVISOR_SHARD_RESPONSE_BYTES == 32 * 1024 * 1024
    assert agent_stores._ADVISOR_RESPONSE_MAX_BYTES <= agent_stores._ADVISOR_TENANT_RESPONSE_BYTES


@pytest.mark.parametrize("transition", ["begin_effects", "release", "complete"])
def test_stale_generation_cannot_change_a_new_reservation(transition):
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "operation-1")
    _, prior_token = store.claim(key, digest, TENANT)
    successor = []

    def expire_and_reclaim():
        redis.tick(agent_stores._ADVISOR_RESERVATION_LEASE_S)
        _, next_token = store.claim(key, digest, TENANT)
        successor.append(next_token)

    redis.before_exec = expire_and_reclaim
    if transition == "release":
        assert not store.release(key, digest, prior_token)
    else:
        extra = ({"answer": "x"},) if transition == "complete" else ()
        with pytest.raises(AdvisorReservationLost):
            getattr(store, transition)(key, digest, prior_token, *extra)
    assert json.loads(redis.records[key])["token"] == successor[0]
    assert json.loads(redis.records[key])["phase"] == "reserved"
    assert f"{key}:response" not in redis.records
    store.begin_effects(key, digest, successor[0])


def test_admission_reclaims_only_expired_pre_effect_leases(monkeypatch):
    monkeypatch.setattr(agent_stores, "_ADVISOR_SHARDS", 1)
    monkeypatch.setattr(agent_stores, "_ADVISOR_SHARD_ENTRIES", 2)
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    committed = _scoped_key(store, "first")
    expired = _scoped_key(store, "second")
    fresh = _scoped_key(store, "third")
    _, token = store.claim(*committed, TENANT)
    store.begin_effects(*committed, token)
    store.claim(*expired, TENANT)
    with pytest.raises(AdvisorReplayCapacityFull):
        store.claim(*fresh, TENANT)
    assert fresh[0] not in redis.records

    redis.tick(agent_stores._ADVISOR_RESERVATION_LEASE_S)
    assert store.claim(*fresh, TENANT)[1]
    with pytest.raises(AdvisorRequestUnconfirmed):
        store.claim(*committed, TENANT)
    assert set(redis.request_records) == {committed[0], fresh[0]}


def test_response_budget_reclaims_cache_bytes_without_removing_markers(monkeypatch):
    monkeypatch.setattr(agent_stores, "_ADVISOR_SHARDS", 1)
    answer = {"answer": "x"}
    monkeypatch.setattr(
        agent_stores, "_ADVISOR_SHARD_RESPONSE_BYTES", len(json.dumps(answer).encode())
    )
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    first, dropped, later = (_scoped_key(store, name) for name in ("first", "second", "third"))
    for key in (first, dropped):
        _, token = store.claim(*key, TENANT)
        store.complete(*key, token, answer)
    assert store.claim(*first, TENANT) == (answer, None)
    with pytest.raises(AdvisorResponseNotRetained):
        store.claim(*dropped, TENANT)
    assert f"{dropped[0]}:response" not in redis.records

    redis.tick(agent_stores._ADVISOR_RESPONSE_TTL_S)
    _, token = store.claim(*later, TENANT)
    store.complete(*later, token, answer)
    assert store.claim(*later, TENANT) == (answer, None)
    with pytest.raises(AdvisorResponseNotRetained):
        store.claim(*first, TENANT)
    assert all(redis.expiries[key[0]] is None for key in (first, dropped, later))


def test_ambiguous_response_retention_never_releases_the_effects_marker():
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "operation-1")
    _, token = store.claim(key, digest, TENANT)
    store.begin_effects(key, digest, token)
    response = {"audit_event": {"status": "unconfirmed"}}
    store.complete(key, digest, token, response, settlement_confirmed=False)
    assert store.claim(key, digest, TENANT) == (response, None)
    redis.tick(agent_stores._ADVISOR_RESPONSE_TTL_S)
    assert json.loads(redis.records[key])["phase"] == "effects"
    assert redis.expiries[key] is None
    with pytest.raises(AdvisorRequestUnconfirmed):
        store.claim(key, digest, TENANT)
    with pytest.raises(AdvisorReservationLost):
        store.complete(key, digest, token, response)


@pytest.mark.parametrize("has_response", [False, True])
def test_older_completed_lease_is_preserved_when_read(has_response):
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "older-completion")
    redis.set(key, json.dumps({"digest": digest, "phase": "completed", "token": "old"}), "EX", 10)
    if has_response:
        redis.set(f"{key}:response", json.dumps({"answer": "x"}), "EX", 10)
        assert store.claim(key, digest, TENANT) == ({"answer": "x"}, None)
        assert redis.expiries[f"{key}:response"] == 10
    else:
        with pytest.raises(AdvisorRequestUnconfirmed):
            store.claim(key, digest, TENANT)
    assert redis.expiries[key] is None
    redis.tick(10)
    with pytest.raises(AdvisorRequestUnconfirmed):
        store.claim(key, digest, TENANT)


@pytest.mark.integration
def test_replay_transactions_restore_with_live_advisor_acl_after_aof_restart(tmp_path):
    binary = _live_binary()
    server = "sahool-redis-state"
    advisor_password = _password_for("REDIS_AI_AGRONOMIST_PASSWORD")
    response = {"audit_event": {"status": "unconfirmed"}}

    with _running_server(binary, server, tmp_path) as (port, admin):
        with _login(port, "sahool-ai-agronomist", advisor_password) as client:
            store = RedisAdvisorRequestStore(client)
            assert admin.dbsize() == 0
            assert store.aof_available()
            assert admin.dbsize() == 0
            key, digest = _scoped_key(store, "aof-replay-witness")
            _, token = store.claim(key, digest, TENANT)
            assert store.release(key, digest, token)
            _, replacement = store.claim(key, digest, TENANT)
            assert token != replacement
            store.begin_effects(key, digest, replacement)
            store.complete(key, digest, replacement, response, settlement_confirmed=False)
            assert admin.ttl(key) == -1
            assert admin.ttl(f"{key}:response") > 0

    with _running_server(binary, server, tmp_path) as (port, admin):
        with _login(port, "sahool-ai-agronomist", advisor_password) as client:
            store = RedisAdvisorRequestStore(client)
            assert store.claim(key, digest, TENANT) == (response, None)
            assert json.loads(admin.get(key))["phase"] == "effects"
            assert admin.ttl(key) == -1
            size = admin.dbsize()
            admin.config_set("appendonly", "no")
            assert not store.aof_available()
            assert admin.dbsize() == size


def _keyed_headers(number: int) -> dict[str, str]:
    return {**HEADERS, "Idempotency-Key": f"operation-{number}"}


@pytest.mark.parametrize(
    "first_effects_ack",
    [pytest.param(0, id="timeout"), pytest.param(OSError("connection lost"), id="disconnect")],
)
async def test_unconfirmed_first_effects_write_allows_immediate_retry(advisor, first_effects_ack):
    client, redis, audit, _ = advisor
    redis.wait_outcomes[2] = first_effects_ack

    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert first.status_code == 503
    assert first.json()["detail"] == "advisor_idempotency_store_unavailable"
    assert not audit
    ((key, record),) = redis.request_records.items()
    assert json.loads(record)["phase"] == "released"
    assert redis.expiries[key] == 0.001

    retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert retry.status_code == 200
    assert len(audit) == 1


def test_effects_transition_requires_aof_on_its_own_connection():
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "effect-disk-confirmation")
    _, token = store.claim(key, digest, TENANT)
    waits_before = len(redis.waits)
    redis.wait_outcomes[waits_before + 1] = 0

    # The fake accepts WAITAOF only on the same connection as each EXEC.
    with pytest.raises(AdvisorReservationLost, match="not confirmed on disk"):
        store.begin_effects(key, digest, token)

    assert len(redis.waits) == waits_before + 2
    assert json.loads(redis.records[key])["phase"] == "reserved"
    assert redis.expiries[key] == agent_stores._ADVISOR_RESERVATION_LEASE_S
    store.begin_effects(key, digest, token)
    assert json.loads(redis.records[key])["phase"] == "effects"
    assert redis.expiries[key] is None


def test_later_failed_begin_never_restores_a_confirmed_effects_lease():
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "confirmed-effects")
    _, token = store.claim(key, digest, TENANT)
    store.begin_effects(key, digest, token)

    redis.wait_outcomes[len(redis.waits) + 1] = 0
    with pytest.raises(AdvisorReservationLost, match="not confirmed on disk"):
        store.begin_effects(key, digest, token)

    assert json.loads(redis.records[key])["phase"] == "effects"
    assert redis.expiries[key] is None
    assert not store.release(key, digest, token)


@pytest.mark.parametrize("confirm_before_restore", [True, False])
def test_failed_first_begin_cannot_undo_a_concurrent_confirmed_effects_transition(
    confirm_before_restore,
):
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "concurrent-effects")
    _, token = store.claim(key, digest, TENANT)
    confirmed = []

    def confirm_another_begin():
        store.begin_effects(key, digest, token)
        confirmed.append(redis.records[key])

    def fail_first_ack():
        if confirm_before_restore:
            confirm_another_begin()
        else:
            redis.before_exec = confirm_another_begin
        return 0

    redis.wait_outcomes[len(redis.waits) + 1] = fail_first_ack
    with pytest.raises(AdvisorReservationLost, match="not confirmed on disk"):
        store.begin_effects(key, digest, token)

    assert confirmed == [redis.records[key]]
    assert json.loads(redis.records[key])["phase"] == "effects"
    assert redis.expiries[key] is None
    assert not store.release(key, digest, token)


@pytest.mark.parametrize("settled", [True, False])
def test_contended_completion_writes_neither_the_reply_nor_its_marker(settled):
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "atomic-completion")
    _, token = store.claim(key, digest, TENANT)
    store.begin_effects(key, digest, token)
    before = redis.records[key]
    response_key = f"{key}:response"
    response = {"answer": "x"}

    def change_watched_version():
        assert redis.records[key] == before and response_key not in redis.records
        redis.set(key, before)  # Change the watched version on every attempted commit.
        redis.before_exec = change_watched_version

    redis.before_exec = change_watched_version
    with pytest.raises(RuntimeError, match="completion contended"):
        store.complete(key, digest, token, response, settlement_confirmed=settled)
    assert redis.records[key] == before and redis.expiries[key] is None
    assert response_key not in redis.records

    redis.before_exec = None
    store.complete(key, digest, token, response, settlement_confirmed=settled)
    assert json.loads(redis.records[key])["phase"] == ("completed" if settled else "effects")
    assert redis.expiries[key] is None
    assert json.loads(redis.records[response_key]) == response
    assert redis.expiries[response_key] == agent_stores._ADVISOR_RESPONSE_TTL_S


def test_every_ledger_transaction_holds_exactly_one_write(monkeypatch):
    """A Redis with its default user disabled drops a wrapped MULTI/EXEC at AOF load.

    Measured on redis-server 7.0.15 and 7.4.11: a transaction with one write survives a
    restart, because it is not wrapped in the append-only file; one with two is lost.
    """
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    answer = {"answer": "x"}

    settled = _scoped_key(store, "one-write-settled")
    _, token = store.claim(*settled, TENANT)
    assert store.release(*settled, token)
    _, token = store.claim(*settled, TENANT)
    store.begin_effects(*settled, token)
    store.complete(*settled, token, answer)
    assert store.claim(*settled, TENANT) == (answer, None)

    unsettled = _scoped_key(store, "one-write-unsettled")
    _, token = store.claim(*unsettled, TENANT)
    store.begin_effects(*unsettled, token)
    store.complete(*unsettled, token, answer, settlement_confirmed=False)

    not_retained = _scoped_key(store, "one-write-not-retained")
    _, token = store.claim(*not_retained, TENANT)
    monkeypatch.setattr(agent_stores, "_ADVISOR_RESPONSE_MAX_BYTES", 1)
    store.complete(*not_retained, token, answer)
    monkeypatch.undo()

    unconfirmed = _scoped_key(store, "one-write-restored-lease")
    _, token = store.claim(*unconfirmed, TENANT)
    redis.wait_outcomes[len(redis.waits) + 1] = 0
    with pytest.raises(AdvisorReservationLost):
        store.begin_effects(*unconfirmed, token)

    older = _scoped_key(store, "one-write-older-completion")
    redis.set(older[0], json.dumps({"digest": older[1], "phase": "completed", "token": "t"}))
    redis.set(f"{older[0]}:response", json.dumps(answer), "EX", 60)
    assert store.claim(*older, TENANT) == (answer, None)

    assert len(redis.transaction_sizes) > 15
    assert set(redis.transaction_sizes) == {1}


def test_a_lease_is_written_before_its_admission_slot(monkeypatch):
    """No slot may stand for a record that was never written."""
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "lease-before-slot")
    admission_key = store._admission_key(key)
    seen = []
    take_slot = store._take_slot

    def lease_is_already_there(*args):
        lease = json.loads(redis.records[key])["phase"]
        seen.append((lease, admission_key in redis.records, len(redis.waits)))
        return take_slot(*args)

    monkeypatch.setattr(store, "_take_slot", lease_is_already_there)
    _, token = store.claim(key, digest, TENANT)
    # The one disk wait of a claim comes after the slot, so it covers the lease too.
    assert token and seen == [("reserved", False, 0)]
    assert json.loads(redis.records[admission_key]) == {key: _slot()}
    assert len(redis.waits) == 1


def test_a_claim_returns_only_after_its_slot_is_on_disk():
    """A host failure must not keep a confirmed lease and lose its slot."""
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "slot-not-on-disk")
    redis.wait_outcomes[1] = 0
    with pytest.raises(RuntimeError, match="not confirmed on disk"):
        store.claim(key, digest, TENANT)
    # Neither write is known to be on disk, so the lease refuses the key until it expires.
    assert json.loads(redis.records[key])["phase"] == "reserved"
    assert len(redis.waits) == 1
    with pytest.raises(AdvisorRequestUnconfirmed):
        store.claim(key, digest, TENANT)

    redis.tick(agent_stores._ADVISOR_RESERVATION_LEASE_S)
    _, token = store.claim(key, digest, TENANT)
    assert token and json.loads(redis.records[store._admission_key(key)]) == {key: _slot()}


def test_a_completion_without_an_admission_slot_changes_nothing():
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "completion-without-slot")
    _, token = store.claim(key, digest, TENANT)
    store.begin_effects(key, digest, token)
    before = redis.records[key]
    del redis.records[store._admission_key(key)]

    with pytest.raises(RuntimeError, match="admission is missing"):
        store.complete(key, digest, token, {"answer": "x"})
    assert redis.records[key] == before and redis.expiries[key] is None
    assert f"{key}:response" not in redis.records
    assert store._admission_key(key) not in redis.records
    with pytest.raises(AdvisorRequestUnconfirmed):
        store.claim(key, digest, TENANT)


def test_a_stale_holder_cannot_count_response_bytes():
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "stale-holder-bytes")
    _, stale = store.claim(key, digest, TENANT)
    assert store.release(key, digest, stale)
    redis.tick(0.001)
    _, token = store.claim(key, digest, TENANT)
    store.begin_effects(key, digest, token)
    before = redis.records[key]

    with pytest.raises(AdvisorReservationLost):
        store.complete(key, digest, stale, {"answer": "x"})
    assert json.loads(redis.records[store._admission_key(key)]) == {key: _slot()}
    assert redis.records[key] == before and f"{key}:response" not in redis.records


@pytest.mark.parametrize(
    "failure", [AdvisorReplayCapacityFull("shard full"), OSError("connection lost")]
)
def test_a_lease_that_gets_no_slot_is_released_at_once(monkeypatch, failure):
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "lease-without-slot")

    def no_slot(*_):
        raise failure

    monkeypatch.setattr(store, "_take_slot", no_slot)
    with pytest.raises(type(failure)):
        store.claim(key, digest, TENANT)
    assert json.loads(redis.records[key])["phase"] == "released"
    assert redis.expiries[key] == 0.001
    assert store._admission_key(key) not in redis.records

    monkeypatch.undo()
    redis.tick(0.001)
    assert store.claim(key, digest, TENANT)[1]


def test_a_contended_admission_shard_frees_the_lease_and_reports_the_key_in_flight():
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "contended-slot")
    admission_key = store._admission_key(key)

    def another_claim_takes_a_slot_first():
        redis.revisions[admission_key] = redis.revisions.get(admission_key, 0) + 1
        redis.before_exec = another_claim_takes_a_slot_first

    redis.before_exec = another_claim_takes_a_slot_first
    with pytest.raises(AdvisorRequestUnconfirmed):
        store.claim(key, digest, TENANT)
    redis.before_exec = None
    assert json.loads(redis.records[key])["phase"] == "released"
    assert admission_key not in redis.records

    redis.tick(0.001)
    assert store.claim(key, digest, TENANT)[1]


def test_a_lease_left_without_a_slot_expires_by_itself(monkeypatch):
    """The process stops between the two transactions: only an expiring lease is left."""
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "stopped-after-lease")

    def stops(*_):
        raise SystemExit

    monkeypatch.setattr(store, "_take_slot", stops)
    monkeypatch.setattr(store, "release", stops)
    with pytest.raises(SystemExit):
        store.claim(key, digest, TENANT)
    assert json.loads(redis.records[key])["phase"] == "reserved"
    assert redis.expiries[key] == agent_stores._ADVISOR_RESERVATION_LEASE_S

    monkeypatch.undo()
    with pytest.raises(AdvisorRequestUnconfirmed):
        store.claim(key, digest, TENANT)
    redis.tick(agent_stores._ADVISOR_RESERVATION_LEASE_S)
    assert store.claim(key, digest, TENANT)[1]


@pytest.mark.parametrize("began_effects", [True, False])
def test_a_completion_stopped_before_its_marker_never_runs_the_request_again(
    monkeypatch, began_effects
):
    """The reply is stored first, under the holder's generation; the marker follows."""
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "stopped-before-marker")
    answer = {"answer": "x"}
    _, token = store.claim(key, digest, TENANT)
    if began_effects:
        store.begin_effects(key, digest, token)
    write_held = store._write_held

    def stops_before_the_marker(*args, **kwargs):
        if args[3][1] == key:
            raise OSError("connection lost")
        return write_held(*args, **kwargs)

    monkeypatch.setattr(store, "_write_held", stops_before_the_marker)
    with pytest.raises(OSError):
        store.complete(key, digest, token, answer)
    monkeypatch.undo()

    assert json.loads(redis.records[f"{key}:response"]) == answer
    assert json.loads(redis.records[key])["token"] == token
    # The stored reply answers the retry, and the same holder can still finish.
    assert store.claim(key, digest, TENANT) == (answer, None)
    if began_effects:
        assert redis.expiries[key] is None
    else:
        # Nothing reached an owner. After the lease the reply alone refuses a rerun
        # while it lasts, and the key is new once it is gone.
        redis.tick(agent_stores._ADVISOR_RESERVATION_LEASE_S)
        with pytest.raises(AdvisorRequestUnconfirmed):
            store.claim(key, digest, TENANT)
        redis.tick(agent_stores._ADVISOR_RESPONSE_TTL_S)
        assert store.claim(key, digest, TENANT)[1]


def test_a_completion_stopped_before_its_reply_keeps_the_marker_and_the_holder(monkeypatch):
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "stopped-before-reply")
    answer = {"answer": "x"}
    _, token = store.claim(key, digest, TENANT)
    store.begin_effects(key, digest, token)
    before = redis.records[key]

    def stops(*_, **__):
        raise OSError("connection lost")

    monkeypatch.setattr(store, "_write_held", stops)
    with pytest.raises(OSError):
        store.complete(key, digest, token, answer)
    monkeypatch.undo()

    # The reply's bytes are counted, nothing else changed, and no reply is served.
    assert redis.records[key] == before and redis.expiries[key] is None
    assert f"{key}:response" not in redis.records
    assert json.loads(redis.records[store._admission_key(key)])[key] == _slot(
        len(json.dumps(answer))
    )
    with pytest.raises(AdvisorRequestUnconfirmed):
        store.claim(key, digest, TENANT)
    store.complete(key, digest, token, answer)
    assert store.claim(key, digest, TENANT) == (answer, None)


def test_a_reply_that_appears_during_a_completion_is_not_overwritten(monkeypatch):
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "reply-appears-midway")
    _, token = store.claim(key, digest, TENANT)
    store.begin_effects(key, digest, token)
    before = redis.records[key]
    earlier = json.dumps({"answer": "earlier"})
    account = store._account_response

    def a_reply_appears(*args):
        retained = account(*args)
        redis.set(f"{key}:response", earlier, "EX", 60)
        return retained

    monkeypatch.setattr(store, "_account_response", a_reply_appears)
    with pytest.raises(RuntimeError, match="not confirmed"):
        store.complete(key, digest, token, {"answer": "x"})
    assert redis.records[f"{key}:response"] == earlier
    assert redis.expiries[f"{key}:response"] == 60
    assert redis.records[key] == before and redis.expiries[key] is None


def test_only_the_marker_of_a_completion_waits_for_the_disk():
    """The reply is written before the marker on one ordered log, so one wait covers both."""
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "one-wait-per-completion")
    _, token = store.claim(key, digest, TENANT)
    store.begin_effects(key, digest, token)
    waits, writes = len(redis.waits), len(redis.transaction_sizes)
    store.complete(key, digest, token, {"answer": "x"})
    assert len(redis.transaction_sizes) == writes + 3  # bytes, reply, marker
    assert len(redis.waits) == waits + 1


def test_preexisting_response_does_not_change_the_current_effects_record():
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis)
    key, digest = _scoped_key(store, "existing-reply")
    _, token = store.claim(key, digest, TENANT)
    store.begin_effects(key, digest, token)
    before = redis.records[key]
    earlier = json.dumps({"answer": "earlier"})
    redis.set(f"{key}:response", earlier, "EX", 60)

    with pytest.raises(RuntimeError, match="response already exists"):
        store.complete(key, digest, token, {"answer": "x"})

    assert redis.records[key] == before and redis.expiries[key] is None
    assert redis.records[f"{key}:response"] == earlier
    assert redis.expiries[f"{key}:response"] == 60


async def test_unconfirmed_advice_reply_replays_without_releasing_its_marker(monkeypatch, advisor):
    client, redis, _, _ = advisor
    runs = []

    async def advice_event_unconfirmed(request, *, before_owner_write, **_):
        before_owner_write()
        runs.append(request.field_id)
        return {"answer_ar": "ok", "audit_event": {"status": "unconfirmed", "http_status": 504}}

    monkeypatch.setattr(main, "_build_evidence_response_runtime", advice_event_unconfirmed)
    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    replay = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert first.status_code == replay.status_code == 200
    assert replay.json() == first.json()

    (key,) = [member for member in redis.request_records if not member.endswith(":response")]
    assert redis.expiries[f"{key}:response"] == agent_stores._ADVISOR_RESPONSE_TTL_S
    redis.tick(agent_stores._ADVISOR_RESPONSE_TTL_S)
    expired = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert expired.status_code == 409
    assert expired.json()["detail"] == "advisor_request_in_progress_or_unconfirmed"
    assert json.loads(redis.records[key])["phase"] == "effects"
    assert redis.expiries[key] is None
    assert runs == [FIELD]


@pytest.mark.parametrize(
    ("failure", "phase"),
    [(OSError, "effects"), (agent_stores.ApprovalExistsError, "completed")],
)
async def test_intercepted_approval_errors_store_the_observed_outcome(
    monkeypatch, advisor, failure, phase
):
    client, redis, _, _ = advisor

    def save(_record):
        raise failure("fixture approval receipt")

    async def tolerates_approval_error(request, *, save_pending_approval, **_):
        try:
            save_pending_approval({"id": "apr_1", "tenant_id": TENANT})
        except failure:
            return {"pending_approvals": []}
        pytest.fail("the approval save did not raise")

    monkeypatch.setattr(main, "_save_pending_approval", save)
    monkeypatch.setattr(main, "_build_evidence_response_runtime", tolerates_approval_error)
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    (key,) = [member for member in redis.request_records if not member.endswith(":response")]
    assert json.loads(redis.records[key])["phase"] == phase
    assert redis.expiries[key] is None


async def test_full_shard_refuses_new_keys_and_keeps_replays_available(monkeypatch, advisor):
    client, redis, audit, _ = advisor
    monkeypatch.setattr(agent_stores, "_ADVISOR_SHARDS", 1)
    monkeypatch.setattr(agent_stores, "_ADVISOR_SHARD_ENTRIES", 2)
    for number in (1, 2):
        first = await client.post("/v1/chat", headers=_keyed_headers(number), json=REQUEST)
        assert first.status_code == 200
    refused = await client.post("/v1/chat", headers=_keyed_headers(3), json=REQUEST)
    assert refused.status_code == 503
    assert refused.json()["detail"] == "advisor_idempotency_capacity_exhausted"
    replay = await client.post("/v1/chat", headers=_keyed_headers(1), json=REQUEST)
    assert replay.status_code == 200 and len(audit) == 2

    redis.tick(agent_stores._ADVISOR_RESPONSE_TTL_S)
    still_full = await client.post("/v1/chat", headers=_keyed_headers(3), json=REQUEST)
    assert still_full.status_code == 503 and len(audit) == 2
    unkeyed = await client.post("/v1/chat", headers={"X-Tenant-Id": TENANT}, json=REQUEST)
    assert unkeyed.status_code == 200 and len(audit) == 3


async def test_shard_byte_quota_returns_each_answer_once(monkeypatch, advisor):
    client, redis, audit, _ = advisor
    monkeypatch.setattr(agent_stores, "_ADVISOR_SHARDS", 1)
    monkeypatch.setattr(agent_stores, "_ADVISOR_SHARD_RESPONSE_BYTES", 1000)

    async def answer(request, *, save_agent_tool_audit, **_):
        save_agent_tool_audit({"field_id": request.field_id})
        return {"answer_ar": "a" * 600}

    monkeypatch.setattr(main, "_build_evidence_response_runtime", answer)
    first = await client.post("/v1/chat", headers=_keyed_headers(1), json=REQUEST)
    second = await client.post("/v1/chat", headers=_keyed_headers(2), json=REQUEST)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    retained = sum(
        len(value.encode())
        for key, value in redis.request_records.items()
        if key.endswith(":response")
    )
    assert 600 < retained <= 1000
    assert (
        await client.post("/v1/chat", headers=_keyed_headers(1), json=REQUEST)
    ).status_code == 200
    dropped = await client.post("/v1/chat", headers=_keyed_headers(2), json=REQUEST)
    assert dropped.status_code == 409
    assert dropped.json()["detail"] == "advisor_response_not_retained"
    assert len(audit) == 2


@pytest.mark.parametrize("current", ["unchanged", "missing", "changed", "revoked", "altered"])
async def test_cached_soil_answer_requires_current_owner_evidence(advisor, monkeypatch, current):
    from shared.contracts.soil.reclamation_evidence import _digest

    client, _, audit, _ = advisor
    real_client = httpx.AsyncClient
    authorization = "Bearer " + make_token(user_id="farmer-1", role="farmer", tenant_id=TENANT)
    headers = {**HEADERS, "Authorization": authorization}
    block = {
        "source": "soil-service",
        "tenant_id": TENANT,
        "field_id": FIELD,
        "geometry_hash": "e" * 64,
        "execution_authorized": False,
        "local_compliance_evaluated": False,
        "input_quality": "caller_supplied_unverified",
        "gypsum": {"gypsum_t_per_ha": 15.668},
    }
    block["evidence_digest"] = _digest(block)
    if current == "altered":  # the stored figure is no longer the one the digest was made of
        block["gypsum"] = {"gypsum_t_per_ha": 1.5}
    checks = []

    async def execute(request, *, save_agent_tool_audit, **_):
        save_agent_tool_audit({"field_id": request.field_id, "outcome": "called"})
        return {"reclamation_evidence": block, "answer_ar": "تقدير الجبس 15.668 طن/هكتار"}

    def owner(request):
        assert request.headers["Authorization"] == authorization
        assert request.headers["X-User-Id"] == "farmer-1"
        assert request.url.params["replay_authorization"] == "true"
        assert request.url.params["engine_proposals"] == "true"
        receipt = {
            "status": "authorized",
            "tenant_id": TENANT,
            "field_id": FIELD,
            "user_id": "farmer-1",
        }
        if request.url.params.get("reclamation_replay") == "true":
            checks.append(current)
            if current == "revoked":
                return httpx.Response(409)
            if current != "missing":
                receipt["reclamation_digest"] = (
                    block["evidence_digest"] if current == "unchanged" else "0" * 64
                )
        return httpx.Response(200, json=receipt)

    monkeypatch.setattr(main, "_build_evidence_response_runtime", execute)
    monkeypatch.setattr(
        advisor_request, "authorize_advisor_replay", runtime.authorize_advisor_replay
    )
    monkeypatch.setattr(runtime, "AGENT_TOKEN", "test-service-token")
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", "a" * 32)
    monkeypatch.setattr(
        runtime.httpx, "AsyncClient", lambda: real_client(transport=httpx.MockTransport(owner))
    )
    first = await client.post("/v1/chat", headers=headers, json=REQUEST)
    assert first.status_code == 200 and "15.668" in first.text and not checks
    second = await client.post("/v1/chat", headers=headers, json=REQUEST)
    if current == "unchanged":
        assert second.status_code == 200 and second.json() == first.json()
    else:
        assert second.status_code == 409
        assert "15.668" not in second.text and "reclamation_evidence" not in second.text
    # An altered block is refused before its digest is shown to the owner, who would accept it.
    assert len(audit) == 1 and checks == ([] if current == "altered" else [current])


async def test_specialist_data_is_not_a_replayable_advisor_receipt(monkeypatch, advisor):
    client, redis, audit, _ = advisor

    async def reviewed(*args, save_agent_tool_audit, **kwargs):
        save_agent_tool_audit({"field_id": FIELD})
        return {
            "field_id": FIELD,
            "text": "field summary",
            "engine_proposals": {
                "enabled": True,
                "verified_specialty": "irrigation",
                "proposals": [{"source": "sensitive-schedule"}],
            },
        }

    monkeypatch.setattr(main, "_build_evidence_response_runtime", reviewed)
    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert "sensitive-schedule" in first.text
    assert "sensitive-schedule" not in str(redis.records)
    replay = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert replay.json() == {"field_id": FIELD, "text": "field summary"}
    assert len(audit) == 1
    assert advisor_request._without_specialist_records(first.json()) == replay.json()


@pytest.mark.parametrize(
    ("route", "question"),
    [
        ("chat", "وَمَاذَا عَنِ الثَّانِيَةِ؟"),
        ("explain", "قارن بالصورة الثانية"),
        ("query", "والصورة السابقة؟"),
        ("recommend", "How about the other one?"),
        ("chat", "Compare with the previous image."),
    ],
)
@pytest.mark.parametrize("keyed", [False, True])
async def test_ambiguous_imagery_needs_a_day_before_any_work(advisor, route, question, keyed):
    client, redis, audit, checks = advisor
    headers = HEADERS if keyed else {"X-Tenant-Id": TENANT}
    body = {**REQUEST, "question": question}
    path = f"/v1/{route}"
    denied = await client.post(path, headers=headers, json={**body, "tenant_id": OTHER_TENANT})
    assert denied.status_code == 403
    response = await client.post(path, headers=headers, json=body)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "imagery_date_required"
    invalid = await client.post(
        path, headers=headers, json={**body, "selected_imagery_date": "2025-02-29"}
    )
    assert invalid.status_code == 422
    assert not redis.records and not audit and not checks
    corrected = await client.post(
        path, headers=headers, json={**body, "selected_imagery_date": "2024-02-29"}
    )
    assert corrected.status_code == 200
    assert len(audit) == 1


@pytest.mark.parametrize(
    "question",
    [
        "متى الجرعة الثانية؟",
        "وماذا عن الرية الثانية؟",
        "What about the second crop?",
        "ما وضع صور الحقل؟",
    ],
)
async def test_named_subject_does_not_require_imagery(advisor, question):
    client, _, audit, _ = advisor
    response = await client.post(
        "/v1/chat", headers=HEADERS, json={**REQUEST, "question": question}
    )
    assert response.status_code == 200
    assert len(audit) == 1
