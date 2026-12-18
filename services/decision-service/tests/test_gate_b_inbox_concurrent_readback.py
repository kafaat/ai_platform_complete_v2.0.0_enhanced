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


@pytest.mark.parametrize(
    ("winner", "correlation_id", "causation_id", "race"),
    [
        ("same", "corr-A", "cause-A", False),
        ("same", "corr-A", "cause-A", True),
        ("same", None, None, False),
        ("same", None, None, True),
        ("changed", "corr-A", "cause-A", False),
        ("changed", "corr-A", "cause-A", True),
        ("correlation_changed", "corr-A", "cause-A", False),
        ("correlation_changed", "corr-A", "cause-A", True),
        ("correlation_changed", None, "cause-A", False),
        ("correlation_changed", None, "cause-A", True),
        ("causation_changed", "corr-A", "cause-A", False),
        ("causation_changed", "corr-A", "cause-A", True),
        ("causation_changed", "corr-A", None, False),
        ("causation_changed", "corr-A", None, True),
        ("missing", None, None, True),
    ],
)
def test_concurrent_insert_readback(monkeypatch, winner, correlation_id, causation_id, race):
    payload = SimpleNamespace(
        evaluation_id="eval-A",
        reservation_ids=["r-A"],
        correlation_id=correlation_id,
        causation_id=causation_id,
    )
    winning_payload = SimpleNamespace(**vars(payload))
    if winner == "changed":
        winning_payload.evaluation_id = "eval-B"
    elif winner == "correlation_changed":
        winning_payload.correlation_id = None if correlation_id else "corr-B"
    elif winner == "causation_changed":
        winning_payload.causation_id = None if causation_id else "cause-B"
    winning_row = {
        "request_hash": persistence._reservation_intent_hash(
            source_event_id=EVENT, event_type=KIND, payload=winning_payload
        ),
        "inbox_id": "rdi_winner",
        "receipt_id": "rcpt_winner",
        "source_event_id": EVENT,
        "event_type": KIND,
        "dispatch_state": "received",
        "evaluation_id": winning_payload.evaluation_id,
        "execution_ref_type": None,
        "execution_ref_id": None,
        "correlation_id": winning_payload.correlation_id,
        "causation_id": winning_payload.causation_id,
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
                return None if race else winning_row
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
    assert conn.closed and conn.reads == (3 if race else 1)
    if winner == "same":
        assert result["status"] == "duplicate" and result["receipt_id"] == "rcpt_winner"
    else:
        reason = (
            "source_event_payload_mismatch"
            if winner != "missing"
            else "source_event_readback_unverified"
        )
        assert result == {"status": "conflict", "reason": reason}
