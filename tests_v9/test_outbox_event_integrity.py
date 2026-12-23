"""OUTBOX-EVENT-INTEGRITY-01 (F180-N01) — event identity, trace threads and outage survival.

Offline witnesses (no database, no broker) for the contract the live proof
(``test_outbox_event_integrity_live.py``) measures end to end:

* emit-side identity is a caller command id, never a calendar day (v315 SQL);
* an unreachable broker never spends an event's attempts, and the batch stops and gives
  the rest of its rows back (bounded pause);
* the relay claims one live row per aggregate, in ``outbox_id`` order, and a dead row
  stops blocking;
* every publish carries ``Nats-Msg-Id`` = ``event_id`` plus schema version, correlation
  and causation headers, and the envelope carries the same values.
"""

from __future__ import annotations

import re
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
_PLATFORM = ROOT / "services" / "sahool-platform"
for _p in (str(_PLATFORM), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from api import event_bus  # noqa: E402
from api.event_bus import (  # noqa: E402
    EVENT_HEADER_CAUSATION_ID,
    EVENT_HEADER_CORRELATION_ID,
    EVENT_HEADER_EVENT_ID,
    EVENT_HEADER_SCHEMA_VERSION,
    OUTCOME_BROKER_UNAVAILABLE,
    OUTCOME_PUBLISHED,
    OutboxWorker,
    outbox_envelope,
    outbox_headers,
)

from shared.broker_url import broker_unavailable, make_jetstream_publisher  # noqa: E402

V315 = ROOT / "migrations" / "v315_event_identity_and_trace_threads.sql"


def _named(name: str, base: type = Exception) -> Exception:
    return type(name, (base,), {})("x")


# ── classification: outage vs poison ──────────────────────────────────────────


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("publish timed out"),
        ConnectionRefusedError("refused"),
        _named("NoServersError"),
        _named("ConnectionClosedError"),
        _named("ConnectionReconnectingError"),
        _named("NoRespondersError"),
        _named("NoStreamResponseError"),
        _named("ServiceUnavailableError"),
        _named("UnexpectedEOF", type("StaleConnectionError", (Exception,), {})),
    ],
)
def test_an_unreachable_broker_is_classified_as_an_outage(exc):
    assert broker_unavailable(exc) is True


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("JETSTREAM_PUBACK_MISSING"),
        ValueError("bad"),
        TypeError("not serialisable"),
        _named("MaxPayloadError"),
        _named("BadSubjectError"),
        _named("APIError"),
    ],
)
def test_an_event_specific_failure_is_not_an_outage(exc):
    assert broker_unavailable(exc) is False


# ── v315: identity is a command id, never a day ───────────────────────────────


def _v315_function_body() -> str:
    text = V315.read_text(encoding="utf-8")
    body = text[text.index("CREATE OR REPLACE FUNCTION emit_event") :]
    return "\n".join(line.split("--", 1)[0] for line in body.splitlines())


def test_v315_dedup_key_is_derived_from_the_command_id_and_no_date():
    body = _v315_function_body()
    assignment = re.search(r"v_dedup_key\s*:=(.*?);", body, re.S)
    assert assignment, "v315 no longer assigns v_dedup_key"
    expr = assignment.group(1)
    assert "p_command_id" in expr, expr
    for forbidden in ("to_char", "occurred_at", "date", "now()", "v_payload_hash"):
        assert forbidden not in expr.lower(), f"dedup key depends on {forbidden}: {expr}"
    assert re.search(r"IF\s+p_command_id\s+IS\s+NOT\s+NULL", body), (
        "without a command id there must be no emit-side dedup key"
    )


def test_v315_stores_the_threads_and_keeps_one_signature():
    text = V315.read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS correlation_id" in text
    assert "ADD COLUMN IF NOT EXISTS causation_id" in text
    assert (
        "DROP FUNCTION IF EXISTS emit_event(TEXT, TEXT, TEXT, UUID, JSONB, TEXT, TEXT, UUID, "
        "TIMESTAMPTZ)" in text
    ), "v18's 9-argument signature must be dropped or calls become ambiguous"
    body = _v315_function_body()
    assert "p_correlation_id TEXT DEFAULT NULL" in body
    assert "p_causation_id   TEXT DEFAULT NULL" in body


def test_v315_is_in_the_manifest_and_the_runner_before_the_final_hardening():
    manifest = [
        ln
        for ln in (ROOT / "migrations" / "MANIFEST.txt").read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    assert manifest.index(V315.name) < manifest.index("v240_converge_first_pass_schema.sql")
    runner = (ROOT / "scripts_v9" / "run_migrations.sql").read_text(encoding="utf-8")
    assert f"\\i migrations/{V315.name}" in runner
    assert runner.index(V315.name) < runner.index("v206_rls_final_hardening.sql")


# ── envelope and headers ──────────────────────────────────────────────────────


def _row(**over):
    row = {
        "outbox_id": 7,
        "event_id": uuid.UUID("11111111-1111-1111-1111-111111111111"),
        "nats_subject": "sahool.events.irrigation.valve.state_changed",
        "retry_count": 0,
        "event_type": "irrigation.valve.state_changed",
        "entity_type": "equipment",
        "entity_id": "valve-1",
        "tenant_id": "00000000-0000-0000-0000-000000000001",
        "payload": '{"state": "open"}',
        "occurred_at": None,
        "schema_version": 1,
        "correlation_id": "corr-1",
        "causation_id": "cause-1",
    }
    row.update(over)
    return row


def test_the_envelope_carries_the_stored_threads_and_schema_version():
    env = outbox_envelope(_row(schema_version=3))
    assert env["event_id"] == "11111111-1111-1111-1111-111111111111"
    assert env["schema_version"] == 3
    assert (env["correlation_id"], env["causation_id"]) == ("corr-1", "cause-1")
    assert env["payload"] == {"state": "open"}


def test_a_row_without_thread_columns_falls_back_to_the_payload():
    row = _row(payload={"correlation_id": "p-corr", "causation_id": "p-cause"})
    for key in ("correlation_id", "causation_id", "schema_version"):
        row.pop(key)
    env = outbox_envelope(row)
    assert (env["correlation_id"], env["causation_id"]) == ("p-corr", "p-cause")
    assert env["schema_version"] == 1


def test_the_headers_carry_identity_schema_and_threads():
    headers = outbox_headers(outbox_envelope(_row()))
    assert headers == {
        EVENT_HEADER_EVENT_ID: "11111111-1111-1111-1111-111111111111",
        EVENT_HEADER_SCHEMA_VERSION: "1",
        EVENT_HEADER_CORRELATION_ID: "corr-1",
        EVENT_HEADER_CAUSATION_ID: "cause-1",
    }
    bare = outbox_headers(outbox_envelope(_row(correlation_id=None, causation_id=None)))
    assert EVENT_HEADER_CORRELATION_ID not in bare and EVENT_HEADER_CAUSATION_ID not in bare


class _Js:
    def __init__(self):
        self.calls = []

    async def publish(self, subject, payload, headers=None):
        from types import SimpleNamespace

        self.calls.append(headers)
        return SimpleNamespace(seq=len(self.calls))


class _Nc:
    def __init__(self, js):
        self._js = js

    def jetstream(self):
        return self._js


@pytest.mark.asyncio
async def test_the_publisher_merges_trace_headers_and_the_msg_id_wins():
    js = _Js()
    publish = make_jetstream_publisher(_Nc(js))
    await publish("s", b"{}", msg_id="ev-1", headers={"Nats-Msg-Id": "forged", "A": "b"})
    await publish("s", b"{}")
    assert js.calls == [{"Nats-Msg-Id": "ev-1", "A": "b"}, None]


# ── the relay: outage holds, poison counts ────────────────────────────────────


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Conn:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.executed: list[tuple[str, tuple]] = []
        self.fetch_sql: list[str] = []

    def transaction(self):
        return _Tx()

    async def execute(self, sql, *args):
        self.executed.append((" ".join(sql.split()), args))
        return "UPDATE 1"

    async def fetchval(self, sql, *args):
        return False  # processed_events: never claimed

    async def fetch(self, sql, *args):
        self.fetch_sql.append(" ".join(sql.split()))
        return self.rows


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


def _updates(conn, needle):
    return [(sql, args) for sql, args in conn.executed if needle in sql]


@pytest.mark.asyncio
async def test_an_outage_keeps_the_attempt_count_and_marks_nothing_dead(monkeypatch):
    monkeypatch.setattr(event_bus, "claim_event", lambda *a, **k: None, raising=False)
    conn = _Conn()

    async def down(subject, payload, msg_id=None, headers=None):
        raise TimeoutError("nats: timeout")

    worker = OutboxWorker(_Pool(conn), down)
    outcome = await worker._send_one(conn, _row(retry_count=2))
    assert outcome == OUTCOME_BROKER_UNAVAILABLE
    assert not _updates(conn, "retry_count = $1"), "an outage spent one of the event's attempts"
    held = _updates(conn, "BROKER_UNAVAILABLE") or _updates(conn, "last_error = $1")
    assert held and "status" not in held[0][0].split("WHERE")[0], held
    assert str(held[0][1][0]).startswith("BROKER_UNAVAILABLE"), held


@pytest.mark.asyncio
async def test_a_poison_failure_still_walks_toward_the_dead_letter(monkeypatch):
    conn = _Conn()

    async def poison(subject, payload, msg_id=None, headers=None):
        raise type("MaxPayloadError", (Exception,), {})("maximum payload exceeded")

    worker = OutboxWorker(_Pool(conn), poison, max_retries=3)
    outcome = await worker._send_one(conn, _row(retry_count=2))
    assert outcome != OUTCOME_BROKER_UNAVAILABLE
    (sql, args), *_ = _updates(conn, "retry_count = $1")
    assert args[0] == 3 and args[2] == "failed", args


@pytest.mark.asyncio
async def test_an_outage_stops_the_batch_and_gives_the_rest_back(monkeypatch):
    rows = [_row(outbox_id=i, event_id=uuid.uuid4()) for i in (1, 2, 3)]
    conn = _Conn(rows)
    calls = []

    async def down(subject, payload, msg_id=None, headers=None):
        calls.append(msg_id)
        raise ConnectionRefusedError("down")

    worker = OutboxWorker(_Pool(conn), down, poll_interval_sec=1.0, outage_pause_max_sec=4.0)
    assert await worker._process_batch() == 1
    assert len(calls) == 1, "the batch kept publishing into a dead broker"
    released = [a for s, a in _updates(conn, "outbox_id = ANY($1::bigint[]) AND claim_token = $2")]
    assert released and sorted(released[-1][0]) == [2, 3], released
    assert worker.outage_streak == 1
    pauses = []
    for _ in range(5):
        pauses.append(worker.outage_pause())
        worker.outage_streak += 1
    assert pauses == [1.0, 2.0, 4.0, 4.0, 4.0], "the outage pause is not bounded"


@pytest.mark.asyncio
async def test_a_publish_after_an_outage_resets_the_pause(monkeypatch):
    monkeypatch.setattr(event_bus, "claim_event", _noop_claim, raising=False)
    conn = _Conn([_row()])
    sent = []

    async def up(subject, payload, msg_id=None, headers=None):
        sent.append((msg_id, headers))

    worker = OutboxWorker(_Pool(conn), up)
    worker.outage_streak = 4
    assert await worker._process_batch() == 1
    assert worker.outage_streak == 0
    msg_id, headers = sent[0]
    assert msg_id == "11111111-1111-1111-1111-111111111111"
    assert headers[EVENT_HEADER_CORRELATION_ID] == "corr-1", headers


async def _noop_claim(conn, event_id):
    return None


@pytest.mark.asyncio
async def test_the_claim_query_keeps_order_per_aggregate():
    conn = _Conn([])

    async def never(*a, **k):  # pragma: no cover - nothing is claimed
        raise AssertionError

    await OutboxWorker(_Pool(conn), never)._process_batch()
    sql = conn.fetch_sql[0]
    assert "ORDER BY o.outbox_id ASC" in sql, sql
    pred = re.search(r"AND NOT EXISTS \((.*?)\)\s+AND \(", sql)
    assert pred, f"no predecessor clause: {sql}"
    clause = pred.group(1)
    for part in (
        "p.outbox_id < o.outbox_id",
        "p.status IN ('pending', 'failed')",
        "p.retry_count < $1",
        "pe.tenant_id = e.tenant_id",
        "pe.entity_type = e.entity_type",
        "pe.entity_id = e.entity_id",
    ):
        assert part in clause, f"{part} missing from the per-aggregate predecessor clause"


def test_publishers_without_a_headers_argument_still_work():
    async def old(subject, payload, msg_id=None):  # pragma: no cover - signature only
        return None

    async def new(subject, payload, msg_id=None, headers=None):  # pragma: no cover
        return None

    assert OutboxWorker(None, old)._publish_takes_headers is False
    assert OutboxWorker(None, new)._publish_takes_headers is True
    assert OutboxWorker(None, make_jetstream_publisher(_Nc(_Js())))._publish_takes_headers


# ── EventBus.emit: threads reach the database when it can store them ──────────


class _EmitConn:
    def __init__(self, takes_threads: bool):
        self.takes = takes_threads
        self.calls: list[tuple[str, tuple]] = []

    async def fetchval(self, sql, *args):
        s = " ".join(sql.split())
        self.calls.append((s, args))
        if "FROM pg_proc" in s:
            return self.takes
        return uuid.uuid4()


@pytest.mark.asyncio
@pytest.mark.parametrize("takes", [True, False])
async def test_emit_passes_the_threads_only_to_a_v315_function(monkeypatch, takes):
    monkeypatch.setattr(event_bus, "_EMIT_THREADS_STATE", None)
    conn = _EmitConn(takes)
    bus = event_bus.EventBus(pool=None, conn=conn)
    out = await bus.emit(
        event_bus.EventType.IRRIGATION_VALVE_STATE_CHANGED,
        "equipment",
        "valve-1",
        "00000000-0000-0000-0000-000000000001",
        {"state": "open"},
        correlation_id="corr-9",
        causation_id="cause-9",
    )
    assert out.was_duplicate is False
    sql, args = conn.calls[-1]
    if takes:
        assert "p_correlation_id => $10::text" in sql
        assert args[-2:] == ("corr-9", "cause-9")
    else:
        assert "p_correlation_id" not in sql and len(args) == 9
