"""Real JetStream overlap, checkpoint preservation and receipt serialization.

CI requires both dependencies; local service-free unit runs exclude this suite.
The only provider is an in-process stub; no real notification is sent.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest
from nats.js.api import ConsumerConfig, StreamConfig
from nats.js.errors import Error, NotFoundError

import nats
from shared import notification_consumers as consumers

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[1]
SUBJECT, LEGACY = consumers.SUBSCRIPTIONS[6]
TENANT = "11111111-1111-1111-1111-111111111111"


def dependency(value, name):
    if not value:
        if os.getenv("NOTIFICATION_ROLLOUT_CERTIFICATION_REQUIRED") == "1":
            pytest.fail(f"Required notification rollout dependency missing: {name}")
        pytest.skip(f"Set {name} to run real-service notification certification")
    return value


@pytest.fixture
async def broker(tmp_path):
    binary = dependency(
        os.getenv("NOTIFICATION_TEST_NATS_SERVER") or shutil.which("nats-server"),
        "NOTIFICATION_TEST_NATS_SERVER",
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with (tmp_path / "nats.log").open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [binary, "-js", "-a", "127.0.0.1", "-p", str(port), "-sd", str(tmp_path / "data")],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        clients = []

        async def connect():
            nc = await nats.connect(
                f"nats://127.0.0.1:{port}", connect_timeout=1, max_reconnect_attempts=0
            )
            clients.append(nc)
            return nc

        try:
            for _ in range(100):
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    writer.close()
                    await writer.wait_closed()
                    break
                except OSError:
                    if proc.poll() is not None:
                        pytest.fail((tmp_path / "nats.log").read_text(encoding="utf-8"))
                    await asyncio.sleep(0.02)
            nc = await connect()
            js = nc.jetstream()
            await js.add_stream(StreamConfig(name="sahool", subjects=["sahool.>"]))
            legacy = {}
            for subject, name in consumers.SUBSCRIPTIONS:
                legacy[name] = await js.subscribe(
                    subject,
                    durable=name,
                    manual_ack=True,
                    config=ConsumerConfig(ack_wait=120, max_deliver=-1),
                )
            yield SimpleNamespace(nc=nc, js=js, legacy=legacy, connect=connect)
        finally:
            for client in clients:
                await client.close()
            proc.terminate()
            await asyncio.to_thread(proc.wait, 5)


async def bind(nc, name=LEGACY, subject=SUBJECT):
    js = nc.jetstream()
    info = await js.consumer_info("sahool", consumers.queue_name(name))
    consumers.validate_queue(info.config, subject, name)
    sub = await js.subscribe_bind(
        stream="sahool", consumer=consumers.queue_name(name), config=info.config, manual_ack=True
    )
    await nc.flush()
    return sub


@pytest.mark.asyncio
async def test_overlap_replays_unacked_floor_without_changing_legacy(broker):
    old = broker.legacy[LEGACY]
    second = await broker.connect()
    with pytest.raises(Error, match="already bound"):
        await second.jetstream().subscribe(SUBJECT, durable=LEGACY, manual_ack=True)
    for index in (1, 2, 3):
        await broker.js.publish(SUBJECT, str(index).encode())
    messages = [await old.next_msg(timeout=2) for _ in range(3)]
    await messages[0].ack_sync()
    await messages[2].ack_sync()
    before = await broker.js.consumer_info("sahool", LEGACY)
    assert before.ack_floor.stream_seq == 1
    assert before.delivered.stream_seq == 3
    plan = await consumers.build_plan(broker.js)
    assert plan["consumers"][6]["start_sequence"] == 2
    await broker.js.publish(SUBJECT, b"4")  # Traffic can arrive after the plan.
    await consumers.apply_plan(broker.nc, plan)
    new = await bind(second)
    replay = [await new.next_msg(timeout=2) for _ in range(3)]
    assert [m.data for m in replay] == [b"2", b"3", b"4"]
    for msg in replay:
        await msg.ack_sync()
    # Re-applying the SAME saved plan cannot reset an advanced queue cursor.
    await consumers.apply_plan(broker.nc, plan)
    info = await broker.js.consumer_info("sahool", consumers.queue_name(LEGACY))
    assert info.ack_floor.stream_seq == 4
    after = await broker.js.consumer_info("sahool", LEGACY)
    assert after.created == before.created
    assert after.config == before.config
    assert after.ack_floor == before.ack_floor
    assert after.num_ack_pending >= 1


@pytest.mark.asyncio
async def test_queue_worker_loss_redelivers_to_survivor(broker, monkeypatch):
    # Speed up the real broker timer; production config remains 120 seconds.
    monkeypatch.setattr(consumers, "ACK_WAIT", 0.5)
    await consumers.apply_plan(broker.nc, await consumers.build_plan(broker.js))
    first = await broker.connect()
    first_sub = await bind(first)
    await broker.js.publish(SUBJECT, b"owed-after-process-loss")
    owed = await first_sub.next_msg(timeout=2)
    assert owed.metadata.num_delivered == 1
    survivor = await bind(await broker.connect())
    await first.close()  # No ACK or NAK: actual lost worker with work in flight.
    redelivered = await survivor.next_msg(timeout=3)
    assert redelivered.metadata.sequence.stream == owed.metadata.sequence.stream
    assert redelivered.metadata.num_delivered >= 2
    await redelivered.ack_sync()


@pytest.mark.asyncio
async def test_two_queue_workers_share_one_delivery(broker):
    await consumers.apply_plan(broker.nc, await consumers.build_plan(broker.js))
    workers = [await bind(await broker.connect()) for _ in range(2)]
    for i in range(12):
        await broker.js.publish(SUBJECT, str(i).encode())

    async def drain(sub):
        received = []
        while True:
            try:
                msg = await sub.next_msg(timeout=0.2)
            except nats.errors.TimeoutError:
                return received
            received.append(msg.metadata.sequence.stream)
            await msg.ack_sync()

    results = await asyncio.gather(*(drain(sub) for sub in workers))
    all_sequences = sum(results, [])
    assert len(all_sequences) == len(set(all_sequences)) == 12
    assert all(results), "Both simultaneously bound workers must receive real work"


@pytest.mark.asyncio
async def test_recreated_legacy_and_missing_history_rejected_before_writes(broker):
    plan = await consumers.build_plan(broker.js)
    await broker.js.delete_consumer("sahool", LEGACY)
    await broker.js.subscribe(SUBJECT, durable=LEGACY, manual_ack=True)
    with pytest.raises(ValueError, match="checkpoint_invalid"):
        await consumers.apply_plan(broker.nc, plan)
    with pytest.raises(NotFoundError):
        await broker.js.consumer_info("sahool", consumers.queue_name(LEGACY))
    await broker.js.publish(SUBJECT, b"history")
    await broker.js.purge_stream("sahool")
    with pytest.raises(ValueError, match="complete_stream_history"):
        await consumers.build_plan(broker.js)


@pytest.mark.asyncio
async def test_create_race_never_updates_existing_consumer(broker):
    plan = await consumers.build_plan(broker.js)

    class RacingClient:
        connected_server_version = broker.nc.connected_server_version

        def jetstream(self):
            return broker.js

        async def request(self, subject, payload, **kwargs):
            request = json.loads(payload)
            config = ConsumerConfig.from_response(request["config"])
            config.ack_wait = 999
            await broker.js.add_consumer("sahool", config)
            return await broker.nc.request(subject, payload, **kwargs)

    with pytest.raises(RuntimeError, match="consumer_create_rejected"):
        await consumers.apply_plan(RacingClient(), plan)
    info = await broker.js.consumer_info("sahool", consumers.queue_name("notif_satellite"))
    assert info.config.ack_wait == 999


@pytest.mark.asyncio
async def test_older_server_cannot_silently_ignore_create_only_action():
    client = SimpleNamespace(
        connected_server_version=SimpleNamespace(major=2, minor=9, patch=0, prerelease=""),
        request=AsyncMock(),
    )
    with pytest.raises(ValueError, match="tested_nats_2_15"):
        await consumers.apply_plan(client, {})
    client.request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"max_age": 300}, {"allow_msg_ttl": True}, {"max_msgs": 100}])
async def test_expiring_retention_is_not_a_migration_proof(broker, change):
    stream = await broker.js.stream_info("sahool")
    for key, value in change.items():
        setattr(stream.config, key, value)
    await broker.js.update_stream(stream.config)
    with pytest.raises(ValueError, match="unlimited_retention"):
        await consumers.build_plan(broker.js)


def load_agent(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "agents/notification/agent.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProbeConnection:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def fetchval(self, query):
        return 1


@pytest.mark.asyncio
async def test_ready_requires_all_provisioned_bindings_and_rejects_drift(broker):
    agent = load_agent("notification_readiness_rollout")
    agent.CONSUMER_MODE = "queue_v1"
    agent._nc = await broker.connect()
    agent._js = agent._nc.jetstream()
    agent.DB_URL = "configured-for-probe"
    agent.get_pool = AsyncMock(return_value=SimpleNamespace(acquire=ProbeConnection))
    await agent._ensure_subscriptions()
    with pytest.raises(agent.HTTPException) as exc:
        await agent.readyz()
    assert exc.value.status_code == 503
    assert len(exc.value.detail["missing"]) == 9
    with pytest.raises(NotFoundError):
        await broker.js.consumer_info("sahool", consumers.queue_name(LEGACY))
    await consumers.apply_plan(broker.nc, await consumers.build_plan(broker.js))
    await agent._ensure_subscriptions()
    assert (await agent.readyz())["status"] == "ready"
    info = await broker.js.consumer_info("sahool", consumers.queue_name(LEGACY))
    info.config.max_deliver = 1
    await broker.js.add_consumer("sahool", info.config)
    with pytest.raises(agent.HTTPException) as exc:
        await agent.readyz()
    assert exc.value.detail["missing"] == [LEGACY]
    await agent._ensure_subscriptions()
    assert LEGACY not in agent._subscriptions


@pytest.mark.asyncio
async def test_real_postgres_serializes_old_and_new_stream_receipts(broker):
    url = dependency(os.getenv("NOTIFICATION_TEST_DATABASE_URL"), "NOTIFICATION_TEST_DATABASE_URL")
    admin = await asyncpg.connect(url)
    for migration in ("v83_notification_delivery.sql", "v313_notification_delivery_claims.sql"):
        await admin.execute((ROOT / "migrations" / migration).read_text(encoding="utf-8"))
    # The receipt is written as a real restricted role, with FORCE RLS active.
    await admin.execute("CREATE ROLE notification_rollout_test NOLOGIN")
    await admin.execute("GRANT USAGE ON SCHEMA public TO notification_rollout_test")
    await admin.execute(
        "GRANT SELECT, INSERT, UPDATE ON notification_delivery TO notification_rollout_test"
    )

    async def restricted(conn):
        await conn.execute("SET ROLE notification_rollout_test")

    pool = await asyncpg.create_pool(url, min_size=2, max_size=2, setup=restricted)
    calls = []
    started, release = asyncio.Event(), asyncio.Event()
    completions = asyncio.Queue()

    async def provider():
        calls.append("stub-provider")
        started.set()
        await release.wait()
        return True

    from importlib import import_module

    owner = import_module("services.sahool-platform.api.notification_attempt_store")

    async def platform(tenant, action, body):
        """DW-01: the platform owns the receipt. Its claim and report statements run here as
        the restricted role, under the tenant's RLS (the route itself needs the platform's
        dependencies, which this broker job does not install)."""
        scope = (tenant, body["alert_key"], body["channel"])
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            if action == "claim":
                await conn.execute(owner.ENSURE_ROW_SQL, *scope, body.get("reason"))
                row = await conn.fetchrow(owner.CLAIM_SQL, *scope, 120)
                if row is not None:
                    return {
                        "claimed": True,
                        "status": row["status"],
                        "claim_token": str(row["claim_token"]),
                    }
                held = await conn.fetchrow(
                    "SELECT status, claimed_until > now() AS held FROM notification_delivery"
                    " WHERE tenant_id = $1::uuid AND alert_key = $2 AND channel = $3",
                    *scope,
                )
                return {"claimed": False, "status": held["status"], "held": bool(held["held"])}
            row = await conn.fetchrow(
                owner.REPORT_SQL, *scope, body["claim_token"], body["status"], body["error"]
            )
            assert row is not None, "the holder of the claim reports its outcome"
            return {"written": True, "status": row["status"]}

    async def handler(msg):
        agent = load_agent(f"notification_receipt_{msg.metadata.consumer}")
        agent.get_pool = AsyncMock(return_value=pool)
        agent._platform_delivery_call = platform

        async def dispatch(data):
            await agent._deliver_channel(data, "email", provider)

        agent.dispatch = dispatch
        await agent.handle_msg(msg)
        await completions.put(msg.metadata.consumer)

    try:
        await consumers.apply_plan(broker.nc, await consumers.build_plan(broker.js))
        await broker.legacy[LEGACY].unsubscribe()
        await broker.nc.flush()
        await broker.js.subscribe(SUBJECT, durable=LEGACY, cb=handler, manual_ack=True)
        second = await broker.connect()
        info = await second.jetstream().consumer_info("sahool", consumers.queue_name(LEGACY))
        await second.jetstream().subscribe_bind(
            stream="sahool",
            consumer=consumers.queue_name(LEGACY),
            config=info.config,
            cb=handler,
            manual_ack=True,
        )
        await second.flush()
        await broker.js.publish(SUBJECT, json.dumps({"tenant_id": TENANT, "user_id": "7"}).encode())
        await asyncio.wait_for(started.wait(), 5)
        # While the first generation's send is in flight, the other one finds the receipt
        # claimed (v313), does not call the provider, and leaves the message owed (nak).
        early = await asyncio.wait_for(completions.get(), 5)
        held = await admin.fetchrow(
            "SELECT status, claim_token IS NOT NULL AS claimed FROM notification_delivery"
        )
        assert dict(held) == {"status": "queued", "claimed": True}
        assert calls == ["stub-provider"]
        release.set()
        late = await asyncio.wait_for(completions.get(), 5)
        assert {early, late} == {LEGACY, consumers.queue_name(LEGACY)}
        assert calls == ["stub-provider"]
        rows = await admin.fetch("SELECT alert_key, status FROM notification_delivery")
        assert [dict(row) for row in rows] == [
            {
                "alert_key": "notification:sahool:1:user:7",
                "status": "sent",
            }
        ]
    finally:
        release.set()
        await pool.close()
        await admin.execute("DROP OWNED BY notification_rollout_test")
        await admin.execute("DROP ROLE notification_rollout_test")
        await admin.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["broker_rejects_dlq", "puback_lost", "worker_lost_before_term"])
async def test_live_dead_letter_failure_preserves_source_until_persisted(
    broker, monkeypatch, fault
):
    """Real JetStream state; only the lost PubAck/process boundary is fault-injected.

    A reject is generated by the broker's max_msg_size, not an AsyncMock. The
    ambiguous case loses the response AFTER the real server persisted the DLQ.
    Duplicate suppression here is explicitly within the stream's dedup window;
    it is not an exactly-once external-provider or unlimited replay claim.
    """
    subject = "sahool.ci.dead_letter_source"
    dlq_subject = "sahool.notification.dead_letter"
    worker = await broker.connect()
    js = worker.jetstream()
    source = await js.pull_subscribe(
        subject,
        durable="ci_dlq_source",
        config=ConsumerConfig(ack_wait=0.3, max_deliver=-1),
    )
    dlq = await broker.js.pull_subscribe(dlq_subject, durable="ci_dlq_observer")
    published = await js.publish(subject, b"not-json")
    msg = (await source.fetch(1, timeout=2))[0]
    agent = load_agent(f"notification_dlq_{fault}")
    agent._js = js
    stream = await broker.js.stream_info("sahool")

    class WorkerLost(BaseException):
        pass

    if fault == "broker_rejects_dlq":
        # Original message is small; the DLQ envelope exceeds this real broker limit.
        stream.config.max_msg_size = 32
        await broker.js.update_stream(stream.config)
        await agent.handle_msg(msg)
        assert (await broker.js.stream_info("sahool")).state.messages == 1
        stream.config.max_msg_size = -1
        await broker.js.update_stream(stream.config)
    elif fault == "puback_lost":
        publish = js.publish

        async def lose_response(*args, **kwargs):
            await publish(*args, **kwargs)
            raise nats.errors.TimeoutError("injected loss after real persistence")

        with monkeypatch.context() as scoped:
            scoped.setattr(js, "publish", lose_response)
            await agent.handle_msg(msg)
        assert (await broker.js.stream_info("sahool")).state.messages == 2
    else:

        async def lose_worker():
            raise WorkerLost()

        monkeypatch.setattr(msg, "term", lose_worker)
        with pytest.raises(WorkerLost):
            await agent.handle_msg(msg)
        await worker.close()  # Durable message must survive the actual connection loss.
        worker = await broker.connect()
        js = worker.jetstream()
        source = await js.pull_subscribe(subject, durable="ci_dlq_source")
        agent._js = js

    info = await broker.js.consumer_info("sahool", "ci_dlq_source")
    assert info.num_ack_pending == 1, "No Term/ACK may retire an uncertain source"
    assert (await broker.js.get_msg("sahool", seq=published.seq)).data == b"not-json"
    # The handler's real 30-second NAK delay is preserved, not bypassed by the test.
    retry = (await source.fetch(1, timeout=35))[0]
    assert retry.metadata.sequence.stream == published.seq
    assert retry.metadata.num_delivered >= 2
    await agent.handle_msg(retry)
    await worker.flush()
    record = (await dlq.fetch(1, timeout=2))[0]
    body = json.loads(record.data)
    assert body["source_id"] == f"sahool:{published.seq}"
    assert body["source_subject"] == subject
    assert body["payload"] == "not-json"
    assert body["reason"] == "JSONDecodeError"
    await record.ack_sync()
    for _ in range(50):
        info = await broker.js.consumer_info("sahool", "ci_dlq_source")
        if info.num_ack_pending == 0:
            break
        await asyncio.sleep(0.02)
    assert info.num_ack_pending == 0
    assert (await broker.js.stream_info("sahool")).state.messages == 2
    with pytest.raises(nats.errors.TimeoutError):
        await dlq.fetch(1, timeout=0.2)
