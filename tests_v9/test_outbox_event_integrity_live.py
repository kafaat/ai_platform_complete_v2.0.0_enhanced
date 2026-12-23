"""OUTBOX-EVENT-INTEGRITY-01 (F180-N01, P0) — events survive a broker outage, on real
PostgreSQL 16 and a real JetStream server.

The production path end to end: ``EventBus.emit`` as the restricted NOBYPASSRLS
application role (``TEST_DATABASE_URL``) ⇒ ``emit_event`` (v315) ⇒ ``event_outbox`` ⇒
``OutboxWorker`` on the schema-owner connection (the cross-tenant jobs-pool equivalent,
``TEST_DATABASE_ADMIN_URL``) ⇒ ``make_jetstream_publisher`` ⇒ the declared ``sahool`` stream.
What is stored is read back from the stream itself (``get_msg``), not from a mock.

1. two legitimate "open" events with the same payload on the same day are both recorded and
   both delivered; the same command emitted twice is one event; the stored message carries
   ``Nats-Msg-Id`` = ``event_id``, schema version, correlation and causation;
2. a crash after PubAck and before ``sent`` republishes with the same ``Nats-Msg-Id`` and the
   stream keeps one message;
3. the broker is stopped for ``OUTBOX_OUTAGE_SECONDS`` (90 s) while events are held: no row
   spends an attempt or dies; after the restart every event is delivered exactly once and
   each aggregate keeps its emission order;
4. a poison event (over the server's ``max_payload``) dead-letters with its reason while the
   other aggregates flow, and its own successor is delivered once it is dead.

The relay drains every tenant's held rows, so this module refuses a database that already
holds someone else's events: run it on a dedicated database (the CI step creates one).
``OUTBOX_EVENT_INTEGRITY_CERTIFICATION_REQUIRED=1`` turns every skip (database, broker,
client module) into a failure; it is read before any import is skipped.
"""

from __future__ import annotations

import os

REQUIRED = os.getenv("OUTBOX_EVENT_INTEGRITY_CERTIFICATION_REQUIRED") == "1"

import asyncio  # noqa: E402
import json  # noqa: E402
import shutil  # noqa: E402
import socket  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

pytestmark = [pytest.mark.integration]

if REQUIRED:
    import asyncpg

    import nats
else:
    asyncpg = pytest.importorskip("asyncpg")
    nats = pytest.importorskip("nats")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", "")
APP_DSN = os.getenv("TEST_DATABASE_URL", "")
NATS_BIN = os.getenv("NATS_SERVER_BIN") or shutil.which("nats-server")
OUTAGE_SECONDS = float(os.getenv("OUTBOX_OUTAGE_SECONDS", "90"))
MAX_RETRIES = 5  # OUTBOX_MAX_RETRIES: the dead letter the backlog signal reports


async def _why() -> str:
    if not ADMIN_DSN or not APP_DSN or ADMIN_DSN == APP_DSN:
        return "TEST_DATABASE_ADMIN_URL and a distinct restricted TEST_DATABASE_URL are required"
    if not NATS_BIN:
        return "no nats-server (NATS_SERVER_BIN)"
    try:
        admin = await asyncpg.connect(ADMIN_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001
        return f"admin database unreachable: {type(exc).__name__}"
    try:
        if await admin.fetchval("SELECT to_regclass('public.event_outbox')") is None:
            return "schema not migrated (event_outbox missing)"
        if not await admin.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'emit_event' "
            "AND 'p_correlation_id' = ANY (proargnames))"
        ):
            return "v315 not applied (emit_event takes no trace threads)"
        held = await admin.fetchval(
            "SELECT count(*) FROM event_outbox WHERE status IN ('pending','failed') "
            "AND retry_count < $1",
            MAX_RETRIES,
        )
        if held:
            return f"database holds {held} foreign outbox event(s); use a dedicated database"
    finally:
        await admin.close()
    try:
        app = await asyncpg.connect(APP_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001
        return f"restricted database role unreachable: {type(exc).__name__}"
    try:
        if await app.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ):
            return "TEST_DATABASE_URL is not a restricted (NOBYPASSRLS) role"
    finally:
        await app.close()
    return ""


_WHY = asyncio.run(_why())
if _WHY and REQUIRED:
    raise RuntimeError(f"the outbox integrity proof is required and cannot run: {_WHY}")
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _platform_path() -> None:
    for path in (str(PLATFORM), str(ROOT)):
        if path not in sys.path:
            sys.path.insert(0, path)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Broker:
    """A throw-away JetStream server; ``stop``/``start`` keep the port and the store, so a
    restart is the same broker coming back (the outage), not a new one."""

    def __init__(self, tmp: Path, *, max_payload: int | None = None):
        self.tmp = tmp
        self.port = _free_port()
        self.password = uuid.uuid4().hex
        self.conf = tmp / "nats.conf"
        lines = [
            f"listen: 127.0.0.1:{self.port}",
            f'authorization {{ user: "sahool-platform", password: "{self.password}" }}',
            f'jetstream {{ store_dir: "{tmp / "js"}" }}',
        ]
        if max_payload:
            lines.append(f"max_payload: {max_payload}")
        self.conf.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.proc: subprocess.Popen | None = None
        self.starts = 0

    @property
    def url(self) -> str:
        return f"nats://sahool-platform:{self.password}@127.0.0.1:{self.port}"

    async def start(self) -> None:
        self.starts += 1
        log = self.tmp / f"nats-{self.starts}.log"
        self.proc = subprocess.Popen(
            [NATS_BIN, "-c", str(self.conf)],
            stdout=log.open("w", encoding="utf-8"),
            stderr=subprocess.STDOUT,
        )
        for _ in range(500):
            if self.proc.poll() is not None:
                break
            if "Server is ready" in log.read_text(encoding="utf-8", errors="replace"):
                return
            await asyncio.sleep(0.02)
        raise AssertionError(log.read_text(encoding="utf-8", errors="replace"))

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(10)


class _Stack:
    """Broker + the platform's own relay pieces, connected the way ``main.py`` connects them."""

    def __init__(self, broker: _Broker):
        self.broker = broker
        self.nc = None
        self.pool = None
        self.app = None
        self.admin = None

    async def __aenter__(self):
        _platform_path()
        from shared import nats_stream_contract as contract

        await self.broker.start()
        self.nc = await nats.connect(
            self.broker.url,
            max_reconnect_attempts=-1,
            reconnect_time_wait=0.5,
            connect_timeout=3,
        )
        js = self.nc.jetstream()
        await contract.ensure_stream(js, apply=True)
        self.js = js
        self.pool = await asyncpg.create_pool(ADMIN_DSN, min_size=1, max_size=3)
        self.admin = await asyncpg.connect(ADMIN_DSN)
        self.app = await asyncpg.connect(APP_DSN)
        return self

    async def __aexit__(self, *exc):
        for closer in (
            getattr(self.nc, "close", None),
            getattr(self.pool, "close", None),
            getattr(self.admin, "close", None),
            getattr(self.app, "close", None),
        ):
            if closer is not None:
                try:
                    await asyncio.wait_for(closer(), 10)
                except Exception:  # noqa: BLE001, S110 — teardown
                    pass
        self.broker.stop()

    def worker(self, publish=None, **kw):
        from api.event_bus import OutboxWorker

        from shared.broker_url import make_jetstream_publisher

        return OutboxWorker(self.pool, publish or make_jetstream_publisher(self.nc), **kw)

    async def emit(self, tenant: str, entity_id: str, payload: dict, **kw):
        """The request path: ``EventBus.emit`` on a tenant connection of the restricted role."""
        from api.event_bus import EventBus, EventSource, EventType

        await self.app.execute("SELECT set_config('app.current_tenant', $1, false)", tenant)
        return await EventBus(pool=None, conn=self.app).emit(
            EventType.IRRIGATION_VALVE_STATE_CHANGED,
            "equipment",
            entity_id,
            tenant,
            payload,
            source=EventSource.WEB,
            **kw,
        )

    async def rows(self, tenant: str) -> list[dict]:
        return [
            dict(r)
            for r in await self.admin.fetch(
                """SELECT o.outbox_id, o.event_id, o.status, o.retry_count, o.last_error,
                          e.entity_id
                   FROM event_outbox o JOIN events e ON e.event_id = o.event_id
                   WHERE e.tenant_id = $1::uuid ORDER BY o.outbox_id""",
                tenant,
            )
        ]

    async def stored(self, tenant: str) -> list[tuple[dict, dict]]:
        """Every message the stream stored for ``tenant``, in stream order: (headers, body)."""
        info = await self.js.stream_info("sahool")
        out = []
        for seq in range(info.state.first_seq, info.state.last_seq + 1):
            try:
                msg = await self.js.get_msg("sahool", seq)
            except Exception:  # noqa: BLE001 — a deleted sequence
                continue
            body = json.loads(msg.data)
            if body.get("tenant_id") == tenant:
                out.append((dict(msg.headers or {}), body))
        return out

    async def drain(self, worker, tenant: str, *, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await worker._process_batch()
            if all(r["status"] == "sent" for r in await self.rows(tenant)):
                return
            await asyncio.sleep(0.2)
        raise AssertionError(f"not drained: {await self.rows(tenant)}")


def test_same_day_opens_are_two_events_a_command_is_one_and_the_threads_reach_nats(tmp_path):
    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant = str(uuid.uuid4())
            opened = {"state": "open", "valve_id": "valve-1"}
            first = await s.emit(tenant, "valve-1", opened, correlation_id="journey-1")
            second = await s.emit(tenant, "valve-1", opened, correlation_id="journey-1")
            assert first.event_id and second.event_id, (first, second)
            assert first.event_id != second.event_id, "a second open on the same day was dropped"

            # The same command emitted twice is the same event: one row.
            command = uuid.uuid4()
            await s.admin.execute(
                """INSERT INTO commands (command_id, command_type, actor_id, tenant_id, payload,
                                         source, status)
                   VALUES ($1, 'valve.close', 'tester', $2::uuid, '{}'::jsonb, 'web', 'succeeded')""",
                command,
                tenant,
            )
            closed = {"state": "closed", "valve_id": "valve-1"}
            c1 = await s.emit(
                tenant,
                "valve-1",
                closed,
                command_id=str(command),
                correlation_id="journey-1",
                causation_id=first.event_id,
            )
            c2 = await s.emit(tenant, "valve-1", closed, command_id=str(command))
            assert c1.event_id and c2.was_duplicate and c2.event_id is None, (c1, c2)

            await s.drain(s.worker(), tenant)
            stored = await s.stored(tenant)
            ids = [body["event_id"] for _h, body in stored]
            assert ids == [first.event_id, second.event_id, c1.event_id], ids
            for headers, body in stored:
                assert headers.get("Nats-Msg-Id") == body["event_id"], headers
                assert headers.get("Sahool-Event-Id") == body["event_id"], headers
                assert headers.get("Sahool-Schema-Version") == "1" == str(body["schema_version"])
                assert headers.get("Sahool-Correlation-Id") == "journey-1" == body["correlation_id"]
            last_headers, last_body = stored[-1]
            assert last_headers.get("Sahool-Causation-Id") == first.event_id
            assert last_body["causation_id"] == first.event_id

    asyncio.run(case())


def test_a_replay_after_puback_is_stored_once(tmp_path):
    _platform_path()
    from shared.broker_url import make_jetstream_publisher

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant = str(uuid.uuid4())
            ev = await s.emit(tenant, "valve-2", {"state": "open"})
            real = make_jetstream_publisher(s.nc)
            crashed: list[str] = []

            async def crash_after_puback(subject, payload, msg_id=None, headers=None):
                await real(subject, payload, msg_id=msg_id, headers=headers)
                if not crashed:
                    crashed.append(msg_id)
                    raise RuntimeError("crash after PubAck, before the row is marked sent")

            worker = s.worker(crash_after_puback)
            await s.drain(worker, tenant, timeout=30)
            (row,) = await s.rows(tenant)
            assert row["retry_count"] == 1, row  # the crash was attributed, then republished
            stored = await s.stored(tenant)
            assert [b["event_id"] for _h, b in stored] == [ev.event_id], (
                "the replay was stored twice: Nats-Msg-Id is not the event id"
            )

    asyncio.run(case())


def test_a_broker_outage_loses_nothing_and_recovery_keeps_order_per_aggregate(tmp_path):
    async def case():
        broker = _Broker(tmp_path)
        async with _Stack(broker) as s:
            tenant = str(uuid.uuid4())
            worker = s.worker(poll_interval_sec=0.2, outage_pause_max_sec=2.0)
            task = asyncio.create_task(worker.run())
            try:
                broker.stop()  # the outage starts before any of these events is published
                emitted: dict[str, list[str]] = {"valve-a": [], "valve-b": []}
                for i in range(4):
                    for valve in emitted:
                        ev = await s.emit(tenant, valve, {"state": "open" if i % 2 else "closed"})
                        emitted[valve].append(ev.event_id)
                started = time.monotonic()
                while time.monotonic() - started < OUTAGE_SECONDS:
                    await asyncio.sleep(5)
                    rows = await s.rows(tenant)
                    assert all(r["status"] == "pending" for r in rows), rows
                    assert all(r["retry_count"] == 0 for r in rows), (
                        f"an outage spent attempts after {time.monotonic() - started:.0f}s: {rows}"
                    )
                attempted = [r for r in await s.rows(tenant) if r["last_error"]]
                assert attempted, "the relay never tried during the outage"
                assert all(r["last_error"].startswith("BROKER_UNAVAILABLE") for r in attempted)
                assert worker.outage_streak > 0

                await broker.start()  # recovery
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    if all(r["status"] == "sent" for r in await s.rows(tenant)):
                        break
                    await asyncio.sleep(0.5)
                rows = await s.rows(tenant)
                assert all(r["status"] == "sent" and r["retry_count"] == 0 for r in rows), rows
            finally:
                worker.stop()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            stored = await s.stored(tenant)
            ids = [b["event_id"] for _h, b in stored]
            assert sorted(ids) == sorted(e for v in emitted.values() for e in v), (
                f"lost or duplicated after the outage: {ids}"
            )
            for valve, expected in emitted.items():
                got = [b["event_id"] for _h, b in stored if b["entity_id"] == valve]
                assert got == expected, f"{valve} out of order after recovery: {got}"

    asyncio.run(case())


def test_a_poison_event_dead_letters_with_its_reason_and_the_rest_flow(tmp_path):
    _platform_path()
    from api.event_bus import outbox_backlog

    async def case():
        async with _Stack(_Broker(tmp_path, max_payload=4096)) as s:
            tenant = str(uuid.uuid4())
            poison = await s.emit(tenant, "valve-p", {"state": "open", "blob": "x" * 8000})
            after = await s.emit(tenant, "valve-p", {"state": "closed"})
            others = [await s.emit(tenant, "valve-q", {"state": s_}) for s_ in ("open", "closed")]
            worker = s.worker()

            # The other aggregate flows while the poison is still retrying.
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                await worker._process_batch()
                rows = {str(r["event_id"]): r for r in await s.rows(tenant)}
                if all(rows[o.event_id]["status"] == "sent" for o in others):
                    break
                await asyncio.sleep(0.2)
            rows = {str(r["event_id"]): r for r in await s.rows(tenant)}
            assert all(rows[o.event_id]["status"] == "sent" for o in others), rows
            assert rows[poison.event_id]["retry_count"] < MAX_RETRIES, "nothing flowed meanwhile"
            assert rows[after.event_id]["status"] == "pending", "order: successor overtook"

            # The poison dies with its reason; then its successor is delivered. Five attempts
            # behind a 2-4-8-16-32 s backoff take about a minute.
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                await worker._process_batch()
                rows = {str(r["event_id"]): r for r in await s.rows(tenant)}
                if rows[after.event_id]["status"] == "sent":
                    break
                await asyncio.sleep(0.5)
            dead = rows[poison.event_id]
            assert (dead["status"], dead["retry_count"]) == ("failed", MAX_RETRIES), dead
            assert "MaxPayload" in (dead["last_error"] or ""), dead
            assert rows[after.event_id]["status"] == "sent", rows
            dlq = await worker.list_dead_letter(s.admin)
            assert any(d["event_id"] == poison.event_id for d in dlq["sample"]), dlq
            backlog = await outbox_backlog(s.admin, flag_enabled=True)
            assert backlog["dead_letter"] >= 1 and backlog["held"] == 0, backlog

            stored = [b["event_id"] for _h, b in await s.stored(tenant)]
            assert poison.event_id not in stored
            assert sorted(stored) == sorted([after.event_id, *(o.event_id for o in others)])

    asyncio.run(case())
