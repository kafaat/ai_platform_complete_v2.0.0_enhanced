"""Deterministic interleaving at the durable reservation inbox's unique-index conflict."""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import persistence  # noqa: E402

TENANT = "00000000-0000-0000-0000-0000000000b1"
EVENT = "synthetic-reservation-event"
KIND = "irrigation.reservation.dispatch_requested"


@pytest.mark.parametrize("winner", ["same", "changed", "missing"])
def test_concurrent_insert_readback(monkeypatch, winner):
    payload = SimpleNamespace(evaluation_id="eval-A", reservation_ids=["r-A"])
    winning_payload = (
        payload
        if winner == "same"
        else SimpleNamespace(evaluation_id="eval-B", reservation_ids=["r-B"])
    )
    winning_row = {
        "request_hash": persistence._reservation_intent_hash(
            source_event_id=EVENT, event_type=KIND, payload=winning_payload
        ),
        "correlation_id": None,
        "causation_id": None,
        "inbox_id": "rdi_winner",
        "receipt_id": "rcpt_winner",
        "source_event_id": EVENT,
        "event_type": KIND,
        "dispatch_state": "received",
        "evaluation_id": winning_payload.evaluation_id,
        "execution_ref_type": None,
        "execution_ref_id": None,
        "received_at": "2026-12-12T00:00:00Z",
    }

    class Connection:
        def __init__(self):
            self.reads = 0
            self.closed = False
            self.bound = False

        @asynccontextmanager
        async def transaction(self):
            yield

        async def execute(self, sql, *args):
            assert not self.bound and "set_config" in sql and args == (TENANT,)
            self.bound = True

        async def fetchrow(self, sql, *args):
            assert self.bound
            self.reads += 1
            if self.reads == 1:
                assert sql.startswith("SELECT") and args == (TENANT, EVENT)
                return None  # winner not yet committed
            if self.reads == 2:
                assert "ON CONFLICT" in sql and args[1:3] == (TENANT, EVENT)
                return None  # another delivery won the unique index
            assert self.reads == 3 and sql.startswith("SELECT") and args == (TENANT, EVENT)
            return None if winner == "missing" else winning_row

        async def close(self):
            self.closed = True

    conn = Connection()

    async def connect():
        return conn

    monkeypatch.setattr(persistence, "_connect", connect)
    result = asyncio.run(
        persistence.record_reservation_dispatch_intent(
            tenant_id=TENANT, source_event_id=EVENT, event_type=KIND, payload=payload
        )
    )
    assert conn.closed and conn.reads == 3
    if winner == "same":
        assert result["status"] == "duplicate" and result["receipt_id"] == "rcpt_winner"
    else:
        reason = (
            "source_event_payload_mismatch"
            if winner == "changed"
            else "source_event_readback_unverified"
        )
        assert result == {"status": "conflict", "reason": reason}


@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize(
    "old_correlation,old_causation,new_correlation,new_causation,expected",
    [
        ("corr-A", "cause-A", "corr-A", "cause-A", "duplicate"),
        ("corr-A", "cause-A", "corr-B", "cause-A", "conflict"),
        ("corr-A", "cause-A", "corr-A", "cause-B", "conflict"),
        (None, "cause-A", "corr-A", "cause-A", "conflict"),
        ("corr-A", "cause-A", "corr-A", None, "conflict"),
        (None, None, None, None, "duplicate"),
    ],
)
def test_replay_preserves_event_lineage(
    monkeypatch,
    concurrent,
    old_correlation,
    old_causation,
    new_correlation,
    new_causation,
    expected,
):
    fields = dict(evaluation_id="eval-A", reservation_ids=["r-A"])
    old = SimpleNamespace(**fields, correlation_id=old_correlation, causation_id=old_causation)
    new = SimpleNamespace(**fields, correlation_id=new_correlation, causation_id=new_causation)
    row = {
        "request_hash": persistence._reservation_intent_hash(
            source_event_id=EVENT, event_type=KIND, payload=old
        ),
        "correlation_id": old_correlation,
        "causation_id": old_causation,
        "inbox_id": "rdi_winner",
        "receipt_id": "rcpt_winner",
        "source_event_id": EVENT,
        "event_type": KIND,
        "dispatch_state": "received",
        "evaluation_id": old.evaluation_id,
        "execution_ref_type": None,
        "execution_ref_id": None,
        "received_at": "2026-12-12T00:00:00Z",
    }

    class Connection:
        reads = 0
        bound = False
        closed = False

        @asynccontextmanager
        async def transaction(self):
            yield

        async def execute(self, sql, *args):
            assert not self.bound and "set_config" in sql and args == (TENANT,)
            self.bound = True

        async def fetchrow(self, sql, *args):
            assert self.bound
            self.reads += 1
            if concurrent and self.reads == 1:
                assert sql.startswith("SELECT") and args == (TENANT, EVENT)
                return None
            if concurrent and self.reads == 2:
                assert "ON CONFLICT" in sql and args[1:3] == (TENANT, EVENT)
                return None
            assert sql.startswith("SELECT") and args == (TENANT, EVENT)
            return row

        async def close(self):
            self.closed = True

    conn = Connection()

    async def connect():
        return conn

    monkeypatch.setattr(persistence, "_connect", connect)
    result = asyncio.run(
        persistence.record_reservation_dispatch_intent(
            tenant_id=TENANT, source_event_id=EVENT, event_type=KIND, payload=new
        )
    )
    assert conn.closed and conn.reads == (3 if concurrent else 1)
    if expected == "duplicate":
        assert result["status"] == "duplicate" and result["receipt_id"] == "rcpt_winner"
    else:
        assert result == {"status": "conflict", "reason": "source_event_payload_mismatch"}
