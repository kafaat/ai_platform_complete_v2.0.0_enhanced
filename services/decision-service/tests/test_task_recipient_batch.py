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
    "blocked,ready,reject,expected,expected_idle_pulls",
    [
        (0, 30, False, (25, 0, 0), 0),
        (24, 1, False, (1, 24, 0), 1),
        (25, 1, True, (1, 0, 25), 1),
        (75, 1, True, (1, 0, 75), 1),
        (100, 1, False, (0, 100, 0), 0),
        (100, 1, True, (0, 0, 100), 0),
    ],
)
def test_recipient_scans_past_refusals_without_acknowledging_them(
    monkeypatch, blocked, ready, reject, expected, expected_idle_pulls
):
    import task_recipient

    import nats

    class Message:
        def __init__(self, deliverable):
            self.deliverable = deliverable
            self.acks = 0
            self.naks = []
            self.terminated = False

        async def ack_sync(self, timeout):
            assert self.deliverable
            self.acks += 1

        async def nak(self, delay):
            assert not self.deliverable
            self.naks.append(delay)

        async def term(self):
            assert not self.deliverable and reject
            self.terminated = True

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
        if msg.deliverable:
            return task_recipient.DeliveryOutcome.ACCEPTED
        disposition = task_recipient.DeliveryOutcome
        return disposition.REJECTED if reject else disposition.DEFERRED

    async def close():
        return None

    async def connect(*_args, **_kwargs):
        async def flush(timeout):
            assert timeout == 2 and reject

        return SimpleNamespace(jetstream=lambda: object(), close=close, flush=flush)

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
    accepted, deferred, rejected = expected
    assert result == {"accepted": accepted, "deferred": deferred, "rejected": rejected}
    assert sum(m.terminated for m in messages) == rejected
    assert sum(m.acks for m in messages) == accepted
    assert sum(len(m.naks) for m in messages) == deferred
    assert all(not m.acks for m in messages if not m.deliverable)
    assert all(delay == 30 for m in messages for delay in m.naks)
    assert idle_pulls == expected_idle_pulls


@pytest.mark.parametrize("standby,expected", [(True, "DEFERRED"), (False, "REJECTED")])
def test_absent_pointer_depends_on_replication_state(standby, expected):
    from task_recipient import _source_refusal

    assert _source_refusal(None, standby=standby).name == expected


@pytest.mark.parametrize(
    "change",
    [{"target_matches": False}, {"published": False}, {"field_id": None}, {"season_id": ""}],
)
def test_incomplete_or_other_target_stays_recoverable(change):
    from task_recipient import DeliveryOutcome, _source_refusal

    row = dict(target_matches=True, published=True, field_id="field", season_id="season")
    assert _source_refusal(row, standby=False) is None
    assert _source_refusal({**row, **change}, standby=False) is DeliveryOutcome.DEFERRED


@pytest.mark.parametrize(
    "payload",
    [b"{", b"null", b"[]", b"x" * 1025, b'{"tenant_id":"other","execution_request_id":"wrong"}'],
)
def test_invalid_pointer_rejected_before_any_provider_io(payload):
    import task_recipient as task

    tenant = "00000000-0000-0000-0000-000000001010"
    recipient = task.Recipient(tenant, "north", "tasks", "worker", "inbox", b"k" * 32)
    msg = SimpleNamespace(subject=task.subject(tenant), data=payload)
    assert asyncio.run(recipient.deliver(None, msg)) is task.DeliveryOutcome.REJECTED
