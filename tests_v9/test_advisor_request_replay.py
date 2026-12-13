"""Exercise duplicate advisory requests at the HTTP entry points."""

from __future__ import annotations

import asyncio
import contextlib
import json
from threading import RLock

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
    """Model the Redis commands the request ledger uses, with Redis's own semantics.

    - ``SET`` honours NX, XX, EX, PX and KEEPTTL; a ``SET`` without an expiry clears it.
    - A transactional pipeline runs commands at once after ``watch``, queues them after
      ``multi``, and ``execute`` raises redis-py's ``WatchError`` if a watched key was
      written, or expired, since ``watch``.
    - ``RPUSH``, ``LRANGE`` and ``LTRIM`` work on lists, with Redis's negative indexes.
    - ``WAITAOF`` records the wait and answers with ``fsyncs``. ``wait_outcomes`` maps the
      number of one wait to its own answer, or to an exception to raise.
    - ``on_watched_get`` runs once, right after the first GET under WATCH: a deterministic
      way to land another client's write between a transaction's read and its EXEC.
    """

    def __init__(self):
        self.records = {}
        self.lists = {}
        self.expiries = {}  # key -> seconds left; None means the key never expires
        self.versions = {}
        self.waits = []
        self.fsyncs = 1
        self.wait_outcomes = {}
        self.now = 1_800_000_000.0
        self.on_watched_get = None
        self.lock = RLock()

    def time(self):
        return self.now

    def pipeline(self, *, transaction):
        return ReplayPipeline(self, transaction)

    def tick(self, seconds):
        """Let time pass: keys whose expiry ran out are gone, as on a real server."""
        with self.lock:
            self.now += seconds
            for key, left in list(self.expiries.items()):
                if left is None:
                    continue
                if left <= seconds:
                    self.records.pop(key, None)
                    self.expiries.pop(key, None)
                    self.versions[key] = self.versions.get(key, 0) + 1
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
            self.versions[key] = self.versions.get(key, 0) + 1
            if not keepttl:
                self.expiries[key] = px / 1000 if px is not None else ex
            return True

    def rpush(self, key, *values):
        with self.lock:
            self.lists.setdefault(key, []).extend(str(value).encode() for value in values)
            return len(self.lists[key])

    def _slice(self, key, start, end):
        items = self.lists.get(key, [])
        low = max(start + len(items) if start < 0 else start, 0)
        high = end + len(items) if end < 0 else end
        return items[low : high + 1] if high >= 0 and start + len(items) >= 0 else []

    def lrange(self, key, start, end):
        with self.lock:
            return list(self._slice(key, start, end))

    def ltrim(self, key, start, end):
        with self.lock:
            items = self.lists.get(key, [])
            low = max(start + len(items) if start < 0 else start, 0)
            high = end + len(items) if end < 0 else end
            self.lists[key] = items[low : high + 1] if high >= 0 else []
            return True

    def execute_command(self, *command):
        assert command == ("WAITAOF", 1, 0, 2000)
        self.waits.append(command)
        outcome = self.wait_outcomes.pop(len(self.waits), self.fsyncs)
        if isinstance(outcome, Exception):
            raise outcome
        return [outcome, 0]


class ReplayPipeline:
    def __init__(self, redis, transaction):
        self.redis = redis
        self.transaction = transaction
        self.commands = []
        self.watched = {}
        self.queued = False
        self.hook_fired = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.watched = {}

    def watch(self, *keys):
        assert self.transaction and not self.queued
        for key in keys:
            self.watched[key] = self.redis.versions.get(key, 0)

    def unwatch(self):
        self.watched = {}

    def multi(self):
        assert self.transaction and not self.queued
        self.queued = True

    def get(self, key):
        assert self.transaction and self.watched and not self.queued
        value = self.redis.get(key)
        if not self.hook_fired:
            self.hook_fired = True
            hook, self.redis.on_watched_get = self.redis.on_watched_get, None
            if hook is not None:
                hook()
        return value

    def set(self, *args, **kwargs):
        assert self.queued or not self.transaction
        self.commands.append((self.redis.set, args, kwargs))

    def rpush(self, *args):
        assert not self.transaction
        self.commands.append((self.redis.rpush, args, {}))

    def lrange(self, *args):
        assert not self.transaction
        self.commands.append((self.redis.lrange, args, {}))

    def execute_command(self, *args):
        assert not self.transaction, "WAITAOF does not wait inside MULTI"
        self.commands.append((self.redis.execute_command, args, {}))

    def execute(self):
        with self.redis.lock:
            for key, version in self.watched.items():
                if self.redis.versions.get(key, 0) != version:
                    self.watched = {}
                    raise agent_stores._watch_error_types()[0]("watched key changed")
            self.watched = {}
            return [command(*args, **kwargs) for command, args, kwargs in self.commands]


def reservations(redis):
    """The ledger's per-request keys, without the fsync marker."""
    marker = agent_stores._ADVISOR_AOF_SYNC_KEY
    return {key: value for key, value in redis.records.items() if key != marker}


def expiries(redis):
    return {redis.expiries[key] for key in reservations(redis)}


def budget(redis):
    """What the ledger's three budget lists currently count."""
    return {
        "records": len(redis.lists.get(agent_stores._ADVISOR_ADMITTED_KEY, [])),
        "bytes": len(redis.lists.get(agent_stores._ADVISOR_RETAINED_KEY, []))
        * agent_stores._ADVISOR_LEDGER_BYTE_UNIT,
        "unsettled": len(redis.lists.get(agent_stores._ADVISOR_UNSETTLED_KEY, [])),
    }


@pytest.fixture
async def advisor(monkeypatch):
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis, clock=redis.time)
    monkeypatch.setattr(main, "_ADVISOR_REQUEST_STORE", store)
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
    # First request: the claim, the effects phase, the stored response.
    # The replay confirms the stored response once more. The conflict writes nothing.
    assert len(redis.waits) == 4
    # A completed request leaves one key: the record, with its response inside it. It
    # expires with the retention period.
    ((_, record),) = reservations(redis).items()
    assert json.loads(record)["phase"] == "completed"
    assert json.loads(record)["response"] == first.json()
    assert expiries(redis) == {30 * 24 * 3600}
    assert budget(redis)["records"] == 1 and budget(redis)["unsettled"] == 0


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


async def test_a_missing_response_or_record_alone_cannot_reopen_an_unsettled_request(
    monkeypatch, advisor
):
    """An unsettled request keeps its response beside the record; neither one alone reopens it."""
    client, redis, audit, _ = advisor

    async def unconfirmed_event(request, *, save_agent_tool_audit, **_):
        save_agent_tool_audit({"field_id": request.field_id})
        return {"answer_ar": "x", "audit_event": {"status": "unconfirmed"}}

    monkeypatch.setattr(main, "_build_evidence_response_runtime", unconfirmed_event)
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    (response_key,) = [key for key in reservations(redis) if key.endswith(":response")]
    (record_key,) = [key for key in reservations(redis) if not key.endswith(":response")]
    assert json.loads(redis.records[record_key])["phase"] == "effects"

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
    assert not reservations(redis)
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
    assert expiries(redis) == {0.001}
    redis.tick(0.001)
    assert not reservations(redis)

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
    ((record_key, record),) = reservations(redis).items()
    assert json.loads(record)["phase"] == "effects"
    assert redis.expiries[record_key] is None
    assert budget(redis)["unsettled"] == 1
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
    assert expiries(redis) == {agent_stores._ADVISOR_RESERVATION_LEASE_S}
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
    assert not audit and not reservations(redis)


@pytest.mark.parametrize("outcome", [0, OSError("connection lost during WAITAOF")])
async def test_an_effects_record_that_is_not_confirmed_gets_its_lease_back(advisor, outcome):
    """A slow fsync at the effects phase must not hold the key forever with nothing written."""
    client, redis, audit, _ = advisor
    # Wait 1 confirms the claim. Wait 2 follows the move to the effects phase.
    redis.wait_outcomes[2] = outcome
    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert first.status_code == 503
    assert first.json()["detail"] == "advisor_idempotency_store_unavailable"
    assert not audit
    # The record is back in its reserved phase and released: it lasts one millisecond.
    ((record_key, record),) = reservations(redis).items()
    assert json.loads(record)["phase"] == "released"
    assert redis.expiries[record_key] == 0.001
    assert budget(redis)["unsettled"] == 0
    redis.tick(0.001)
    assert not reservations(redis)

    retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert retry.status_code == 200
    assert len(audit) == 1


async def test_a_swallowed_gate_refusal_is_checked_again_before_the_advice_event(
    monkeypatch, advisor
):
    """The tool loop swallows a failed audit save; the gate still stands before the next write."""
    client, redis, audit, _ = advisor
    redis.wait_outcomes[2] = 0  # the first effects confirmation times out

    async def swallows_the_audit_failure(
        request, *, save_agent_tool_audit, before_owner_write, **_
    ):
        with contextlib.suppress(Exception):
            save_agent_tool_audit({"field_id": request.field_id})
        before_owner_write()  # what the runtime calls before the platform's advice event
        return {"answer_ar": "x"}

    monkeypatch.setattr(main, "_build_evidence_response_runtime", swallows_the_audit_failure)
    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert first.status_code == 200
    # The refused save wrote nothing; the second gate call confirmed the effects phase.
    assert not audit
    ((_, record),) = reservations(redis).items()
    assert json.loads(record)["phase"] == "completed"
    assert budget(redis)["unsettled"] == 0


def test_a_lease_that_cannot_be_restored_leaves_a_trace(caplog):
    redis, store, key, digest, token = _claimed_store()
    redis.wait_outcomes[len(redis.waits) + 1] = 0
    move = store._move

    def restore_fails(*args, **kwargs):
        if args[4] == "reserved":
            raise OSError("connection lost")
        return move(*args, **kwargs)

    store._move = restore_fails
    with (
        caplog.at_level("WARNING", logger="ai_agronomist.agent_stores"),
        pytest.raises(AdvisorReservationLost, match="not confirmed on disk"),
    ):
        store.begin_effects(key, digest, token)
    assert key[-12:] in caplog.text and "lease was not restored" in caplog.text
    # The declared residue: no owner-side write happened, and the record has no expiry.
    assert json.loads(redis.records[key])["phase"] == "effects"
    assert redis.expiries[key] is None


def test_an_unconfirmed_effects_record_keeps_an_expiry_even_if_it_is_not_released():
    redis, store, key, digest, token = _claimed_store()
    redis.wait_outcomes[len(redis.waits) + 1] = 0
    with pytest.raises(AdvisorReservationLost, match="not confirmed on disk"):
        store.begin_effects(key, digest, token)
    assert json.loads(redis.records[key])["phase"] == "reserved"
    assert redis.expiries[key] == agent_stores._ADVISOR_RESERVATION_LEASE_S
    # The holder may try again, and time alone frees the key if it does not.
    store.begin_effects(key, digest, token)
    assert json.loads(redis.records[key])["phase"] == "effects"
    assert redis.expiries[key] is None


def test_a_confirmed_effects_record_never_gets_an_expiry_back():
    """After an owner-side write may have started, no later failure restores the lease."""
    redis, store, key, digest, token = _claimed_store()
    store.begin_effects(key, digest, token)
    redis.wait_outcomes[len(redis.waits) + 1] = 0
    with pytest.raises(AdvisorReservationLost, match="not confirmed on disk"):
        store.begin_effects(key, digest, token)
    assert json.loads(redis.records[key])["phase"] == "effects"
    assert redis.expiries[key] is None


@pytest.mark.parametrize("settled", [True, False])
def test_a_completion_that_loses_its_race_changes_nothing(settled):
    redis, store, key, digest, token = _claimed_store()
    store.begin_effects(key, digest, token)
    before = redis.records[key]

    def another_client_writes_the_record():
        redis.set(key, before)  # same value: only the watched version changes

    redis.on_watched_get = another_client_writes_the_record
    with pytest.raises(RuntimeError, match="reservation changed"):
        store.complete(key, digest, token, {"answer": "x"}, settled=settled)
    assert redis.records[key] == before and redis.expiries[key] is None
    assert f"{key}:response" not in redis.records


def test_a_settled_response_is_stored_inside_its_record_in_one_write():
    """One key and one write: a record cannot say completed without its response."""
    redis, store, key, digest, token = _claimed_store()
    store.begin_effects(key, digest, token)
    answer = {"answer_ar": "نعم", "n": 1}
    store.complete(key, digest, token, answer, settled=True)

    assert json.loads(redis.records[key]) == {
        "digest": digest,
        "phase": "completed",
        "token": token,
        "response": answer,
    }
    assert "نعم" in redis.records[key]  # stored as text, not as escapes three times its size
    assert redis.expiries[key] == 30 * 24 * 3600
    assert f"{key}:response" not in redis.records
    assert store.claim(key, digest) == (answer, None)


def test_no_ledger_transaction_holds_more_than_one_write():
    """A Redis with its default user disabled drops a wrapped MULTI/EXEC at AOF load."""
    redis, store, key, digest, token = _claimed_store()
    queued = []
    execute = ReplayPipeline.execute

    def counting_execute(pipe):
        if pipe.transaction:
            queued.append(len(pipe.commands))
        return execute(pipe)

    ReplayPipeline.execute = counting_execute
    try:
        store.begin_effects(key, digest, token)
        store.complete(key, digest, token, {"answer": "x"}, settled=True)
        other, _ = store.binding(TENANT, "farmer-1", "operation-2", "chat", {"question": "q"})
        _, other_token = store.claim(other, digest)
        store.begin_effects(other, digest, other_token)
        store.complete(other, digest, other_token, {"answer": "y"}, settled=False)
        third, _ = store.binding(TENANT, "farmer-1", "operation-3", "chat", {"question": "q"})
        _, third_token = store.claim(third, digest)
        assert store.release(third, digest, third_token) is True
    finally:
        ReplayPipeline.execute = execute
    assert queued and set(queued) == {1}


def test_an_unsettled_response_is_kept_beside_a_record_that_never_expires():
    redis, store, key, digest, token = _claimed_store()
    store.begin_effects(key, digest, token)
    store.complete(key, digest, token, {"answer": "x"}, settled=False)

    assert json.loads(redis.records[key]) == {"digest": digest, "phase": "effects", "token": token}
    assert redis.expiries[key] is None
    assert json.loads(redis.records[f"{key}:response"]) == {"answer": "x"}
    assert redis.expiries[f"{key}:response"] == 30 * 24 * 3600
    assert store.claim(key, digest) == ({"answer": "x"}, None)


def test_an_unsettled_response_that_already_exists_is_not_overwritten():
    redis, store, key, digest, token = _claimed_store()
    store.begin_effects(key, digest, token)
    before = redis.records[key]
    redis.set(f"{key}:response", json.dumps({"answer": "earlier"}), ex=60)
    with pytest.raises(RuntimeError, match="response already exists"):
        store.complete(key, digest, token, {"answer": "x"}, settled=False)
    assert redis.records[key] == before and redis.expiries[key] is None
    assert json.loads(redis.records[f"{key}:response"]) == {"answer": "earlier"}


async def test_a_completed_record_without_a_response_says_the_response_is_not_retained(advisor):
    client, redis, audit, _ = advisor
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    ((record_key, record),) = reservations(redis).items()
    stored = json.loads(record)
    del stored["response"]
    redis.records[record_key] = json.dumps(stored)
    retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert retry.status_code == 409
    assert retry.json()["detail"] == "advisor_response_not_retained"
    assert len(audit) == 1


def test_another_holders_token_cannot_move_or_release_a_reservation():
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis, clock=redis.time)
    key, digest = store.binding(TENANT, "farmer-1", "operation-1", "chat", {"question": "q"})
    cached, token = store.claim(key, digest)
    assert cached is None and token

    with pytest.raises(AdvisorReservationLost):
        store.begin_effects(key, digest, "another-token")
    assert store.release(key, digest, "another-token") is False
    with pytest.raises(RuntimeError, match="reservation changed"):
        store.complete(key, digest, "another-token", {"answer": "x"}, settled=True)
    assert json.loads(redis.records[key])["phase"] == "reserved"
    assert f"{key}:response" not in redis.records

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

    ((_, record),) = reservations(redis).items()
    assert json.loads(record)["response"]["receipt"] == agent_stores._RESPONSE_NOT_RETAINED
    assert sum(len(str(value).encode()) for value in redis.records.values()) < 1024
    assert budget(redis)["bytes"] == 0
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
    ((_, record),) = reservations(redis).items()
    stored = json.dumps(json.loads(record)["response"], ensure_ascii=False)
    assert len(stored.encode()) == limit
    assert budget(redis)["bytes"] == limit


def _claimed_store():
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis, clock=redis.time)
    key, digest = store.binding(TENANT, "farmer-1", "operation-1", "chat", {"question": "q"})
    cached, token = store.claim(key, digest)
    assert cached is None and token
    return redis, store, key, digest, token


@pytest.mark.parametrize("transition", ["begin_effects", "release", "complete"])
def test_a_holder_that_outlived_its_lease_cannot_change_the_next_holders_record(transition):
    """The race itself: the key is claimed again between the old holder's read and its write."""
    redis, store, key, digest, old_token = _claimed_store()
    new_holder = {}

    def lease_runs_out_and_the_key_is_claimed_again():
        redis.tick(agent_stores._ADVISOR_RESERVATION_LEASE_S)
        _, new_holder["token"] = store.claim(key, digest)
        new_holder["record"] = redis.records[key]

    redis.on_watched_get = lease_runs_out_and_the_key_is_claimed_again
    if transition == "begin_effects":
        with pytest.raises(AdvisorReservationLost):
            store.begin_effects(key, digest, old_token)
    elif transition == "release":
        assert store.release(key, digest, old_token) is False
    else:
        with pytest.raises(RuntimeError, match="reservation changed"):
            store.complete(key, digest, old_token, {"answer": "stale"}, settled=True)

    assert new_holder["token"] and new_holder["token"] != old_token
    assert redis.records[key] == new_holder["record"]
    assert json.loads(redis.records[key]) == {
        "digest": digest,
        "phase": "reserved",
        "token": new_holder["token"],
    }
    assert redis.expiries[key] == agent_stores._ADVISOR_RESERVATION_LEASE_S
    assert f"{key}:response" not in redis.records
    # The new holder still owns the key and can go on.
    store.begin_effects(key, digest, new_holder["token"])
    assert json.loads(redis.records[key])["phase"] == "effects"


def test_a_transition_is_one_watched_transaction_with_no_wait_inside_it():
    redis, store, key, digest, token = _claimed_store()
    waits_before = len(redis.waits)
    store.begin_effects(key, digest, token)
    # The durability wait follows the transaction, on the marker key, not on the record.
    assert len(redis.waits) == waits_before + 1
    assert agent_stores._ADVISOR_AOF_SYNC_KEY in redis.records
    redis.fsyncs = 0
    with pytest.raises(RuntimeError, match="not confirmed on disk"):
        store.begin_effects(key, digest, token)


async def test_an_unconfirmed_owner_write_in_a_successful_response_is_never_forgotten(
    monkeypatch, advisor
):
    client, redis, audit, _ = advisor
    runs = []

    async def advice_event_unconfirmed(request, *, before_owner_write, **_):
        runs.append(request.field_id)
        before_owner_write()
        return {"answer_ar": "ok", "audit_event": {"status": "unconfirmed", "http_status": 504}}

    monkeypatch.setattr(main, "_build_evidence_response_runtime", advice_event_unconfirmed)
    first = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert first.status_code == 200

    (record_key,) = [key for key in reservations(redis) if not key.endswith(":response")]
    assert json.loads(redis.records[record_key])["phase"] == "effects"
    assert redis.expiries[record_key] is None
    assert redis.expiries[f"{record_key}:response"] == 30 * 24 * 3600
    assert budget(redis)["unsettled"] == 1

    # While the response is kept it replays. After it expires the key stays refused:
    # the platform may hold the event, and only the platform can say.
    replay = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
    assert replay.status_code == 200 and replay.json() == first.json()
    for elapsed in (30 * 24 * 3600, 365 * 24 * 3600):
        redis.tick(elapsed)
        retry = await client.post("/v1/chat", headers=HEADERS, json=REQUEST)
        assert retry.status_code == 409
        assert retry.json()["detail"] == "advisor_request_in_progress_or_unconfirmed"
    assert runs == [FIELD]
    assert json.loads(redis.records[record_key])["phase"] == "effects"


@pytest.mark.parametrize(
    ("status", "settled"),
    [("recorded", True), ("not_persisted", True), ("failed", True), ("unconfirmed", False)],
)
async def test_only_a_confirmed_owner_outcome_lets_the_record_expire(
    monkeypatch, advisor, status, settled
):
    client, redis, _, _ = advisor

    async def with_advice_event(request, *, before_owner_write, **_):
        before_owner_write()
        return {"audit_event": {"status": status}}

    monkeypatch.setattr(main, "_build_evidence_response_runtime", with_advice_event)
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    (record_key,) = [key for key in reservations(redis) if not key.endswith(":response")]
    phase = json.loads(redis.records[record_key])["phase"]
    assert phase == ("completed" if settled else "effects")
    assert redis.expiries[record_key] == (30 * 24 * 3600 if settled else None)
    assert budget(redis)["unsettled"] == (0 if settled else 1)


@pytest.mark.parametrize(
    ("failure", "settled"),
    [
        (agent_stores.ApprovalWriteUnconfirmedError("apr_1"), False),
        (OSError("connection lost after the write was sent"), False),
        (agent_stores.ApprovalExistsError("apr_1"), True),
    ],
)
async def test_a_store_write_with_an_unknown_outcome_leaves_the_request_unsettled(
    monkeypatch, advisor, failure, settled
):
    client, redis, _, _ = advisor

    def save(_record):
        raise failure

    async def tolerates_a_failed_approval(request, *, save_pending_approval, **_):
        try:
            save_pending_approval({"id": "apr_1", "tenant_id": TENANT})
        except Exception as exc:  # noqa: BLE001 — the tool loop reports it and goes on
            return {"pending_approvals": [], "tool_error": type(exc).__name__}
        pytest.fail("the approval save did not raise")

    monkeypatch.setattr(main, "_save_pending_approval", save)
    monkeypatch.setattr(main, "_build_evidence_response_runtime", tolerates_a_failed_approval)
    assert (await client.post("/v1/chat", headers=HEADERS, json=REQUEST)).status_code == 200
    (record_key,) = [key for key in reservations(redis) if not key.endswith(":response")]
    assert json.loads(redis.records[record_key])["phase"] == ("completed" if settled else "effects")
    assert redis.expiries[record_key] == (30 * 24 * 3600 if settled else None)


def _keyed(number):
    return {**HEADERS, "Idempotency-Key": f"operation-{number}"}


async def test_the_ledger_refuses_new_keys_once_its_record_budget_is_spent(monkeypatch, advisor):
    client, redis, audit, _ = advisor
    monkeypatch.setattr(agent_stores, "_ADVISOR_LEDGER_MAX_RECORDS", 2)
    for number in (1, 2):
        assert (
            await client.post("/v1/chat", headers=_keyed(number), json=REQUEST)
        ).status_code == 200
    refused = await client.post("/v1/chat", headers=_keyed(3), json=REQUEST)
    assert refused.status_code == 503
    assert refused.json()["detail"] == "advisor_idempotency_ledger_full"
    assert len(audit) == 2 and budget(redis)["records"] == 2
    # A replay of a known key is not a new record.
    assert (await client.post("/v1/chat", headers=_keyed(1), json=REQUEST)).status_code == 200
    # A request without a key does not use the ledger.
    unkeyed = await client.post("/v1/chat", headers={"X-Tenant-Id": TENANT}, json=REQUEST)
    assert unkeyed.status_code == 200

    # The budget covers a trailing retention period: once the two records have aged out,
    # a new key is admitted again, one second after it would still have been refused.
    redis.tick(agent_stores._ADVISOR_RESPONSE_TTL_S - 1)
    assert (await client.post("/v1/chat", headers=_keyed(3), json=REQUEST)).status_code == 503
    redis.tick(1)
    assert (await client.post("/v1/chat", headers=_keyed(3), json=REQUEST)).status_code == 200


async def test_responses_are_not_retained_once_the_ledgers_byte_budget_is_spent(
    monkeypatch, advisor
):
    client, redis, _, _ = advisor

    async def answer(*_, **__):
        return {"answer_ar": "a" * 600}

    monkeypatch.setattr(main, "_build_evidence_response_runtime", answer)
    monkeypatch.setattr(agent_stores, "_ADVISOR_LEDGER_MAX_BYTES", 1000)
    monkeypatch.setattr(agent_stores, "_ADVISOR_LEDGER_BYTE_UNIT", 100)
    first = await client.post("/v1/chat", headers=_keyed(1), json=REQUEST)
    second = await client.post("/v1/chat", headers=_keyed(2), json=REQUEST)
    assert first.status_code == second.status_code == 200
    assert second.json() == first.json()

    spent = budget(redis)["bytes"]
    assert 600 < spent <= 1000
    retained = sum(
        len(value.encode()) for key, value in redis.records.items() if key.endswith(":response")
    )
    assert retained <= 1000 + 200
    assert (await client.post("/v1/chat", headers=_keyed(1), json=REQUEST)).status_code == 200
    not_retained = await client.post("/v1/chat", headers=_keyed(2), json=REQUEST)
    assert not_retained.status_code == 409
    assert not_retained.json()["detail"] == "advisor_response_not_retained"


async def test_unsettled_reservations_have_their_own_budget_that_no_window_resets(
    monkeypatch, advisor
):
    client, redis, _, _ = advisor
    healthy = main._build_evidence_response_runtime

    async def fails_after_owner_write(request, *, save_agent_tool_audit, **_):
        save_agent_tool_audit({"field_id": request.field_id})
        raise HTTPException(503, "upstream_failed_after_the_write")

    monkeypatch.setattr(agent_stores, "_ADVISOR_LEDGER_MAX_UNSETTLED", 2)
    monkeypatch.setattr(main, "_build_evidence_response_runtime", fails_after_owner_write)
    for number in (1, 2):
        assert (
            await client.post("/v1/chat", headers=_keyed(number), json=REQUEST)
        ).status_code == 503
    assert budget(redis)["unsettled"] == 2

    monkeypatch.setattr(main, "_build_evidence_response_runtime", healthy)
    redis.tick(agent_stores._ADVISOR_RESPONSE_TTL_S)
    refused = await client.post("/v1/chat", headers=_keyed(3), json=REQUEST)
    assert refused.status_code == 503
    assert refused.json()["detail"] == "advisor_idempotency_ledger_full"
    assert budget(redis)["unsettled"] == 2


@pytest.mark.parametrize(("units", "limit"), [(1, 3), (2, 5), (3, 3)])
def test_the_sliding_budget_admits_exactly_its_limit_per_retention_period(
    monkeypatch, units, limit
):
    redis = ReplayRedis()
    store = RedisAdvisorRequestStore(redis, clock=redis.time)
    period = agent_stores._ADVISOR_RESPONSE_TTL_S
    fits = limit // units

    def spend():
        return store._within_budget("ledger", units, limit)

    assert [spend() for _ in range(fits + 2)] == [True] * fits + [False, False]
    # A refusal gives its units back.
    assert len(redis.lists["ledger"]) == fits * units
    redis.tick(period - 1)
    assert spend() is False
    redis.tick(1)
    assert [spend() for _ in range(fits + 1)] == [True] * fits + [False]
    # Aged entries are cut once the list passes its limit by the slack.
    monkeypatch.setattr(agent_stores, "_ADVISOR_LEDGER_TRIM_SLACK", 0)
    redis.tick(period)
    assert spend() is True
    assert len(redis.lists["ledger"]) == limit + 1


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
