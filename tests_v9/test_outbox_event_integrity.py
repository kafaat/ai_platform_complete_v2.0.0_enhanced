"""OUTBOX-EVENT-INTEGRITY-01 (F180-N01) — event identity, trace threads and outage survival.

Pure witnesses only: text of v318, the claim statement the relay sends, the decision taken on
a failed publish, the order rule inside a batch, the wire envelope and the publisher's reading
of the broker's answers. Nothing here stands in for the database: what PostgreSQL and
JetStream really do is measured in ``test_outbox_event_integrity_live.py``.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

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
    OUTCOME_SKIPPED,
    OUTCOME_SUBJECT_HELD,
    OutboxWorker,
    failure_disposition,
    outbox_envelope,
    outbox_headers,
)

from shared import broker_url  # noqa: E402
from shared.broker_url import (  # noqa: E402
    InvalidEventSubjectError,
    SubjectNotCoveredError,
    SubjectUnconfirmedError,
    broker_unavailable,
    is_event_subject,
    make_jetstream_publisher,
)

V318 = ROOT / "migrations" / "v318_event_identity_and_trace_threads.sql"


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


# ── v318: identity is a command id, never a day ───────────────────────────────


def _v318_function_body() -> str:
    text = V318.read_text(encoding="utf-8")
    body = text[text.index("CREATE OR REPLACE FUNCTION emit_event") :]
    return "\n".join(line.split("--", 1)[0] for line in body.splitlines())


def test_v318_dedup_key_is_derived_from_the_command_id_and_no_date():
    body = _v318_function_body()
    assignment = re.search(r"v_dedup_key\s*:=(.*?);", body, re.S)
    assert assignment, "v318 no longer assigns v_dedup_key"
    expr = assignment.group(1)
    assert "p_command_id" in expr, expr
    for forbidden in ("to_char", "occurred_at", "date", "now()", "v_payload_hash"):
        assert forbidden not in expr.lower(), f"dedup key depends on {forbidden}: {expr}"
    assert re.search(r"IF\s+p_command_id\s+IS\s+NOT\s+NULL", body), (
        "without a command id there must be no emit-side dedup key"
    )
    # One command may cause several events of one type on one entity: what tells them apart
    # (the transition's target) is part of the identity.
    assert "COALESCE(':' || p_dedup_scope, '')" in expr, expr
    trigger = body[body.index("FUNCTION trg_lifecycle_transition_emit_event()") :]
    assert "p_dedup_scope => NEW.lifecycle_id::text || ':' || NEW.to_stage::text" in trigger


def test_v318_stores_the_threads_and_keeps_one_signature_per_name():
    text = V318.read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS correlation_id" in text
    assert "ADD COLUMN IF NOT EXISTS causation_id" in text
    body = _v318_function_body()
    assert "p_correlation_id TEXT DEFAULT NULL" in body
    assert "p_causation_id   TEXT DEFAULT NULL" in body
    # emit_event keeps v18's exact 9-argument signature (a wrapper), so a re-run that
    # re-creates v18's form can never leave two overloads of one name (C-F180-03 N3).
    wrapper = text[text.index("CREATE OR REPLACE FUNCTION emit_event(") :]
    assert "p_occurred_at   TIMESTAMPTZ DEFAULT NULL\n) RETURNS UUID" in wrapper
    assert "RETURN emit_event_with_threads(" in wrapper
    drop = text[text.index("DO $$") : text.index("CREATE OR REPLACE FUNCTION emit_event_with")]
    assert "proname = 'emit_event'" in drop and "DROP FUNCTION" in drop
    assert "proname = 'emit_event_with_threads'" in drop, "an 11-argument draft would survive"
    assert text.index("DO $$") < text.index("CREATE OR REPLACE FUNCTION emit_event(")


def test_v318_indexes_the_held_rows_by_aggregate_and_writes_the_key():
    text = V318.read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS aggregate_key" in text
    idx = re.search(
        r"CREATE INDEX IF NOT EXISTS idx_event_outbox_live_aggregate\s+ON event_outbox "
        r"\(aggregate_key, outbox_id\)\s+WHERE status IN \('pending', 'failed'\)",
        text,
    )
    assert idx, "no partial index on the held rows by aggregate"
    body = _v318_function_body()
    assert "INSERT INTO event_outbox (event_id, nats_subject, aggregate_key)" in body


def test_v318_is_one_transaction_with_a_bounded_wait_for_its_locks():
    """Live: test_v318_that_cannot_take_its_locks_changes_nothing_and_can_run_again."""
    lines = [ln.split("--", 1)[0].strip() for ln in V318.read_text(encoding="utf-8").splitlines()]
    code = [ln for ln in lines if ln]
    assert code[0] == "BEGIN;" and code[-1] == "COMMIT;", (code[0], code[-1])
    assert code[1] == "SET LOCAL lock_timeout = '15s';", code[1]
    assert code.count("BEGIN;") == code.count("COMMIT;") == 1 and "ROLLBACK;" not in code


def test_v318_refuses_an_event_type_that_is_not_a_dotted_name():
    body = _v318_function_body()
    check = body.index("EVENT_TYPE_INVALID")
    assert "p_event_type !~ '^[a-z][a-z0-9_]*(\\.[a-z0-9_]+)+$'" in body
    assert check < body.index("INSERT INTO events")


def test_v318_is_in_the_manifest_and_the_runner_before_the_final_hardening():
    manifest = [
        ln
        for ln in (ROOT / "migrations" / "MANIFEST.txt").read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    assert manifest.index(V318.name) < manifest.index("v240_converge_first_pass_schema.sql")
    runner = (ROOT / "scripts_v9" / "run_migrations.sql").read_text(encoding="utf-8")
    assert f"\\i migrations/{V318.name}" in runner
    assert runner.index(V318.name) < runner.index("v206_rls_final_hardening.sql")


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
        self.calls.append(headers)
        return SimpleNamespace(stream="sahool", seq=len(self.calls))


class _Nc:
    def __init__(self, js):
        self._js = js

    def jetstream(self):
        return self._js


@pytest.mark.asyncio
async def test_the_publisher_merges_trace_headers_and_the_msg_id_wins():
    js = _Js()
    publish = make_jetstream_publisher(_Nc(js))
    subject = "sahool.events.field.created"
    await publish(subject, b"{}", msg_id="ev-1", headers={"Nats-Msg-Id": "forged", "A": "b"})
    await publish(subject, b"{}")
    assert js.calls == [{"Nats-Msg-Id": "ev-1", "A": "b"}, None]


# ── a failed publish: outage holds, the event's own failure counts ────────────


def test_an_outage_is_held_and_spends_no_attempt():
    for retries in (0, 2, 4):
        assert failure_disposition(TimeoutError("nats: timeout"), retries, 5) is None
        assert failure_disposition(ConnectionRefusedError("down"), retries, 5) is None


def test_a_poison_failure_still_walks_toward_the_dead_letter():
    poison = _named("MaxPayloadError")
    assert [failure_disposition(poison, n, 5) for n in range(5)] == [
        (1, "pending"),
        (2, "pending"),
        (3, "pending"),
        (4, "pending"),
        (5, "failed"),
    ]


def test_an_uncovered_subject_is_held_and_never_counted():
    """The declared stream takes every event subject: one the live stream refuses is a topology
    fault. Counting it dead-lettered healthy events once the fault outlived the attempts."""
    uncovered = SubjectNotCoveredError("SUBJECT_NOT_COVERED: the sahool stream does not take x")
    assert [failure_disposition(uncovered, n, 5) for n in range(5)] == [None] * 5
    assert not broker_unavailable(uncovered), "it would pause the whole relay"


def test_a_subject_that_is_not_an_event_subject_still_dies():
    invalid = InvalidEventSubjectError("SUBJECT_INVALID: 'x' is not an event subject")
    assert failure_disposition(invalid, 0, 5) == (1, "pending")
    assert failure_disposition(invalid, 4, 5) == (5, "failed")


def test_the_outage_pause_doubles_and_is_bounded():
    worker = OutboxWorker(None, _noop, poll_interval_sec=1.0, outage_pause_max_sec=4.0)
    pauses = []
    for streak in range(6):
        worker.outage_streak = streak
        pauses.append(worker.outage_pause())
    assert pauses == [0.0, 1.0, 2.0, 4.0, 4.0, 4.0]


def test_a_refused_subject_is_checked_again_after_a_bounded_doubling_pause(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(event_bus, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    worker = OutboxWorker(None, _noop, poll_interval_sec=1.0, outage_pause_max_sec=4.0)
    for pause in (1.0, 2.0, 4.0, 4.0, 4.0):
        worker._hold_subject("sahool.events.a.b")
        clock[0] += pause - 0.01
        assert worker.subjects_on_hold() == ["sahool.events.a.b"], pause
        clock[0] += 0.02
        assert worker.subjects_on_hold() == [], f"not checked again after {pause}s"


async def _noop(subject, payload, msg_id=None, headers=None):  # pragma: no cover
    return None


# ── order inside one batch ────────────────────────────────────────────────────


class _Batch(OutboxWorker):
    """The relay's batch rule with each row's outcome scripted: no database, no broker."""

    def __init__(self, outcomes):
        super().__init__(None, _noop)
        self.outcomes = outcomes
        self.attempted: list[int] = []
        self.released: list[int] = []

    async def _send_one(self, lent, row, claim_token=None):
        self.attempted.append(row["outbox_id"])
        return self.outcomes.get(row["outbox_id"], OUTCOME_PUBLISHED)

    async def _release_unattempted(self, rows, claim_token):
        self.released.extend(r["outbox_id"] for r in rows)


def _batch_of(*entities):
    return [_row(outbox_id=n, entity_id=e) for n, e in enumerate(entities, start=1)]


def test_an_outage_stops_the_batch_and_gives_the_rest_back():
    relay = _Batch({1: OUTCOME_BROKER_UNAVAILABLE})
    assert asyncio.run(relay._send_batch(_batch_of("a", "b", "a"), "tok")) == 1
    assert relay.attempted == [1], "the batch kept publishing into a dead broker"
    assert sorted(relay.released) == [2, 3]
    assert relay.outage_streak == 1


def test_rows_held_back_before_an_outage_are_given_back_with_the_rest():
    """Without them their aggregate stays leased to this relay until the lease runs out."""
    relay = _Batch({1: None, 3: OUTCOME_BROKER_UNAVAILABLE})
    assert asyncio.run(relay._send_batch(_batch_of("a", "a", "b", "c"), "tok")) == 3
    assert relay.attempted == [1, 3]
    assert sorted(relay.released) == [2, 4]


def test_a_refused_subject_holds_its_own_events_and_their_aggregates_only():
    """Row 1 is refused: 2 is the same subject elsewhere, 3 follows 1, 5 follows 2. The other
    aggregate flows and the relay is not paused."""
    rows = _batch_of("a", "b", "a", "c", "b")
    for row in (rows[0], rows[1]):
        row["nats_subject"] = "sahool.events.equipment.created"
    relay = _Batch({1: OUTCOME_SUBJECT_HELD})
    relay.outage_streak = 3
    asyncio.run(relay._send_batch(rows, "tok"))
    assert relay.attempted == [1, 4]
    assert relay.released == [2, 3, 5]
    assert relay.subjects_on_hold() == ["sahool.events.equipment.created"]
    assert relay.outage_streak == 0, "the stream answered, so this is no outage"

    relay.outcomes = {}
    asyncio.run(relay._send_batch(rows[:1], "tok"))
    assert relay.subjects_on_hold() == [], "a delivered subject stayed on hold"


def test_a_refused_subject_alone_ends_the_outage_pause():
    """The stream answered. Without a delivered row beside it, nothing else resets the pause,
    and the relay kept sleeping up to 15 s between batches as if the broker were down."""
    relay = _Batch({1: OUTCOME_SUBJECT_HELD})
    relay.outage_streak = 3
    asyncio.run(relay._send_batch(_batch_of("a"), "tok"))
    assert relay.outage_streak == 0 and relay.outage_pause() == 0.0


class _Asked:
    """A publisher that can say which subjects the stream does not take, and counts the asking."""

    def __init__(self):
        self.answer = None
        self.asked: list[list[str]] = []

    async def __call__(self, subject, payload, msg_id=None, headers=None):  # pragma: no cover
        raise AssertionError("a held subject was published to check it")

    async def uncovered(self, subjects):
        self.asked.append(list(subjects))
        return self.answer


class _Silent(_Asked):
    """The stream never answers, and the relay may try one subject anyway."""

    def __init__(self):
        super().__init__()
        self.tried: list[str] = []

    def try_anyway(self, subject):
        self.tried.append(subject)


class _Renewals(OutboxWorker):
    """The recheck's decisions only: which subjects would it mark again in the database?"""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.renewed: list[list[str]] = []

    async def _renew_hold_marks(self, subjects):
        self.renewed.append(subjects)


def test_held_subjects_are_checked_with_one_question_and_never_by_publishing(monkeypatch):
    """Five hundred held subjects cost one request per check. No answer keeps them held and says
    nothing new; an answer that takes some of them releases those and renews the others."""
    clock = [100.0]
    monkeypatch.setattr(event_bus, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    ask = _Asked()
    worker = _Renewals(None, ask, poll_interval_sec=1.0, outage_pause_max_sec=15.0)
    subjects = sorted(f"sahool.events.a.b{n}" for n in range(500))
    for subject in subjects:
        worker._hold_subject(subject)

    asyncio.run(worker._recheck_held_subjects())
    assert ask.asked == [], "asked before the pause was over"
    clock[0] += 1.0
    assert worker.subjects_on_hold() == subjects, "a subject was let go without an answer"
    asyncio.run(worker._recheck_held_subjects())
    assert ask.asked == [subjects] and worker.renewed == []
    assert worker.subjects_on_hold() == subjects, "no answer released the subjects"

    ask.answer = frozenset(subjects[:-1])
    clock[0] += 1.0
    asyncio.run(worker._recheck_held_subjects())
    assert len(ask.asked) == 2 and worker.renewed == [subjects[:-1]]
    assert worker.subjects_on_hold() == subjects[:-1]

    ask.answer = frozenset()
    waited = 0.0
    while worker.subjects_on_hold() and waited < 60:
        clock[0] += 0.5
        waited += 0.5
        asyncio.run(worker._recheck_held_subjects())
    assert waited <= 15.0, f"released {waited}s after the stream was corrected"
    assert len(ask.asked) == 3 and len(worker.renewed) == 1


def test_without_an_answer_one_held_subject_at_a_time_is_tried(monkeypatch):
    """A refused trial ends the turn for all of them for one interval, a delivered one lets the
    next follow at once, and a subject with nothing to send passes its turn on."""
    clock = [100.0]
    monkeypatch.setattr(event_bus, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    publish = _Silent()
    worker = _Renewals(None, publish, poll_interval_sec=1.0, outage_pause_max_sec=15.0)
    names = [f"sahool.events.a.b{n}" for n in range(4)]
    for name in names:
        worker._hold_subject(name)

    def on_trial():
        asyncio.run(worker._recheck_held_subjects())
        worker._choose_trial()
        return [n for n in names if n not in worker.subjects_on_hold()]

    assert on_trial() == [], "tried before the stream failed to answer"
    clock[0] += 1.0
    assert on_trial() == [names[0]] and publish.asked == [names]
    worker._last_batch = worker.batch_size
    assert on_trial() == [names[0]], "a full batch of older events cost it its turn"
    worker._last_batch = 0
    assert on_trial() == [names[1]], "a subject with nothing to send kept the turn"

    worker._hold_subject(names[1])  # refused
    clock[0] += 14.9
    assert on_trial() == [], "a second trial within the interval"
    clock[0] += 0.1
    assert on_trial() == [names[2]]
    del worker._held_subjects[names[2]]  # delivered
    names.remove(names[2])
    assert on_trial() == [names[2]], "the next one waited after a delivery"
    worker._hold_subject(names[2])
    clock[0] += 15.0
    assert on_trial() == [names[0]], "not the least recently tried"
    assert len(publish.asked) <= 1 + 31 / 2 and worker.renewed == []

    publish.answer = frozenset(names)  # the stream answers again: no more trials
    clock[0] += 15.0
    worker._hold_subject(names[0])
    assert on_trial() == [] and worker.renewed == [names]


def test_an_unconfirmed_subject_waits_alone_and_does_not_hide_an_outage():
    """The other rows of the batch go out, its own wait; it proves nothing about the broker, so
    the outage pause is not reset by it."""
    relay = _Batch({1: event_bus.OUTCOME_SUBJECT_UNCONFIRMED})
    relay.outage_streak = 4
    assert asyncio.run(relay._send_batch(_batch_of("a"), "tok")) == 1
    assert relay.outage_streak == 4 and len(relay.subjects_on_hold()) == 1


def test_the_marks_are_renewed_between_slow_publishes(monkeypatch):
    """A batch of slow acknowledgements must not put the check off past the marks' life."""
    clock = [0.0]
    monkeypatch.setattr(event_bus, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    ask = _Asked()
    ask.answer = frozenset({"sahool.events.x.held"})

    class _Slow(_Renewals):
        renewed_at: list[float] = []

        async def _send_one(self, conn, row, token):
            clock[0] += 1.2
            return event_bus.OUTCOME_PUBLISHED

        async def _release_unattempted(self, rows, token):
            assert not rows

        async def _renew_hold_marks(self, subjects):
            self.renewed_at.append(clock[0])

    worker = _Slow(None, ask, poll_interval_sec=1.0, outage_pause_max_sec=15.0)
    worker._hold_subject("sahool.events.x.held")
    asyncio.run(worker._send_batch(_batch_of(*(f"e{n}" for n in range(100))), "tok"))
    at = worker.renewed_at
    assert max(b - a for a, b in zip(at, at[1:], strict=False)) <= 15.0 + 1.2 and at[-1] > 100


def test_the_pause_between_checks_grows_to_its_bound_and_stays_there(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(event_bus, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    ask = _Asked()
    ask.answer = frozenset({"sahool.events.a.b"})
    worker = _Renewals(None, ask, poll_interval_sec=1.0, outage_pause_max_sec=15.0)
    worker._hold_subject("sahool.events.a.b")
    at = []
    while clock[0] < 80:
        before = len(ask.asked)
        asyncio.run(worker._recheck_held_subjects())
        at += [clock[0]] * (len(ask.asked) - before)
        clock[0] += 1.0
    gaps = [b - a for a, b in zip([0.0, *at], at, strict=False)]
    assert gaps[:4] == [1.0, 2.0, 4.0, 8.0] and set(gaps[4:]) == {15.0}, gaps
    # The mark outlives two missed checks and dies before the alert's two minutes.
    assert 2 * 15.0 < event_bus.OUTBOX_SUBJECT_HOLD_FRESH_SECONDS < 120.0


def test_a_publish_after_an_outage_resets_the_pause():
    relay = _Batch({})
    relay.outage_streak = 4
    assert asyncio.run(relay._send_batch(_batch_of("a"), "tok")) == 1
    assert relay.outage_streak == 0


@pytest.mark.parametrize("outcome", [None, "failed"], ids=["lease lost", "failed attempt"])
def test_a_row_not_delivered_holds_back_the_rest_of_its_aggregate_in_the_batch(outcome):
    """``None`` is what ``_send_one`` returns for a failed attempt and for a lost lease: in
    both cases a later event of the aggregate must not be published by this batch."""
    relay = _Batch({1: outcome})
    assert asyncio.run(relay._send_batch(_batch_of("a", "a", "b", "a"), "tok")) == 4
    assert relay.attempted == [1, 3], "a successor overtook a row that was not delivered"
    assert relay.released == [2, 4]


def test_an_event_already_delivered_does_not_hold_back_its_aggregate():
    relay = _Batch({1: OUTCOME_SKIPPED})
    asyncio.run(relay._send_batch(_batch_of("a", "a"), "tok"))
    assert relay.attempted == [1, 2] and relay.released == []


# ── the claim statement ───────────────────────────────────────────────────────


@pytest.mark.parametrize("keyed", [True, False])
def test_the_claim_takes_only_a_ready_prefix_of_each_aggregate(keyed):
    sql = " ".join(event_bus._outbox_claim_sql(keyed, False).split())
    held = sql[sql.index("WITH held AS (") : sql.index("), prefix AS (")]
    assert "WHERE o.status IN ('pending', 'failed') AND o.retry_count < $1" in held, held
    assert "o.lease_until IS NULL OR o.lease_until <= NOW()" in held
    # A row of a held subject is not ready: it and its successors wait, and take no batch place.
    assert "AND NOT (o.nats_subject = ANY ($6::text[])) AS ready" in held
    from_events = "e.tenant_id::text || ':' || e.entity_type || ':' || e.entity_id"
    if keyed:
        # A row whose key was never written (an emitter in flight across v318) is read with
        # the key v318 would have written, so it keeps its place in the aggregate.
        assert f"COALESCE(o.aggregate_key, (SELECT {from_events} FROM events e " in held
        assert "JOIN events" not in held, "the keyed claim must not read the events history"
    else:
        assert f"{from_events} AS aggregate" in held
    prefix = sql[sql.index("), prefix AS (") : sql.index("), pick AS MATERIALIZED (")]
    assert "count(*) FILTER (WHERE NOT ready) OVER ( PARTITION BY aggregate" in prefix
    assert "ORDER BY outbox_id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW" in prefix
    assert "WHERE blocked = 0 ORDER BY outbox_id LIMIT $2" in sql
    # A row that another session holds is counted against itself and its successors.
    tail = sql[sql.index("FOR UPDATE OF o SKIP LOCKED") :]
    assert "count(*) FILTER (WHERE l.outbox_id IS NULL) OVER ( PARTITION BY p.aggregate" in tail
    assert ") AS missing FROM pick p LEFT JOIN locked l" in tail


def test_the_claim_is_bounded_and_serialised_before_it_reads_the_held_rows():
    code = inspect.getsource(OutboxWorker._process_batch)
    order = [
        code.index("async with conn.transaction():"),
        code.index("_OUTBOX_CLAIM_BOUNDS_SQL,"),
        code.index("await conn.fetchval(_OUTBOX_CLAIM_LOCK_SQL)"),
        code.index("await self._claimable_ids(conn)"),
        code.index("SET claim_token = $1"),
        code.index("e.payload, e.occurred_at"),
    ]
    assert order == sorted(order), "the claim reads before it is serialised and bounded"
    bounds = " ".join(event_bus._OUTBOX_CLAIM_BOUNDS_SQL.split())
    for name in ("idle_in_transaction_session_timeout", "statement_timeout", "lock_timeout"):
        assert re.search(rf"set_config\('{name}', \$\d::text, true\)", bounds), name
    # A waiting relay outlives a hung one, or it would give up just before the lock is freed.
    assert event_bus.OUTBOX_CLAIM_IDLE_TIMEOUT_MS < event_bus.OUTBOX_CLAIM_LOCK_TIMEOUT_MS


# ── the publisher: whose fault is a missing PubAck? ───────────────────────────


class _SilentJs:
    """JetStream that never acknowledges; ``described`` is how it answers STREAM.INFO."""

    def __init__(self, failure, described):
        self.failure = failure
        self.described = described
        self.asked: list[str] = []

    async def publish(self, subject, payload, headers=None):
        raise self.failure

    async def stream_info(self, name):
        self.asked.append(name)
        if self.described == "silent":
            await asyncio.sleep(30)
        if isinstance(self.described, Exception):
            raise self.described
        return SimpleNamespace(config=SimpleNamespace(name=name, subjects=self.described))


_NO_RESPONSE = _named("NoStreamResponseError")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [_NO_RESPONSE, TimeoutError("nats: timeout")])
@pytest.mark.parametrize(
    "described,uncovered",
    [
        (["sahool.dlq.>", "sahool.events.irrigation.>"], True),
        (["sahool.events.field.created", "sahool.events.*"], True),
        (["sahool.>"], False),
        (["sahool.events.field.*"], False),
        (_named("NotFoundError"), False),
        (_named("ServiceUnavailableError"), False),
        (_named("Error"), False),
        ("silent", False),
        ([], False),
        (None, False),
    ],
    ids=[
        "excluded",
        "excluded by token count",
        "covered",
        "covered by a wildcard token",
        "stream missing",
        "jetstream away",
        "permission or other error",
        "no answer",
        "no subjects",
        "subjects unknown",
    ],
)
async def test_the_publisher_tells_an_uncovered_subject_from_an_outage(
    monkeypatch, failure, described, uncovered
):
    """Only the ``sahool`` stream saying "I exist and I do not take this subject" holds that
    subject alone. Every other answer, or none, is an outage: the whole relay waits."""
    monkeypatch.setattr(broker_url, "STREAM_INFO_TIMEOUT_SECONDS", 0.05)
    js = _SilentJs(failure, described)
    publish = make_jetstream_publisher(_Nc(js))
    with pytest.raises(Exception) as caught:
        await publish("sahool.events.field.updated", b"{}", msg_id="e")
    assert js.asked == ["sahool"], "coverage is asked of the stream itself, nothing else"
    assert isinstance(caught.value, SubjectNotCoveredError) is uncovered, caught.value
    assert broker_unavailable(caught.value) is not uncovered


@pytest.mark.asyncio
async def test_a_silent_stream_costs_seconds_not_the_lease():
    """With the shipped bound: a relay waiting for a description that never comes would hold its
    batch past the 60 s lease, and another relay would publish the same rows again."""
    publish = make_jetstream_publisher(_Nc(_SilentJs(_NO_RESPONSE, "silent")))
    with pytest.raises(Exception) as caught:
        await asyncio.wait_for(publish("sahool.events.field.updated", b"{}"), timeout=5)
    assert type(caught.value).__name__ == "NoStreamResponseError", caught.value


@pytest.mark.parametrize(
    "subject,valid",
    [
        ("sahool.events.field.created", True),
        ("sahool.events.irrigation.valve.state_changed", True),
        ("sahool.events.x", True),
        ("sahool.events", False),
        ("sahool.eventsx.field", False),
        ("sahool.soil.recorded", False),
        ("other.events.field.created", False),
        ("sahool.events.", False),
        ("sahool.events..created", False),
        ("sahool.events.*", False),
        ("sahool.events.field.>", False),
        ("sahool.events.field created", False),
        ("sahool.events.field\r\nPUB x", False),
        ("sahool.events.field\tcreated", False),
        ("sahool.events.field\x00", False),
        ("sahool.events.field\x1bcreated", False),
        ("sahool.events.\x7f", False),
        ("sahool.events.field\u200b.created", False),
        ("", False),
    ],
)
def test_what_an_event_subject_is(subject, valid):
    assert is_event_subject(subject) is valid


def test_every_event_type_of_the_catalogue_gives_a_subject_the_declared_stream_takes():
    """Why an uncovered event subject can only be the stream's fault."""
    from shared.nats_stream_contract import STREAM_SPEC, _subject_covered

    subjects = [f"sahool.events.{t.value}" for t in event_bus.EventType]
    assert len(subjects) > 50
    assert [s for s in subjects if not is_event_subject(s)] == []
    assert [s for s in subjects if not _subject_covered(STREAM_SPEC["subjects"], s)] == []


@pytest.mark.asyncio
async def test_a_subject_that_is_no_event_subject_never_reaches_the_broker():
    js = _Js()
    with pytest.raises(InvalidEventSubjectError, match="SUBJECT_INVALID"):
        await make_jetstream_publisher(_Nc(js))("sahool.events.a b", b"{}")
    assert js.calls == []


@pytest.mark.asyncio
async def test_a_failure_that_is_the_events_own_asks_the_broker_nothing():
    js = _SilentJs(_named("MaxPayloadError"), ["sahool.>"])
    with pytest.raises(Exception) as caught:
        await make_jetstream_publisher(_Nc(js))("sahool.events.x.y", b"{}")
    assert type(caught.value).__name__ == "MaxPayloadError" and js.asked == []


# ── the publisher: which stream took it? ──────────────────────────────────────


class _AckJs(_SilentJs):
    """JetStream whose publish is acknowledged by ``taken_by``."""

    def __init__(self, taken_by, described):
        super().__init__(None, described)
        self.taken_by = taken_by
        self.published: list[str] = []

    async def publish(self, subject, payload, headers=None):
        self.published.append(subject)
        return SimpleNamespace(stream=self.taken_by, seq=9)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "described",
    [["sahool.events.field.>"], ["sahool.>"], _named("NotFoundError"), []],
    ids=["narrowed", "covers it again", "missing", "a mirror"],
)
async def test_an_ack_from_another_stream_is_not_a_delivery(described):
    """Held for that subject, whatever ``sahool`` says of itself: no attempt, never ``sent``."""
    publish = make_jetstream_publisher(_Nc(_AckJs("capture", described)))
    with pytest.raises(SubjectNotCoveredError, match="stream 'capture' took") as caught:
        await publish("sahool.events.equipment.created", b"{}")
    assert str(caught.value).startswith(event_bus.SUBJECT_HOLD_REASON)
    assert failure_disposition(caught.value, 4, 5) is None


@pytest.mark.asyncio
async def test_one_wrong_ack_keeps_the_other_excluded_subjects_out_of_the_wrong_stream():
    js = _AckJs("capture", ["sahool.events.field.>"])
    publish = make_jetstream_publisher(_Nc(js))
    for subject in ("sahool.events.equipment.created", "sahool.events.alert.created"):
        with pytest.raises(SubjectNotCoveredError):
            await publish(subject, b"{}")
    assert js.published == ["sahool.events.equipment.created"], js.published


@pytest.mark.asyncio
async def test_the_stream_the_ack_must_name_is_the_configured_one(monkeypatch):
    """A renamed stream is renamed in one place: the contract's ``STREAM_NAME``."""
    from shared import nats_stream_contract

    monkeypatch.setattr(nats_stream_contract, "STREAM_NAME", "sahool-v2")
    subject = "sahool.events.field.created"
    await make_jetstream_publisher(_Nc(_AckJs("sahool-v2", ["sahool.>"])))(subject, b"{}")
    with pytest.raises(SubjectNotCoveredError):
        await make_jetstream_publisher(_Nc(_AckJs("sahool", ["sahool.>"])))(subject, b"{}")


@pytest.mark.asyncio
async def test_a_subject_known_to_be_excluded_is_asked_about_not_published():
    """The first refusal teaches the publisher what the stream takes. After it an excluded
    subject costs one request and a covered one costs nothing."""
    js = _AckJs("sahool", ["sahool.events.field.>"])
    publish = make_jetstream_publisher(_Nc(js))
    held = ["sahool.events.equipment.created", "sahool.events.alert.created"]
    assert await publish.uncovered([*held, "sahool.events.field.created"]) == frozenset(held)
    assert js.asked == ["sahool"], "one question for all the subjects"

    await publish("sahool.events.field.created", b"{}")
    assert js.asked == ["sahool"], "a covered subject asked again"
    with pytest.raises(SubjectNotCoveredError):
        await publish(held[0], b"{}")
    assert js.published == ["sahool.events.field.created"] and len(js.asked) == 2

    js.described = ["sahool.>"]
    await publish(held[0], b"{}")
    assert js.published[-1] == held[0]
    assert await publish.uncovered(held) == frozenset()


async def test_a_stream_that_is_gone_takes_none_of_the_held_subjects():
    """ "No such stream" is an answer, so the held subjects stay marked, and it excludes nothing
    of its own: the acknowledgement says who took the event."""
    js = _AckJs("sahool", ["sahool.events.field.>"])
    publish = make_jetstream_publisher(_Nc(js))
    held = ["sahool.events.equipment.created", "sahool.events.alert.created"]
    assert await publish.uncovered(held) == frozenset(held)
    js.described = _named("NotFoundError")
    assert await publish.uncovered(held) == frozenset(held)
    assert await publish.uncovered([]) is None
    await publish(held[0], b"{}")
    assert js.published == [held[0]]


async def test_a_stream_that_cannot_be_read_stops_only_the_subjects_it_excluded():
    """The remembered list may be out of date. It holds the subjects it excludes, without an
    outage and without asking again before each; one tried anyway is judged by its ack."""
    js = _AckJs("sahool", ["sahool.events.field.>"])
    publish = make_jetstream_publisher(_Nc(js))
    held = ["sahool.events.equipment.created", "sahool.events.alert.created"]
    assert await publish.uncovered(held) == frozenset(held)
    js.described = _named("TimeoutError")
    assert await publish.uncovered(held) is None
    asked = len(js.asked)
    for subject in held:
        with pytest.raises(SubjectUnconfirmedError) as caught:
            await publish(subject, b"{}")
        assert not broker_unavailable(caught.value)
        assert not str(caught.value).startswith(event_bus.SUBJECT_HOLD_REASON)
    await publish("sahool.events.field.created", b"{}")
    assert js.published == ["sahool.events.field.created"] and len(js.asked) == asked

    publish.try_anyway(held[0])
    await publish(held[0], b"{}")
    await publish(held[0], b"{}")  # sahool acknowledged it: no longer excluded
    assert js.published[1:] == [held[0]] * 2
    with pytest.raises(SubjectUnconfirmedError):
        await publish(held[1], b"{}")
    js.described = ["sahool.events.field.>"]  # a new description outweighs the old ack
    assert await publish.uncovered(held) == frozenset(held)


def test_publishers_without_a_headers_argument_still_work():
    async def old(subject, payload, msg_id=None):  # pragma: no cover - signature only
        return None

    async def new(subject, payload, msg_id=None, headers=None):  # pragma: no cover
        return None

    assert OutboxWorker(None, old)._publish_takes_headers is False
    assert OutboxWorker(None, new)._publish_takes_headers is True
    assert OutboxWorker(None, make_jetstream_publisher(_Nc(_Js())))._publish_takes_headers
