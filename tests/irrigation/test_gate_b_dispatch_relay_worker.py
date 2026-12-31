"""IRR-F01 Gate B-delivery Slice B-d2-live — relay worker unit tests + no-fulfillment guard.

The worker's message→ingest→POST core is pure (a mocked POST stands in for the live inbox), so the
whole relay contract is proven without NATS or a running decision-service. A static guard locks the
delivery≠fulfillment boundary at the worker: it must be default-off, POST only to the inbox, and
never create an execution_request.

Requires pytest-asyncio (pytest.ini runs asyncio_mode=auto); the CI job installs it explicitly.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
API = ROOT / "services" / "sahool-platform" / "api"
if str(API) not in sys.path:
    sys.path.insert(0, str(API))

import irrigation_dispatch_relay_worker as worker  # noqa: E402

REQUESTED = "irrigation.reservation.dispatch_requested"
FAILED = "irrigation.reservation.dispatch_failed"


def _envelope(event_type=REQUESTED, event_id="evt-1", tenant_id="t-1", payload=None):
    return json.dumps(
        {
            "event_id": event_id,
            "event_type": event_type,
            "entity_type": "reservation",
            "entity_id": "r-1",
            "tenant_id": tenant_id,
            "payload": payload if payload is not None else {"evaluation_id": "ev-9"},
            "occurred_at": "2026-07-18T00:00:00Z",
        }
    ).encode()


def _receipt(tenant_id, body, *, duplicate=False):
    state = "failure_notice" if body["event_type"] == FAILED else "received"
    return {
        "accepted": True,
        "authoritative": True,
        "persisted": True,
        "tenant_id": tenant_id,
        "status": "duplicate" if duplicate else state,
        "dispatch_state": state,
        "replay": duplicate,
        "inbox_id": "rdi-test",
        "receipt_id": "rcpt-test",
        **{
            key: body[key]
            for key in (
                "source_event_id",
                "event_type",
                "evaluation_id",
                "execution_ref_type",
                "execution_ref_id",
            )
        },
    }


class _Recorder:
    def __init__(self, status=200, resp=None, *, duplicate=False):
        self.status = status
        self.resp = resp
        self.duplicate = duplicate
        self.calls: list[tuple] = []

    async def post(self, tenant_id, body):
        self.calls.append((tenant_id, body))
        resp = self.resp
        if resp is None:
            resp = _receipt(tenant_id, body, duplicate=self.duplicate)
        return self.status, resp


async def test_delivered_event_posts_mapped_body_to_inbox():
    rec = _Recorder(status=200)
    out = await worker.handle_delivered_message(_envelope(), post_fn=rec.post)
    assert out["outcome"] == "delivered" and out["source_event_id"] == "evt-1"
    assert len(rec.calls) == 1
    tenant, body = rec.calls[0]
    assert tenant == "t-1"
    assert body["event_type"] == REQUESTED and body["source_event_id"] == "evt-1"
    assert body["evaluation_id"] == "ev-9"


async def test_duplicate_redelivery_is_settled_at_idempotent_sink():
    # The inbox dedups on source_event_id and returns 200; a redelivery is success, not an error.
    rec = _Recorder(status=200, duplicate=True)
    out = await worker.handle_delivered_message(_envelope(), post_fn=rec.post)
    assert out["outcome"] == "delivered"


async def test_unsupported_event_is_skipped_without_posting():
    rec = _Recorder()
    out = await worker.handle_delivered_message(
        _envelope(event_type="irrigation.something.else"), post_fn=rec.post
    )
    assert out["outcome"] == "skipped" and out["reason"] == "unsupported_event"
    assert rec.calls == []  # never touches the inbox


async def test_missing_event_id_is_skipped_fail_closed():
    rec = _Recorder()
    out = await worker.handle_delivered_message(_envelope(event_id=""), post_fn=rec.post)
    assert out["outcome"] == "skipped" and "MISSING_SOURCE_EVENT_ID" in out["reason"]
    assert rec.calls == []


async def test_malformed_envelope_is_skipped():
    rec = _Recorder()
    out = await worker.handle_delivered_message(b"{not json", post_fn=rec.post)
    assert out["outcome"] == "skipped" and out["reason"] == "malformed_json"
    assert rec.calls == []


async def test_non_2xx_is_failed_never_fulfilled():
    rec = _Recorder(status=503, resp={"detail": "mirror"})
    out = await worker.handle_delivered_message(_envelope(), post_fn=rec.post)
    assert out["outcome"] == "failed" and out["status"] == 503
    # delivery≠fulfillment: the worker never reports (or performs) fulfillment.
    assert out["outcome"] != "fulfilled"


async def test_relay_default_off_does_not_start(monkeypatch):
    monkeypatch.delenv("FEATURE_RESERVATION_DISPATCH_RELAY", raising=False)
    assert worker.relay_enabled() is False
    # run_relay returns immediately without importing/connecting NATS when the flag is off.
    await worker.run_relay(post_fn=_Recorder().post)


class _Msg:
    def __init__(self, data: bytes):
        self.data = data


def _heartbeat_in(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKER_HEARTBEAT_DIR", str(tmp_path))
    from worker_heartbeat import HeartbeatState, evaluate_heartbeat, read_heartbeat

    return HeartbeatState(worker.WORKER_NAME), read_heartbeat, evaluate_heartbeat


@pytest.mark.asyncio
async def test_a_handled_delivery_leaves_a_running_heartbeat_the_probe_accepts(
    tmp_path, monkeypatch
):
    """WORKERS-INHERIT-AN-HTTP-HEALTHCHECK-THEY-CANNOT-ANSWER-01: the compose probe reads this
    file; the relay serves no HTTP, so without it the image's curl :8000 check marks it unhealthy
    forever. What the handler writes must be what the probe's evaluator accepts."""
    hb, read, evaluate = _heartbeat_in(tmp_path, monkeypatch)
    rec = _Recorder()
    handler = worker.make_message_handler(rec.post, hb)
    await handler(_Msg(_envelope()))
    assert len(rec.calls) == 1
    data = read(worker.WORKER_NAME)
    assert data is not None and data["current_state"] == "running"
    assert data["processed_total"] == 1
    ok, reason = evaluate(data, now_epoch=data["last_poll_at"] + 1, max_age_seconds=300)
    assert ok, reason


@pytest.mark.asyncio
async def test_a_handler_error_marks_the_heartbeat_failed_without_killing_the_subscription(
    tmp_path, monkeypatch
):
    hb, read, evaluate = _heartbeat_in(tmp_path, monkeypatch)

    async def _exploding_post(_tenant, _body):
        raise RuntimeError("inbox exploded")

    handler = worker.make_message_handler(_exploding_post, hb)
    await handler(_Msg(_envelope()))  # must not raise — one bad message never kills the worker
    data = read(worker.WORKER_NAME)
    assert data is not None and data["current_state"] == "failed"
    assert "inbox exploded" in data["last_error"]
    ok, reason = evaluate(data, now_epoch=data["last_poll_at"] + 1, max_age_seconds=300)
    assert not ok and reason.startswith("worker_state_failed:")


@pytest.mark.asyncio
async def test_a_failed_delivery_outcome_marks_the_heartbeat_failed_not_running(
    tmp_path, monkeypatch
):
    """Copilot on #995 (3 votes): `handle_delivered_message` returns a structured `failed` for a
    503/502 without raising, so a handler that only branched on exceptions counted every
    non-exception as a delivery — a permanently failing inbox kept the probe green."""
    hb, read, evaluate = _heartbeat_in(tmp_path, monkeypatch)
    rec = _Recorder(status=503, resp={"detail": "sor off"})
    handler = worker.make_message_handler(rec.post, hb)
    await handler(_Msg(_envelope(event_id="evt-503")))
    data = read(worker.WORKER_NAME)
    assert data is not None and data["current_state"] == "failed"
    assert data["processed_total"] == 0
    assert "status=503" in data["last_error"] and "evt-503" in data["last_error"]
    ok, reason = evaluate(data, now_epoch=data["last_poll_at"] + 1, max_age_seconds=300)
    assert not ok and reason.startswith("worker_state_failed:")


@pytest.mark.asyncio
async def test_a_skipped_foreign_event_proves_liveness_without_counting_a_delivery(
    tmp_path, monkeypatch
):
    hb, read, evaluate = _heartbeat_in(tmp_path, monkeypatch)
    rec = _Recorder()
    handler = worker.make_message_handler(rec.post, hb)
    await handler(_Msg(_envelope(event_type="something.else")))
    assert rec.calls == []  # nothing posted …
    data = read(worker.WORKER_NAME)
    assert data is not None and data["processed_total"] == 0  # … nothing counted …
    assert data["current_state"] == "running"  # … but the process is visibly alive
    ok, _ = evaluate(data, now_epoch=data["last_poll_at"] + 1, max_age_seconds=300)
    assert ok


@pytest.mark.asyncio
async def test_the_idle_beat_preserves_a_failed_state_until_a_delivery_succeeds(
    tmp_path, monkeypatch
):
    """Copilot on #995: the 60-second idle tick used to `mark_poll(0)` (state → running) over a
    `failed` set by a handler, so an outage turned green by the clock. It must not."""
    hb, read, evaluate = _heartbeat_in(tmp_path, monkeypatch)
    failing = worker.make_message_handler(_Recorder(status=503).post, hb)
    await failing(_Msg(_envelope()))
    assert read(worker.WORKER_NAME)["current_state"] == "failed"

    async def _sleep_once(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(worker.asyncio, "sleep", _sleep_once)
    with pytest.raises(asyncio.CancelledError):
        await worker.idle_with_heartbeat(hb, state="running")
    data = read(worker.WORKER_NAME)
    assert data["current_state"] == "failed"  # the clock did not clear it
    ok, reason = evaluate(data, now_epoch=data["last_poll_at"] + 1, max_age_seconds=300)
    assert not ok and reason.startswith("worker_state_failed:")

    # Only a real delivery clears it.
    delivering = worker.make_message_handler(_Recorder(status=200).post, hb)
    await delivering(_Msg(_envelope(event_id="evt-ok")))
    data = read(worker.WORKER_NAME)
    assert data["current_state"] == "running" and data["processed_total"] == 1
    assert evaluate(data, now_epoch=data["last_poll_at"] + 1, max_age_seconds=300)[0]


@pytest.mark.asyncio
async def test_a_disabled_relay_beats_idle_so_it_is_healthy_but_visibly_not_working(
    tmp_path, monkeypatch
):
    """Default-off must not read as dead (restart-thrash) nor as working (a lie): the idle loop
    writes an `idle` beat the probe accepts, then sleeps."""
    hb, read, evaluate = _heartbeat_in(tmp_path, monkeypatch)
    slept: list[float] = []

    async def _sleep_once(seconds):
        slept.append(seconds)
        raise asyncio.CancelledError  # stop the forever-loop after the first beat

    monkeypatch.setattr(worker.asyncio, "sleep", _sleep_once)
    with pytest.raises(asyncio.CancelledError):
        await worker.idle_with_heartbeat(hb, state="idle")
    assert slept == [worker.IDLE_BEAT_SECONDS]
    data = read(worker.WORKER_NAME)
    assert data is not None and data["current_state"] == "idle"
    ok, _ = evaluate(data, now_epoch=data["last_poll_at"] + 1, max_age_seconds=300)
    assert ok
    # The compose `--max-age 300` must exceed the idle cadence, or a healthy idle relay flaps.
    assert worker.IDLE_BEAT_SECONDS < 300


def test_worker_static_boundary_no_fulfillment():
    src = (API / "irrigation_dispatch_relay_worker.py").read_text(encoding="utf-8")
    # default-off flag present.
    assert 'RELAY_FLAG = "FEATURE_RESERVATION_DISPATCH_RELAY"' in src
    # POSTs ONLY to the reservation dispatch inbox.
    assert 'INGEST_PATH = "/v1/reservation-dispatch-intents"' in src
    # NO fulfillment: the worker must not create/derive an execution_request.
    assert "execution_request" not in src.lower() or "no fulfillment" in src.lower()
    assert "create_execution_request" not in src
    # subscribes the reservation dispatch subjects.
    assert "sahool.events." in src and "SUPPORTED_DISPATCH_EVENTS" in src


# ── A6 (تدقيق 2026-11-01): JetStream durable + إقرارٌ صريح بعد التسوية فقط ──────────────
class _JsMsg(_Msg):
    """رسالة JetStream: تُسجِّل التسوية التي طبّقها المُعالِج."""

    def __init__(self, data: bytes):
        super().__init__(data)
        self.settled: list[tuple] = []

    async def ack(self):
        self.settled.append(("ack",))

    async def nak(self, delay=None):
        self.settled.append(("nak", delay))

    async def term(self):
        self.settled.append(("term",))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [(200, "ack"), (503, "nak"), (502, "nak"), (500, "nak"), (422, "term")],
)
async def test_a6_inbox_outcome_decides_ack_nak_or_term(tmp_path, monkeypatch, status, expected):
    """503 كان يُسقط النيّة نهائيّاً (Core بلا ack) — الآن nak فيُعيد JetStream تسليمها."""
    hb, _read, _evaluate = _heartbeat_in(tmp_path, monkeypatch)
    msg = _JsMsg(_envelope())
    await worker.make_message_handler(_Recorder(status=status).post, hb)(msg)
    assert [s[0] for s in msg.settled] == [expected]


@pytest.mark.asyncio
async def test_a6_handler_exception_is_redelivered_not_acked(tmp_path, monkeypatch):
    hb, _read, _evaluate = _heartbeat_in(tmp_path, monkeypatch)

    async def _boom(_tenant, _body):
        raise RuntimeError("connection reset")

    msg = _JsMsg(_envelope())
    await worker.make_message_handler(_boom, hb)(msg)
    assert msg.settled == [("nak", worker.NAK_DELAY_SECONDS)]


@pytest.mark.asyncio
async def test_a6_foreign_and_malformed_events_are_never_redelivered(tmp_path, monkeypatch):
    hb, _read, _evaluate = _heartbeat_in(tmp_path, monkeypatch)
    handler = worker.make_message_handler(_Recorder().post, hb)
    foreign, broken = _JsMsg(_envelope(event_type="x.y")), _JsMsg(b"{not json")
    await handler(foreign)
    await handler(broken)
    assert foreign.settled == [("ack",)] and broken.settled == [("term",)]


@pytest.mark.asyncio
async def test_a6_relay_binds_one_durable_manual_ack_consumer_per_subject(monkeypatch):
    """لا اشتراك Core: كلّ موضوعٍ مستهلكٌ دائمٌ باسمه، manual_ack، وصندوق ردٍّ خاصّ بالهويّة."""
    bound: list[tuple] = []
    connect_kwargs: dict = {}

    class _JS:
        async def subscribe(self, subject, **kw):
            bound.append((subject, kw["durable"], kw["manual_ack"]))

    class _NC:
        def jetstream(self):
            return _JS()

        async def subscribe(self, *_a, **_k):
            raise AssertionError("اشتراك Core بلا إقرار — النيّة تضيع عند 503")

        async def drain(self):
            return None

    async def _connect(_url, **kw):
        connect_kwargs.update(kw)
        return _NC()

    async def _stop(*_a, **_k):
        raise asyncio.CancelledError

    fake_nats = type(sys)("nats")
    fake_nats.connect = _connect
    monkeypatch.setitem(sys.modules, "nats", fake_nats)
    monkeypatch.setenv("FEATURE_RESERVATION_DISPATCH_RELAY", "1")
    monkeypatch.setattr(worker, "idle_with_heartbeat", _stop)
    with pytest.raises(asyncio.CancelledError):
        await worker.run_relay(post_fn=_Recorder().post)

    assert connect_kwargs["inbox_prefix"] == "_INBOX_sahool-reservation-dispatch-relay-worker"
    assert sorted(bound) == sorted(
        (s, worker.durable_for_subject(s), True) for s in worker.DEFAULT_SUBJECTS
    )
    assert len({d for _, d, _ in bound}) == len(bound)


# A 2xx from a proxy or a mismatched inbox is not a durable delivery receipt.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "duplicate"),
    [(REQUESTED, False), (REQUESTED, True), (FAILED, False), (FAILED, True)],
)
async def test_matching_owner_receipt(event_type, duplicate):
    rec = _Recorder(duplicate=duplicate)
    out = await worker.handle_delivered_message(_envelope(event_type), post_fn=rec.post)
    assert out["outcome"] == "delivered"
    assert worker.settlement_for(out) == "ack"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        None,
        "html",
        {},
        {"accepted": False},
        {"authoritative": False},
        {"persisted": False},
        {"tenant_id": "other"},
        {"source_event_id": "other"},
        {"event_type": FAILED},
        {"evaluation_id": "other"},
        {"execution_ref_type": "other"},
        {"execution_ref_id": "other"},
        {"receipt_id": ""},
        {"inbox_id": None},
        {"status": "conflict"},
        {"dispatch_state": "failure_notice"},
        {"replay": True},
    ],
)
async def test_unverified_owner_receipt_is_not_acked(bad):
    async def post(tenant, body):
        return 200, ({**_receipt(tenant, body), **bad} if isinstance(bad, dict) and bad else bad)

    out = await worker.handle_delivered_message(_envelope(), post_fn=post)
    assert out["outcome"] == "failed"
    assert out["reason"] == "inbox_receipt_unverified"
    assert worker.settlement_for(out) == "nak"


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant_id", [None, "المستأجر", "tenant-\x7f"])
@pytest.mark.parametrize("dlq_available", [True, False])
async def test_invalid_tenant_dead_letters_before_termination(
    tmp_path, monkeypatch, dlq_available, tenant_id
):
    hb, read, _evaluate = _heartbeat_in(tmp_path, monkeypatch)
    real_client = httpx.AsyncClient
    transport = Mock(return_value=httpx.Response(503))
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(transport), **kwargs),
    )
    monkeypatch.setattr(worker, "decision_service_url", lambda: "http://relay.test")
    monkeypatch.setattr(
        worker, "decision_service_headers", lambda *, tenant_id: {"X-Tenant-Id": tenant_id}
    )
    post = AsyncMock(wraps=worker._default_post)
    msg = _JsMsg(_envelope(tenant_id=tenant_id))
    published = []

    class _JS:
        async def publish(self, subject, body, **kwargs):
            published.append((subject, json.loads(body)))
            assert msg.settled == []
            if not dlq_available:
                raise RuntimeError("fixture DLQ unavailable")

    await worker.make_message_handler(post, hb, js=_JS())(msg)
    post.assert_not_awaited()
    transport.assert_not_called()
    assert len(published) == 1
    assert published[0][0] == worker.DLQ_SUBJECT
    assert published[0][1]["envelope"] == msg.data.decode()
    assert "invalid_tenant_id" in published[0][1]["reason"]
    assert [s[0] for s in msg.settled] == ["term" if dlq_available else "nak"]
    assert read(worker.WORKER_NAME)["current_state"] == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "expected"), [(409, "term"), (503, "nak")])
async def test_receipt_non_success_status_preserved(status, expected):
    out = await worker.handle_delivered_message(_envelope(), post_fn=_Recorder(status=status).post)
    assert worker.settlement_for(out) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("dlq_available", [True, False])
@pytest.mark.parametrize(
    "raw",
    [_envelope(event_type=value) for value in (None, False, 0, [], {}, "", "  ", f" {REQUESTED}")]
    + [b"{}"],
)
async def test_invalid_event_type_dead_letters_before_termination(
    tmp_path, monkeypatch, raw, dlq_available
):
    """Malformed identity is not foreign traffic and cannot be fixed by retrying."""
    hb, _read, _evaluate = _heartbeat_in(tmp_path, monkeypatch)
    rec = _Recorder()
    msg = _JsMsg(raw)
    published = []

    class _JS:
        async def publish(self, subject, body, **kwargs):
            published.append((subject, json.loads(body)))
            assert msg.settled == []
            if not dlq_available:
                raise RuntimeError("fixture DLQ unavailable")

    await worker.make_message_handler(rec.post, hb, js=_JS())(msg)
    assert rec.calls == []
    assert len(published) == 1
    assert published[0][0] == worker.DLQ_SUBJECT
    assert published[0][1]["envelope"] == raw.decode()
    assert "invalid_event_type" in published[0][1]["reason"]
    assert [s[0] for s in msg.settled] == ["term" if dlq_available else "nak"]


@pytest.mark.parametrize("scenario", ["unavailable", "rejected", "shutdown"])
async def test_first_connection_is_bounded_and_reports_failure_without_credentials(
    scenario, tmp_path, monkeypatch
):
    hb, read, evaluate = _heartbeat_in(tmp_path, monkeypatch)
    hb.write()
    finished = asyncio.Event()

    async def connect(url, **kwargs):
        assert kwargs["max_reconnect_attempts"] == -1
        try:
            if scenario == "rejected":
                raise ConnectionError(url)
            if scenario == "shutdown":
                raise asyncio.CancelledError
            await asyncio.Event().wait()
        finally:
            finished.set()

    fake_nats = type(sys)("nats")
    fake_nats.connect = connect
    monkeypatch.setitem(sys.modules, "nats", fake_nats)
    monkeypatch.setenv("NATS_URL", "tls://relay:private-fixture@localhost:4222")
    monkeypatch.setenv("FEATURE_RESERVATION_DISPATCH_RELAY", "1")
    monkeypatch.setattr(worker, "INITIAL_CONNECT_TIMEOUT_SECONDS", 0.05)
    rec = _Recorder()
    expected = asyncio.CancelledError if scenario == "shutdown" else RuntimeError
    with pytest.raises(expected) as exc:
        await asyncio.wait_for(worker.run_relay(post_fn=rec.post, heartbeat=hb), timeout=2)
    assert finished.is_set() and not rec.calls
    data = read(worker.WORKER_NAME)
    assert "private-fixture" not in str(data) + str(exc.value)
    if scenario == "shutdown":
        assert data["current_state"] == "starting"
    else:
        error = "ConnectionError" if scenario == "rejected" else "TimeoutError"
        assert data["last_error"] == f"NATS initial connection failed ({error})"
        ok, reason = evaluate(data, now_epoch=data["last_poll_at"] + 1, max_age_seconds=300)
        assert not ok and reason.startswith("worker_state_failed:")
