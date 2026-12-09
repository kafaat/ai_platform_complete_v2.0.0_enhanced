"""The learning worker must actually start.

Found by running the worker rather than inspecting it. Every static signal was green
— the module is registered, its compose service is declared, ``--preflight`` exits
zero and prints its facts — and the process still died on startup:

    nats.js.errors.Error: nats: JetStream.Error consumer is already bound to a
    subscription

Three subjects were subscribed under one durable name, and a JetStream durable
consumer binds to exactly one subscription. The crash landed on the second loop
iteration, before the worker reached its idle loop, so it never processed an event.

These tests exercise the real ``subscribe_subjects``/``durable_for_subject`` against a
double whose single rule — one binding per durable name — was measured against
nats-server v2.10.22, not assumed: with the pre-fix code the double raises exactly
where the live server did, and with the fix all three subscriptions bind in both.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
WORKER_PATH = ROOT / "services/sahool-platform/workers/canonical_execution_learning_worker.py"


def _worker():
    spec = importlib.util.spec_from_file_location("_canonical_learning_worker", WORKER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeJetStream:
    """A JetStream double that refuses a durable name already bound to a subscription.

    That single rule is the whole server behaviour under test, and it is the behaviour
    measured live: binding a second subject to an existing durable raised
    ``consumer is already bound to a subscription`` on nats-server v2.10.22.
    """

    def __init__(self) -> None:
        self.bindings: dict[str, str] = {}
        self.configs: dict[str, object] = {}

    async def subscribe(self, subject, *, durable, cb, manual_ack, config=None):  # noqa: ARG002
        self.configs[durable] = config
        if durable in self.bindings:
            raise RuntimeError(
                "nats: JetStream.Error consumer is already bound to a subscription "
                f"(durable={durable!r} already serves {self.bindings[durable]!r})"
            )
        self.bindings[durable] = subject


async def _noop(msg):  # pragma: no cover - never invoked; subscription is what is tested
    return None


def test_the_worker_binds_every_subject_instead_of_dying_on_the_second():
    worker = _worker()
    js = FakeJetStream()

    bound = asyncio.run(
        worker.subscribe_subjects(
            js, durable_base="canonical-execution-learning-v1", callback=_noop
        )
    )

    assert set(bound) == set(worker.SUBJECTS), "every declared subject must end up subscribed"
    assert len(set(bound.values())) == len(worker.SUBJECTS), (
        "each subject needs its own durable consumer; sharing one is the startup crash"
    )
    assert js.bindings == {durable: subject for subject, durable in bound.items()}


def test_durable_names_survive_subjects_that_share_a_last_token():
    """The near-miss fix — suffixing with the last token — reinstates the crash.

    ``sahool.events.season.closed`` and a plausible ``sahool.events.irrigation.closed``
    both end in ``closed``. A last-token suffix makes them the same durable name again,
    under a name that reads as though it were distinct.
    """
    worker = _worker()
    base = "canonical-execution-learning-v1"

    a = worker.durable_for_subject(base, "sahool.events.season.closed")
    b = worker.durable_for_subject(base, "sahool.events.irrigation.closed")

    assert a != b, f"colliding durable names: {a}"


def test_durable_names_are_legal_jetstream_consumer_names():
    """Dots, wildcards and whitespace are rejected by the server, not by us."""
    worker = _worker()
    for subject in worker.SUBJECTS:
        durable = worker.durable_for_subject("canonical-execution-learning-v1", subject)
        assert re.fullmatch(r"[A-Za-z0-9_-]+", durable), f"illegal consumer name: {durable!r}"
        assert durable.startswith("canonical-execution-learning-v1-"), (
            "the operator-configured base name must remain recognisable in the consumer"
        )


def test_the_configured_base_name_is_honoured():
    """``CANONICAL_LEARNING_DURABLE`` is a compose-level knob; it must still steer."""
    worker = _worker()
    bound = asyncio.run(
        worker.subscribe_subjects(FakeJetStream(), durable_base="alt-base", callback=_noop)
    )
    assert all(d.startswith("alt-base-") for d in bound.values()), bound


@pytest.mark.parametrize("error_kind", ["different_message", "api_subclass"])
def test_handoff_does_not_retry_other_jetstream_errors(error_kind):
    from nats.js.errors import APIError, Error

    worker = _worker()
    error = (
        Error("cannot create a subscription for a consumer with a deliver group")
        if error_kind == "different_message"
        else APIError(code=400, description="consumer is already bound to a subscription")
    )

    class Refused:
        attempts = 0

        async def subscribe(self, *args, **kwargs):
            self.attempts += 1
            raise error

    js = Refused()
    with pytest.raises(type(error)) as caught:
        asyncio.run(worker.subscribe_subjects(js, durable_base="base", callback=_noop))
    assert caught.value is error and js.attempts == 1


def test_partial_cleanup_is_bounded_and_preserves_the_original_subscribe_error(monkeypatch):
    from nats.js.errors import APIError

    worker = _worker()
    monkeypatch.setattr(worker, "CLEANUP_TIMEOUT_SECONDS", 0.02)
    error = APIError(code=400, description="consumer config rejected")

    class Subscription:
        cleanup_cancelled = False

        async def unsubscribe(self):
            try:
                await asyncio.Event().wait()
            finally:
                self.cleanup_cancelled = True

    subscription = Subscription()

    class Partial:
        calls = 0

        async def subscribe(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return subscription
            raise error

    async def scenario():
        with pytest.raises(APIError) as caught:
            await asyncio.wait_for(
                worker.subscribe_subjects(Partial(), durable_base="base", callback=_noop), 0.3
            )
        assert caught.value is error and subscription.cleanup_cancelled

    asyncio.run(scenario())


def _runtime_resources(monkeypatch, worker):
    """Only external resource acquisition is replaced; run() owns their actual lifecycle."""
    import asyncpg

    import nats

    class Pool:
        acquired = False
        closed = False
        terminated = False
        close_error = None

        async def close(self):
            self.closed = True
            if self.close_error:
                raise self.close_error

        def terminate(self):
            self.terminated = True

    class Connection:
        is_closed = False
        drained = False
        drain_error = None

        def jetstream(self):
            return object()

        async def drain(self):
            self.drained = True
            if self.drain_error:
                raise self.drain_error
            self.is_closed = True

        async def close(self):
            self.is_closed = True

    pool, connection = Pool(), Connection()

    async def create_pool(*args, **kwargs):
        pool.acquired = True
        return pool

    async def connect(*args, **kwargs):
        return connection

    async def ready(*args, **kwargs):
        return {}

    monkeypatch.setenv("DATABASE_URL", "postgresql://disposable.invalid/local-test")
    monkeypatch.setattr(asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(nats, "connect", connect)
    monkeypatch.setattr(worker, "retarget_foreign_deliveries", ready)
    monkeypatch.setattr(worker, "subscribe_subjects", ready)
    return pool, connection


@pytest.mark.parametrize("failure_stage", ["connect", "retarget", "subscribe"])
def test_run_closes_acquired_resources_when_startup_fails(monkeypatch, failure_stage):
    import nats

    worker = _worker()
    pool, connection = _runtime_resources(monkeypatch, worker)
    original = RuntimeError("specific startup failure")

    async def fail(*args, **kwargs):
        raise original

    if failure_stage == "connect":
        monkeypatch.setattr(nats, "connect", fail)
    else:
        monkeypatch.setattr(
            worker,
            "retarget_foreign_deliveries" if failure_stage == "retarget" else "subscribe_subjects",
            fail,
        )
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(worker.run())
    assert caught.value is original and pool.closed
    assert connection.is_closed == (failure_stage != "connect")


def test_cleanup_failures_do_not_replace_the_startup_cause(monkeypatch):
    worker = _worker()
    pool, connection = _runtime_resources(monkeypatch, worker)
    original = RuntimeError("startup cause must survive cleanup")
    connection.drain_error = RuntimeError("drain failure")
    pool.close_error = RuntimeError("pool close failure")

    async def fail(*args, **kwargs):
        raise original

    monkeypatch.setattr(worker, "subscribe_subjects", fail)
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(worker.run())
    assert caught.value is original
    assert connection.drained and connection.is_closed and pool.closed and pool.terminated


def test_run_cancellation_during_handoff_closes_resources(monkeypatch):
    worker = _worker()
    pool, connection = _runtime_resources(monkeypatch, worker)

    async def scenario():
        entered = asyncio.Event()

        async def wait(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(worker, "subscribe_subjects", wait)
        running = asyncio.create_task(worker.run())
        await asyncio.wait_for(entered.wait(), 1)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert connection.is_closed and pool.closed

    asyncio.run(scenario())


def test_run_uses_one_deadline_for_retarget_and_subscription(monkeypatch):
    worker = _worker()
    pool, connection = _runtime_resources(monkeypatch, worker)
    monkeypatch.setenv("CANONICAL_LEARNING_HANDOFF_TIMEOUT_SECONDS", "0.1")

    async def scenario():
        subscription_completed = False

        async def retarget(*args, **kwargs):
            await asyncio.sleep(0.06)

        async def subscribe(*args, **kwargs):
            nonlocal subscription_completed
            await asyncio.sleep(0.06)
            subscription_completed = True

        monkeypatch.setattr(worker, "retarget_foreign_deliveries", retarget)
        monkeypatch.setattr(worker, "subscribe_subjects", subscribe)
        task = asyncio.create_task(worker.run())
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(task, 0.5)
        assert not task.cancelled(), "only the test's outer deadline stopped the worker"
        assert not subscription_completed, "each startup stage received a fresh budget"
        assert connection.is_closed and pool.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("budget", ["0", "-1", "nan", "inf", "-inf", "not-a-number"])
def test_invalid_handoff_budget_fails_before_acquiring_resources(monkeypatch, budget):
    worker = _worker()
    pool, connection = _runtime_resources(monkeypatch, worker)
    monkeypatch.setenv("CANONICAL_LEARNING_HANDOFF_TIMEOUT_SECONDS", budget)
    with pytest.raises(ValueError):
        asyncio.run(worker.run())
    assert not pool.acquired and not connection.drained
