"""Gate B: deduplicated emit must read the actual tenant-bound outbox identity.

SQLite exercises the readback predicates, with a synthetic emit_event result.
The native PostgreSQL Gate B1 test separately covers real emit_event dedup and RLS.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

PLATFORM = Path(__file__).resolve().parents[2] / "services" / "sahool-platform"
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

from api import irrigation_execution_request_port as port_module  # noqa: E402

TENANT = "11111111-1111-1111-1111-111111111111"
PEER = "22222222-2222-2222-2222-222222222222"
EVENT = "33333333-3333-3333-3333-333333333333"
NEW_EVENT = "55555555-5555-5555-5555-555555555555"
EVAL = "44444444-4444-4444-4444-444444444444"
TYPE = "irrigation.reservation.dispatch_requested"
SUBJECT = f"sahool.events.{TYPE}"
ARGS = {
    "tenant_id": TENANT,
    "evaluation_id": EVAL,
    "reservation_ids": ["reservation-one", "reservation-two"],
    "execution_ref_type": "manual_execution",
    "execution_ref_id": "synthetic-plan",
    "correlation_id": "correlation-one",
}
PAYLOAD = {
    "evaluation_id": EVAL,
    "reservation_ids": ARGS["reservation_ids"],
    "execution_ref_type": ARGS["execution_ref_type"],
    "execution_ref_id": ARGS["execution_ref_id"],
    "state": "dispatch_requested",
    "correlation_id": ARGS["correlation_id"],
    "causation_id": EVAL,
}


class ReadbackConnection:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE events (
                event_id TEXT PRIMARY KEY, tenant_id TEXT, entity_type TEXT, entity_id TEXT,
                event_type TEXT, payload TEXT, source TEXT, actor_id TEXT, command_id TEXT
            );
            CREATE TABLE event_outbox (
                outbox_id INTEGER PRIMARY KEY, event_id TEXT, nats_subject TEXT
            );
        """)
        self.reads = 0

    def seed(
        self,
        *,
        tenant=TENANT,
        payload=PAYLOAD,
        subjects=(SUBJECT,),
        source="system",
        event_id=EVENT,
    ):
        self.db.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
            (event_id, tenant, "operation", EVAL, TYPE, json.dumps(payload), source),
        )
        self.db.executemany(
            "INSERT INTO event_outbox (event_id, nats_subject) VALUES (?, ?)",
            [(event_id, subject) for subject in subjects],
        )

    async def fetch(self, sql, *args):
        self.reads += 1
        # PostgreSQL JSONB equality is exercised by the native Gate B1 test;
        # here the identical canonical fixture JSON is compared as TEXT.
        values = {
            str(i): str(arg) if isinstance(arg, UUID) else arg for i, arg in enumerate(args, 1)
        }
        return self.db.execute(sql.replace("::jsonb", ""), values).fetchall()


@pytest.fixture
def conn():
    connection = ReadbackConnection()
    try:
        yield connection
    finally:
        connection.db.close()


def dispatch(monkeypatch, conn, emit_result, *, now=None):
    conn.emits = []

    async def emit(_conn, **kwargs):
        assert _conn is conn
        assert kwargs["tenant_id"] == TENANT and kwargs["payload"] == PAYLOAD
        conn.emits.append(kwargs)
        return emit_result

    monkeypatch.setattr(port_module, "_emit", emit)
    return asyncio.run(
        port_module.EmitEventExecutionRequestPort(now=now).request_dispatch(conn, **ARGS)
    )


def test_fresh_event_retains_actual_id(monkeypatch, conn):
    assert dispatch(monkeypatch, conn, EVENT) == EVENT
    assert len(conn.emits) == 1


def test_exact_replay_returns_original_outbox_event_id(monkeypatch, conn):
    conn.seed()
    assert dispatch(monkeypatch, conn, None) == EVENT


@pytest.mark.parametrize(
    "case", ["missing", "peer", "changed", "orphan", "topic", "duplicate", "source"]
)
def test_replay_refuses_unproven_intent(monkeypatch, conn, case):
    if case == "peer":
        conn.seed(tenant=PEER)
    elif case == "changed":
        conn.seed(payload={**PAYLOAD, "reservation_ids": ["other-reservation"]})
    elif case == "orphan":
        conn.seed(subjects=())
    elif case == "topic":
        conn.seed(subjects=("sahool.events.wrong",))
    elif case == "duplicate":
        conn.seed(subjects=(SUBJECT, "sahool.events.wrong"))
    elif case == "source":
        conn.seed(source="user")
    with pytest.raises(ValueError, match="DISPATCH_INTENT_READBACK_UNVERIFIED"):
        dispatch(monkeypatch, conn, None)


def test_next_day_retry_does_not_create_new_dispatch(monkeypatch, conn):
    conn.seed()
    # The day-scoped emit would return a new UUID, not NULL, at midnight.
    assert dispatch(monkeypatch, conn, NEW_EVENT, now=datetime(2026, 12, 13, tzinfo=UTC)) == EVENT
    assert conn.emits == []


@pytest.mark.parametrize("case", ["changed", "orphan", "duplicate_event", "source"])
def test_existing_invalid_intent_cannot_be_replaced_by_fresh_emit(monkeypatch, conn, case):
    if case == "changed":
        conn.seed(payload={**PAYLOAD, "reservation_ids": ["other-reservation"]})
    elif case == "orphan":
        conn.seed(subjects=())
    elif case == "duplicate_event":
        conn.seed()
        conn.seed(event_id=NEW_EVENT)
    else:
        conn.seed(source="user")
    with pytest.raises(ValueError, match="DISPATCH_INTENT_READBACK_UNVERIFIED"):
        dispatch(monkeypatch, conn, NEW_EVENT)
    assert conn.emits == []


def test_other_tenant_does_not_prevent_new_dispatch(monkeypatch, conn):
    conn.seed(tenant=PEER)
    assert dispatch(monkeypatch, conn, NEW_EVENT) == NEW_EVENT
    assert len(conn.emits) == 1
