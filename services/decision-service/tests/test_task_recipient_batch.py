"""Deterministic batch scheduling; real JetStream/PG is a separate acceptance gate."""

import asyncio
import sys
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))


@pytest.mark.parametrize(
    "blocked,ready,expected,expected_idle_pulls",
    [
        (0, 30, (25, 0), 0),
        (24, 1, (1, 24), 1),
        (25, 1, (1, 25), 1),
        (75, 1, (1, 75), 1),
        (100, 1, (0, 100), 0),
    ],
)
def test_recipient_scans_past_refusals_without_acknowledging_them(
    monkeypatch, blocked, ready, expected, expected_idle_pulls
):
    import task_recipient

    import nats

    class Message:
        def __init__(self, deliverable):
            self.deliverable = deliverable
            self.acks = 0
            self.naks = []

        async def ack_sync(self, timeout):
            assert self.deliverable
            self.acks += 1

        async def nak(self, delay):
            assert not self.deliverable
            self.naks.append(delay)

    messages = [Message(False) for _ in range(blocked)] + [Message(True) for _ in range(ready)]
    pending = deque(messages)
    idle_pulls = 0

    async def fetch(batch, timeout):
        nonlocal idle_pulls
        assert batch == 1
        if not pending:
            idle_pulls += 1
            raise nats.errors.TimeoutError
        return [pending.popleft()]

    async def bind(_js):
        return SimpleNamespace(fetch=fetch)

    async def deliver(_js, msg):
        return msg.deliverable

    async def close():
        return None

    async def connect(*_args, **_kwargs):
        return SimpleNamespace(jetstream=lambda: object(), close=close)

    for key, value in {
        "DECISION_TASK_RECIPIENT_ENABLED": "1",
        "DECISION_TASK_TENANT": "00000000-0000-0000-0000-000000000001",
        "IRRIGATION_TASK_TARGET_ID": "human",
        "DECISION_TASK_STREAM": "source",
        "DECISION_TASK_CONSUMER": "recipient",
        "DECISION_TASK_INBOX": "inbox",
        "DECISION_TASK_DELIVERY_KEY": "synthetic-test-only-key",
        "NATS_URL": "nats://127.0.0.1:4222",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(nats, "connect", connect)
    monkeypatch.setattr(task_recipient, "sor_enabled", lambda: True)
    monkeypatch.setattr(task_recipient, "_production_environment", lambda: False)
    monkeypatch.setattr(
        task_recipient, "Recipient", lambda **_kwargs: SimpleNamespace(bind=bind, deliver=deliver)
    )
    result = asyncio.run(task_recipient.run_batch())
    accepted, deferred = expected
    assert result == {"accepted": accepted, "deferred": deferred}
    assert sum(m.acks for m in messages) == accepted
    assert sum(len(m.naks) for m in messages) == deferred
    assert all(not m.acks for m in messages if not m.deliverable)
    assert all(delay == 30 for m in messages for delay in m.naks)
    assert idle_pulls == expected_idle_pulls
