"""OUTBOX-EVENT-INTEGRITY-01 (F180-N01, P0) — events survive a broker outage, on real
PostgreSQL 16 and a real JetStream server.

The production path end to end: ``EventBus.emit`` as the restricted NOBYPASSRLS
application role (``TEST_DATABASE_URL``) ⇒ ``emit_event`` (v318) ⇒ ``event_outbox`` ⇒
``OutboxWorker`` on the schema-owner connection (the cross-tenant jobs-pool equivalent,
``TEST_DATABASE_ADMIN_URL``) ⇒ ``make_jetstream_publisher`` ⇒ the declared ``sahool`` stream.
What is stored is read back from the stream itself (``get_msg``), not from a mock.

Identity: two legitimate "open" events on one day are two events, one command emitted twice is
one, one command that causes two transitions is two; an idempotent route that writes nothing
emits nothing. Delivery: a crash after PubAck is stored once; a 90 s broker outage
(``OUTBOX_OUTAGE_SECONDS``) and a ``sahool`` stream that is away while other streams exist lose
nothing and spend no attempt; a stream narrowed for longer than every attempt
(``OUTBOX_NARROWED_SECONDS``, 100 s) holds the events it stopped taking and nothing else, however
many subjects they have and whoever else listens; an event another stream acknowledged is not
sent; a poison event and a subject that is no event subject dead-letter with their reason while the rest
flow, also with the platform's own permissions from ``nats/nats.conf``. Order per aggregate holds with two relays, a lost lease, a locked row,
a row without its aggregate key and a relay hung inside its claim, whose delay to the others is
bounded. v318 fills the key of the held rows, leaves nothing behind when it cannot take its
locks, and the code still works on a database without it.

The relay drains every tenant's held rows, so this module refuses a database that already
holds someone else's events: run it on a dedicated database (the CI step creates one). Under
pytest-xdist each worker has a dedicated database of its own, ``<name>_gw0``, ``<name>_gw1``...
(copies of the prepared one, made by the CI step), and its own range of broker ports.
``OUTBOX_EVENT_INTEGRITY_CERTIFICATION_REQUIRED=1`` turns every skip (database, broker,
client module) into a failure; it is read before any import is skipped.
"""

from __future__ import annotations

import os

REQUIRED = os.getenv("OUTBOX_EVENT_INTEGRITY_CERTIFICATION_REQUIRED") == "1"

import asyncio  # noqa: E402
import contextlib  # noqa: E402
import itertools  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import signal  # noqa: E402
import socket  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
import types  # noqa: E402
import uuid  # noqa: E402
from pathlib import Path  # noqa: E402
from urllib.parse import urlsplit  # noqa: E402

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
WORKER = os.getenv("PYTEST_XDIST_WORKER", "")


def _worker_dsn(name: str) -> str:
    """The DSN of ``name``, or under xdist the same DSN on this worker's own database."""
    parts = urlsplit(os.getenv(name, ""))
    return parts._replace(path=f"{parts.path}_{WORKER}").geturl() if WORKER else parts.geturl()


ADMIN_DSN = _worker_dsn("TEST_DATABASE_ADMIN_URL")
APP_DSN = _worker_dsn("TEST_DATABASE_URL")
NATS_BIN = os.getenv("NATS_SERVER_BIN") or shutil.which("nats-server")
OUTAGE_SECONDS = float(os.getenv("OUTBOX_OUTAGE_SECONDS", "90"))
#: Well past the minute in which five attempts of the backoff used to dead-letter an event.
NARROWED_SECONDS = float(os.getenv("OUTBOX_NARROWED_SECONDS", "100"))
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
            "SELECT EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'emit_event_with_threads' "
            "AND 'p_dedup_scope' = ANY (proargnames))"
        ):
            return "v318 not applied (no emit_event_with_threads with a dedup scope)"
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


#: A port a broker gave up for its outage must still be free when it comes back: under xdist each
#: worker takes its ports from a range of its own, below the kernel's ephemeral ports.
_WORKER_PORTS = itertools.count(20000 + 1000 * int(WORKER.removeprefix("gw") or 0))


def _free_port() -> int:
    while True:
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", next(_WORKER_PORTS) if WORKER else 0))
            except OSError:
                continue
            return sock.getsockname()[1]


def _block(text: str, opening: str) -> str:
    """The brace-balanced block of a nats.conf that starts with ``opening``."""
    start = text.index("\n" + opening) + 1
    depth = 0
    for at in range(start, len(text)):
        depth += {"{": 1, "}": -1}.get(text[at], 0)
        if depth == 0 and text[at] == "}":
            return text[start : at + 1]
    raise AssertionError(f"unbalanced block: {opening}")


class _Broker:
    """A throw-away JetStream server; ``stop``/``start`` keep the port and the store, so a
    restart is the same broker coming back (the outage), not a new one.

    ``repo_permissions`` runs the ``authorization`` block of ``nats/nats.conf`` as it is, plus
    one test-only administrator that owns the streams; the relay then connects as
    ``sahool-platform`` with the permissions the platform really has."""

    def __init__(
        self, tmp: Path, *, max_payload: int | None = None, repo_permissions: bool = False
    ):
        self.tmp = tmp
        self.port = _free_port()
        self.password = uuid.uuid4().hex
        self.conf = tmp / "nats.conf"
        self.env = dict(os.environ)
        self.admin_user = "sahool-platform"
        authorization = f'authorization {{ user: "sahool-platform", password: "{self.password}" }}'
        if repo_permissions:
            self.admin_user = "test-admin"
            text = (ROOT / "nats" / "nats.conf").read_text(encoding="utf-8")
            authorization = _block(text, "authorization {").replace(
                "users: [",
                f'users: [\n {{ user: "test-admin", password: "{self.password}", permissions: '
                '{ publish: ">", subscribe: ">" } }',
                1,
            )
            for name in set(re.findall(r"\$(NATS_\w+_PASSWORD)", authorization)):
                self.env[name] = "p" + uuid.uuid4().hex
            self.env["NATS_PLATFORM_PASSWORD"] = "p" + self.password
        self.platform_password = ("p" if repo_permissions else "") + self.password
        self.restricted = repo_permissions
        lines = [
            f"listen: 127.0.0.1:{self.port}",
            authorization,
            f'jetstream {{ store_dir: "{tmp / "js"}" }}',
        ]
        if max_payload:
            lines.append(f"max_payload: {max_payload}")
        self.conf.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.proc: subprocess.Popen | None = None
        self.starts = 0

    @property
    def url(self) -> str:
        return f"nats://{self.admin_user}:{self.password}@127.0.0.1:{self.port}"

    @property
    def platform_url(self) -> str:
        return f"nats://sahool-platform:{self.platform_password}@127.0.0.1:{self.port}"

    async def start(self) -> None:
        self.starts += 1
        log = self.tmp / f"nats-{self.starts}.log"
        self.proc = subprocess.Popen(
            [NATS_BIN, "-c", str(self.conf)],
            stdout=log.open("w", encoding="utf-8"),
            stderr=subprocess.STDOUT,
            env=self.env,
        )
        for _ in range(500):
            if self.proc.poll() is not None:
                break
            if "Server is ready" in log.read_text(encoding="utf-8", errors="replace"):
                return
            await asyncio.sleep(0.02)
        raise AssertionError(log.read_text(encoding="utf-8", errors="replace"))

    def deny_stream_info(self) -> None:
        """A config reload that takes the ``STREAM.INFO.sahool`` grant away: from now on that
        question is dropped without a word, and publishing goes on as before."""
        text = self.conf.read_text(encoding="utf-8")
        assert self.restricted and "$JS.API.STREAM.INFO.sahool" in text
        self.conf.write_text(
            text.replace("$JS.API.STREAM.INFO.sahool", "$JS.API.STREAM.INFO.nothing"),
            encoding="utf-8",
        )
        self.proc.send_signal(signal.SIGHUP)

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(10)


class _Stack:
    """Broker + the platform's own relay pieces, connected the way ``main.py`` connects them."""

    def __init__(self, broker: _Broker):
        self.broker = broker
        self.nc = None
        self.relay_nc = None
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
        self.relay_nc = self.nc
        if self.broker.restricted:
            self.relay_nc = await nats.connect(
                self.broker.platform_url,
                max_reconnect_attempts=-1,
                reconnect_time_wait=0.5,
                connect_timeout=3,
                inbox_prefix="_INBOX_sahool-platform",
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
            getattr(self.relay_nc, "close", None),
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

        return OutboxWorker(self.pool, publish or make_jetstream_publisher(self.relay_nc), **kw)

    @contextlib.asynccontextmanager
    async def running(self, *workers):
        tasks = [asyncio.create_task(w.run()) for w in workers]
        try:
            yield
        finally:
            for w in workers:
                w.stop()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def settled(self, tenant: str, want, *, timeout: float) -> list[dict]:
        """The tenant's rows once ``want(rows)`` holds, or as they are after ``timeout``."""
        deadline = time.monotonic() + timeout
        while True:
            rows = await self.rows(tenant)
            if want(rows) or time.monotonic() > deadline:
                return rows
            await asyncio.sleep(0.1)

    async def discard(self, tenant: str) -> None:
        """Marks what a test leaves held as delivered: the next test needs an empty backlog."""
        await self.admin.execute(
            "UPDATE event_outbox o SET status = 'sent' FROM events e "
            "WHERE e.event_id = o.event_id AND e.tenant_id = $1::uuid",
            tenant,
        )

    async def emit(self, tenant: str, entity_id: str, payload: dict, *, event="", **kw):
        """The request path: ``EventBus.emit`` on a tenant connection of the restricted role."""
        from api.event_bus import EventBus, EventSource, EventType

        await self.app.execute("SELECT set_config('app.current_tenant', $1, false)", tenant)
        return await EventBus(pool=None, conn=self.app).emit(
            EventType[event or "IRRIGATION_VALVE_STATE_CHANGED"],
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
                          o.last_attempt_at, o.created_at, o.sent_at, o.claim_token,
                          e.entity_id, e.payload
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

            # The emitter writes the key itself: the backfill of v318 only sees older rows.
            keys = await s.admin.fetch(
                "SELECT o.aggregate_key FROM event_outbox o JOIN events e USING (event_id) "
                "WHERE e.tenant_id = $1::uuid",
                tenant,
            )
            assert [r["aggregate_key"] for r in keys] == [f"{tenant}:equipment:valve-1"] * 3, keys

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


@pytest.fixture
def short_backoff(monkeypatch):
    """The five attempts in seconds instead of a minute; the rule under test is unchanged."""
    _platform_path()
    from api import event_bus

    monkeypatch.setattr(event_bus, "OUTBOX_BACKOFF_BASE_SECONDS", 0.25)


def test_a_poison_event_dead_letters_with_its_reason_and_the_rest_flow(tmp_path, short_backoff):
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

            # The poison dies with its reason; then its successor is delivered.
            deadline = time.monotonic() + 60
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


def test_two_relays_with_failures_keep_order_per_aggregate(tmp_path, monkeypatch):
    """C-F180-03 M2: two relays claim concurrently while every seventh publish fails with an
    event-specific error. Without the per-aggregate prefix (or with two claimers taking
    different stretches of one aggregate) later events overtake earlier ones."""
    _platform_path()
    from api import event_bus

    from shared.broker_url import make_jetstream_publisher

    monkeypatch.setattr(event_bus, "OUTBOX_BACKOFF_BASE_SECONDS", 0.05)

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant = str(uuid.uuid4())
            emitted: dict[str, list[str]] = {}
            for n in range(20):
                for a in range(10):
                    ev = await s.emit(tenant, f"valve-{a}", {"n": n})
                    emitted.setdefault(f"valve-{a}", []).append(ev.event_id)
            real = make_jetstream_publisher(s.nc)
            calls = {"n": 0}

            async def flaky(subject, payload, msg_id=None, headers=None):
                calls["n"] += 1
                if calls["n"] % 7 == 0:
                    raise ValueError("transient encode failure")
                await asyncio.sleep(0.005)
                await real(subject, payload, msg_id=msg_id, headers=headers)

            workers = [
                s.worker(flaky, batch_size=5, poll_interval_sec=0.05, max_retries=50)
                for _ in range(2)
            ]
            tasks = [asyncio.create_task(w.run()) for w in workers]
            try:
                deadline = time.monotonic() + 120
                while time.monotonic() < deadline:
                    if all(r["status"] == "sent" for r in await s.rows(tenant)):
                        break
                    await asyncio.sleep(0.2)
            finally:
                for w in workers:
                    w.stop()
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            rows = await s.rows(tenant)
            assert all(r["status"] == "sent" for r in rows), rows
            assert calls["n"] > 200, "no failure was injected"
            stored = await s.stored(tenant)
            ids = [b["event_id"] for _h, b in stored]
            assert len(ids) == len(set(ids)) == 200, "an event was lost or stored twice"
            for valve, expected in emitted.items():
                got = [b["event_id"] for _h, b in stored if b["entity_id"] == valve]
                assert got == expected, f"{valve} out of order with two relays"

    asyncio.run(case())


def test_an_uncovered_subject_waits_an_invalid_one_dies_and_the_rest_flow(tmp_path, short_backoff):
    """With the platform's own permissions: the ``sahool`` stream exists and does not take the
    subject. STREAM.NAMES and STREAM.LIST are denied to this credential, so a check that needs
    them never answers and stalls every healthy event behind a timeout. The uncovered events, six
    full batches older than anything else, take no place in the claim; a row whose subject is no
    event subject at all walks to the dead letter and frees its aggregate."""

    async def case():
        async with _Stack(_Broker(tmp_path, repo_permissions=True)) as s:
            await s.js.delete_stream("sahool")
            await s.js.add_stream(name="sahool", subjects=["sahool.events.irrigation.>"])
            tenant = str(uuid.uuid4())
            waiting = [
                (await s.emit(tenant, f"pump-{n}", {"n": n}, event="EQUIPMENT_CREATED")).event_id
                for n in range(300)
            ]
            waiting.append((await s.emit(tenant, "pump-0", {"state": "open"})).event_id)
            invalid = await s.emit(tenant, "valve-i", {"n": 0})
            await s.admin.execute(
                "UPDATE event_outbox SET nats_subject = 'sahool.events.no subject' "
                "WHERE event_id = $1::uuid",
                invalid.event_id,
            )
            after_invalid = await s.emit(tenant, "valve-i", {"n": 1})
            worker = s.worker(poll_interval_sec=0.1)
            async with s.running(worker):
                for n in range(40):
                    await s.emit(tenant, f"valve-{n}", {"n": n})
                    await asyncio.sleep(0.25)
                rows = await s.settled(
                    tenant,
                    lambda rs: sum(r["status"] == "pending" for r in rs) == len(waiting),
                    timeout=20,
                )
            by_id = {str(r["event_id"]): r for r in rows}
            held = [by_id.pop(e) for e in waiting]
            assert all((r["status"], r["retry_count"]) == ("pending", 0) for r in held), held
            assert all(r["claim_token"] is None for r in held), "a held row stayed leased"
            tried = [r["last_error"] for r in held if r["last_error"]]
            assert tried and all(e.startswith("SUBJECT_NOT_COVERED") for e in tried), tried
            assert len(tried) < 20, f"{len(tried)} rows were tried one by one"
            assert worker.outage_streak == 0, "an uncovered subject paused the relay"
            dead = by_id.pop(invalid.event_id)
            assert (dead["status"], dead["retry_count"]) == ("failed", MAX_RETRIES), dead
            assert "SUBJECT_INVALID" in (dead["last_error"] or ""), dead
            assert by_id.pop(after_invalid.event_id)["status"] == "sent", rows
            assert len(by_id) == 40 and all(r["status"] == "sent" for r in by_id.values()), rows
            delays = sorted(
                (r["sent_at"] - r["created_at"]).total_seconds() for r in by_id.values()
            )
            print(f"healthy delay p50 {delays[20]:.2f}s max {delays[-1]:.2f}s")  # noqa: T201
            assert delays[-1] < 1.5, (
                f"healthy events waited behind the uncovered ones: {delays[-5:]}"
            )
            await s.discard(tenant)

    asyncio.run(case())


@pytest.mark.parametrize("repo_permissions", [False, True], ids=["admin", "repo-permissions"])
def test_a_missing_stream_beside_another_one_holds_the_backlog_and_loses_nothing(
    tmp_path, repo_permissions
):
    """The ``sahool`` stream is away for two seconds while another stream exists: an outage of
    the topology. Reading "streams exist and none covers the subject" as the events' own fault
    dead-lettered the whole healthy backlog in that gap."""

    async def case():
        async with _Stack(_Broker(tmp_path, repo_permissions=repo_permissions)) as s:
            await s.js.add_stream(name="other", subjects=["other.>"])
            await s.js.delete_stream("sahool")
            tenant = str(uuid.uuid4())
            emitted: dict[str, list[str]] = {}
            for n in range(200):
                ev = await s.emit(tenant, f"valve-{n % 10}", {"n": n})
                emitted.setdefault(f"valve-{n % 10}", []).append(ev.event_id)
            worker = s.worker(poll_interval_sec=0.2, outage_pause_max_sec=1.0)
            async with s.running(worker):
                await asyncio.sleep(2.0)
                rows = await s.rows(tenant)
                assert all((r["status"], r["retry_count"]) == ("pending", 0) for r in rows), rows
                await s.js.add_stream(name="sahool", subjects=["sahool.>"])
                rows = await s.settled(
                    tenant, lambda rs: all(r["status"] == "sent" for r in rs), timeout=30
                )
            assert all((r["status"], r["retry_count"]) == ("sent", 0) for r in rows), rows
            stored = await s.stored(tenant)
            assert len(stored) == 200
            for valve, expected in emitted.items():
                assert [b["event_id"] for _h, b in stored if b["entity_id"] == valve] == expected

    asyncio.run(case())


def test_a_stream_narrowed_for_longer_than_every_attempt_holds_and_loses_nothing(tmp_path):
    """The owner's condition: a healthy event is not dead-lettered by a transient outage. The
    stream's subjects are narrowed for ``NARROWED_SECONDS`` and corrected. Every valid event type
    fits the declared ``sahool.>``, so the events it stops taking are held, not blamed: no attempt
    is spent for any duration, their aggregates keep their order, and everything else flows."""
    _platform_path()
    from api.event_bus import outbox_backlog

    async def case():
        async with _Stack(_Broker(tmp_path, repo_permissions=True)) as s:
            await s.js.update_stream(name="sahool", subjects=["sahool.events.irrigation.>"])
            tenant = str(uuid.uuid4())
            emitted: dict[str, list[str]] = {}
            blocked: set[str] = set()

            async def emit(entity, *, uncovered=False):
                ev = await s.emit(
                    tenant, entity, {"n": len(emitted)}, event="EQUIPMENT_CREATED" * uncovered
                )
                emitted.setdefault(entity, []).append(ev.event_id)
                return ev.event_id

            # 60 events: 5 aggregates the stream takes, 5 whose third and later events wait
            # behind one it does not take.
            for n in range(6):
                for a in range(5):
                    await emit(f"valve-{a}")
                    event_id = await emit(f"pump-{a}", uncovered=n in (2, 4))
                    if n >= 2:
                        blocked.add(event_id)
            assert sum(map(len, emitted.values())) == 60 and len(blocked) == 20

            workers = [s.worker(poll_interval_sec=0.2) for _ in range(2)]
            async with s.running(*workers):
                started = time.monotonic()
                while (elapsed := time.monotonic() - started) < NARROWED_SECONDS:
                    await emit("valve-0")
                    await asyncio.sleep(5)
                    rows = {str(r["event_id"]): r for r in await s.rows(tenant)}
                    wrong = [
                        r
                        for r in rows.values()
                        if r["retry_count"]
                        or r["status"] != ("pending" if str(r["event_id"]) in blocked else "sent")
                    ]
                    assert not wrong, f"after {elapsed:.0f}s of narrowed subjects: {wrong}"
                delays = [
                    (rows[e]["sent_at"] - rows[e]["created_at"]).total_seconds()
                    for e in emitted["valve-0"][6:]
                ]
                assert max(delays) < 1.5, f"healthy events waited behind the held ones: {delays}"
                reasons = {r["last_error"] for r in rows.values() if r["last_error"]}
                assert reasons and all(r.startswith("SUBJECT_NOT_COVERED") for r in reasons), (
                    reasons
                )
                assert all(w.outage_streak == 0 for w in workers), "one subject paused the relay"
                backlog = await outbox_backlog(s.admin, flag_enabled=True)
                # The uncovered rows themselves (two per pump), not what waits behind them.
                assert (backlog["held"], backlog["held_subject_not_covered"]) == (20, 10), backlog
                assert backlog["dead_letter"] == 0, backlog

                await s.js.update_stream(name="sahool", subjects=["sahool.>"])
                rows = await s.settled(
                    tenant, lambda rs: all(r["status"] == "sent" for r in rs), timeout=40
                )
            assert all((r["status"], r["retry_count"]) == ("sent", 0) for r in rows), rows
            assert all(r["last_error"] is None for r in rows), rows
            assert (await outbox_backlog(s.admin, flag_enabled=True))[
                "held_subject_not_covered"
            ] == 0
            stored = await s.stored(tenant)
            assert len(stored) == len(rows) == sum(map(len, emitted.values()))
            for entity, expected in emitted.items():
                got = [b["event_id"] for _h, b in stored if b["entity_id"] == entity]
                assert got == expected, f"{entity} lost, duplicated or out of order: {got}"

    asyncio.run(case())


#: Twelve event types outside ``sahool.events.irrigation.>``.
_UNCOVERED = (
    *("FIELD_CREATED", "FIELD_UPDATED", "FIELD_DELETED", "SEASON_CREATED", "SEASON_CLOSED"),
    *("ALERT_CREATED", "TASK_CREATED", "FARM_CREATED", "EQUIPMENT_CREATED", "AI_SUGGESTION"),
    *("WEATHER_RAIN", "HARVEST_LOT_CREATED"),
)


@pytest.mark.parametrize("watched", [True, False], ids=["core-subscriber", "no-subscriber"])
def test_healthy_events_flow_whatever_the_number_of_uncovered_subjects(tmp_path, watched):
    """With anyone subscribed to ``sahool.events.>`` the broker sends no "no responders", so a
    publish the stream does not cover waits out its 5 s timeout. Twelve such subjects, each tried
    again every 15 s, took every batch: 0 of 199 healthy events were sent in 100 s. The relay may
    pay that timeout once for a narrowing; after it, it asks the stream and publishes nothing."""

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            await s.js.update_stream(name="sahool", subjects=["sahool.events.irrigation.>"])
            tried: list[str] = []

            async def seen(msg):
                if not msg.subject.startswith("sahool.events.irrigation."):
                    tried.append(msg.subject)

            if watched:
                await s.nc.subscribe("sahool.events.>", cb=seen)
            tenant = str(uuid.uuid4())
            waiting: dict[str, list[str]] = {}
            for n in range(5):
                for a, event in enumerate(_UNCOVERED):
                    ev = await s.emit(tenant, f"pump-{a}", {"n": n}, event=event)
                    waiting.setdefault(f"pump-{a}", []).append(ev.event_id)
            healthy = [
                (await s.emit(tenant, f"valve-{n % 20}", {"n": n})).event_id for n in range(199)
            ]
            worker = s.worker(poll_interval_sec=0.2)
            started = time.monotonic()
            async with s.running(worker):

                def flowing(rs):
                    return sum(r["status"] == "sent" for r in rs) == len(healthy)

                rows = await s.settled(tenant, flowing, timeout=100)
                backlog_s = time.monotonic() - started
                sent = {str(r["event_id"]) for r in rows if r["status"] == "sent"}
                print(f"{len(sent)} of 199 healthy sent after {backlog_s:.1f}s")  # noqa: T201
                assert sent == set(healthy), f"{len(sent)} of 199 sent after {backlog_s:.0f}s"
                assert backlog_s < 30, backlog_s

                # Past several checks of the held subjects: they cost the others nothing.
                late = []
                while time.monotonic() - started < backlog_s + 35:
                    late.append((await s.emit(tenant, "valve-0", {"n": len(late)})).event_id)
                    await asyncio.sleep(0.5)
                rows = await s.settled(
                    tenant,
                    lambda rs: sum(r["status"] == "sent" for r in rs) == 199 + len(late),
                    timeout=10,
                )
                by_id = {str(r["event_id"]): r for r in rows}
                delays = sorted(
                    (by_id[e]["sent_at"] - by_id[e]["created_at"]).total_seconds()
                    for e in late
                    if by_id[e]["sent_at"]
                )
                assert len(delays) == len(late), "a late healthy event was never sent"
                print(f"late healthy delay max {delays[-1]:.2f}s")  # noqa: T201
                assert delays[-1] < 2.0, delays[-5:]
                held = [by_id[e] for ids in waiting.values() for e in ids]
                assert all((r["status"], r["retry_count"]) == ("pending", 0) for r in held), held
                assert len(worker.subjects_on_hold()) == len(_UNCOVERED)
                if watched:
                    assert len(tried) == 1, f"uncovered subjects were published: {tried}"

                await s.js.update_stream(name="sahool", subjects=["sahool.>"])
                corrected = time.monotonic()
                rows = await s.settled(
                    tenant, lambda rs: all(r["status"] == "sent" for r in rs), timeout=40
                )
                recovery_s = time.monotonic() - corrected
            print(f"held events delivered {recovery_s:.1f}s after the correction")  # noqa: T201
            assert all((r["status"], r["retry_count"]) == ("sent", 0) for r in rows), rows
            assert recovery_s < 25, f"recovered after {recovery_s:.0f}s"
            stored = await s.stored(tenant)
            assert len(stored) == len(rows) == 60 + 199 + len(late)
            for entity, expected in waiting.items():
                assert [b["event_id"] for _h, b in stored if b["entity_id"] == entity] == expected

    asyncio.run(case())


def test_the_uncovered_number_stays_while_it_is_true_and_ends_when_nobody_can_check(
    tmp_path, monkeypatch
):
    """It stood at 30 for as long as the broker was down after the stream had been corrected,
    with a critical alert on it."""
    _platform_path()
    from api import event_bus

    monkeypatch.setattr(event_bus, "OUTBOX_SUBJECT_HOLD_FRESH_SECONDS", 4.0, raising=False)

    async def case():
        broker = _Broker(tmp_path)
        async with _Stack(broker) as s:
            await s.js.update_stream(name="sahool", subjects=["sahool.events.irrigation.>"])
            tenant = str(uuid.uuid4())
            for n in range(30):
                await s.emit(tenant, f"pump-{n}", {"n": n}, event="EQUIPMENT_CREATED")

            async def numbers():
                b = await event_bus.outbox_backlog(s.admin, flag_enabled=True)
                return b["held"], b["held_subject_not_covered"]

            worker = s.worker(poll_interval_sec=0.2, outage_pause_max_sec=1.0)
            async with s.running(worker):
                await s.settled(tenant, lambda rs: any(r["last_error"] for r in rs), timeout=15)
                started = time.monotonic()
                while time.monotonic() - started < 9:  # more than twice the mark's life
                    assert await numbers() == (30, 30)
                    await asyncio.sleep(0.5)
                await s.js.update_stream(name="sahool", subjects=["sahool.>"])
                broker.stop()
                stopped = time.monotonic()
                while (await numbers())[1] and time.monotonic() - stopped < 20:
                    await asyncio.sleep(0.2)
                took = time.monotonic() - stopped
                held, uncovered = await numbers()
                print(f"{uncovered} of {held} still counted {took:.1f}s later")  # noqa: T201
                assert uncovered == 0, f"still {uncovered} after {took:.0f}s without a broker"
                assert took < 7, took
                await broker.start()
                rows = await s.settled(
                    tenant, lambda rs: all(r["status"] == "sent" for r in rs), timeout=30
                )
            assert all((r["status"], r["retry_count"]) == ("sent", 0) for r in rows), rows
            assert await numbers() == (0, 0)

    asyncio.run(case())


async def _silence(s: _Stack) -> None:
    """The relay's credential loses the stream's description for good; proven, not assumed."""
    s.broker.deny_stream_info()
    for _ in range(50):
        await asyncio.sleep(0.1)
        try:
            await asyncio.wait_for(s.relay_nc.jetstream().stream_info("sahool"), 1.0)
        except (TimeoutError, nats.errors.TimeoutError):
            return
    raise AssertionError("the platform can still read the stream's description")


def test_a_corrected_stream_that_cannot_be_read_delivers_without_a_restart(tmp_path):
    """The relay learnt the narrowed subjects, then lost ``STREAM.INFO`` for good. After the
    correction every publish would be stored, but the remembered list stopped each new subject
    and the whole relay with it: 52 events pending after 60 s, until a restart."""

    async def case():
        async with _Stack(_Broker(tmp_path, repo_permissions=True)) as s:
            await s.js.update_stream(name="sahool", subjects=["sahool.events.irrigation.>"])
            tenant = str(uuid.uuid4())
            emitted: dict[str, list[str]] = {}

            async def emit(entity, event):
                ev = await s.emit(tenant, entity, {"n": len(emitted)}, event=event)
                emitted.setdefault(entity, []).append(ev.event_id)

            for _ in range(2):
                await emit("pump-1", "EQUIPMENT_CREATED")
            worker = s.worker(poll_interval_sec=0.2)
            async with s.running(worker):
                await s.settled(tenant, lambda rs: rs[0]["last_error"], timeout=15)
                assert worker.subjects_on_hold() == ["sahool.events.equipment.created"]
                await _silence(s)
                await s.js.update_stream(name="sahool", subjects=["sahool.>"])
                started = time.monotonic()
                for n in range(50):  # a subject the remembered list does not have
                    await emit(f"field-{n % 10}", "FIELD_CREATED")
                rows = await s.settled(
                    tenant, lambda rs: all(r["status"] == "sent" for r in rs), timeout=60
                )
                took = time.monotonic() - started
            sent = sum(r["status"] == "sent" for r in rows)
            print(f"{sent} of 52 sent {took:.1f}s after the correction")  # noqa: T201
            assert all((r["status"], r["retry_count"]) == ("sent", 0) for r in rows), (sent, rows)
            assert took < 30, took
            stored = await s.stored(tenant)
            assert len(stored) == 52
            for entity, expected in emitted.items():
                assert [b["event_id"] for _h, b in stored if b["entity_id"] == entity] == expected

    asyncio.run(case())


def test_uncovered_subjects_stay_cheap_while_the_description_cannot_be_read(tmp_path):
    """No answer about twelve held subjects, and a subscriber that turns each uncovered publish
    into a 5 s wait: one of them is tried per interval, for all of them together, so the healthy
    events meet that wait at most once per interval. After the correction all are delivered."""

    async def case():
        async with _Stack(_Broker(tmp_path, repo_permissions=True)) as s:
            await s.js.update_stream(name="sahool", subjects=["sahool.events.irrigation.>"])
            tried: list[str] = []

            async def seen(msg):
                if not msg.subject.startswith("sahool.events.irrigation."):
                    tried.append(msg.subject)

            await s.nc.subscribe("sahool.events.>", cb=seen)
            tenant = str(uuid.uuid4())
            waiting: dict[str, list[str]] = {}

            async def uncovered(a):
                ev = await s.emit(tenant, f"pump-{a}", {"n": a}, event=_UNCOVERED[a])
                waiting.setdefault(f"pump-{a}", []).append(ev.event_id)

            await uncovered(0)
            worker = s.worker(poll_interval_sec=0.2)
            async with s.running(worker):
                await s.settled(tenant, lambda rs: rs[0]["last_error"], timeout=15)
                await _silence(s)
                tried.clear()
                for _ in range(5):  # eleven of these subjects are new to the relay
                    for a in range(len(_UNCOVERED)):
                        await uncovered(a)
                healthy = []
                started = time.monotonic()
                while time.monotonic() - started < 50:
                    healthy.append((await s.emit(tenant, "valve-0", {"n": 0})).event_id)
                    await asyncio.sleep(0.25)
                elapsed = time.monotonic() - started
                rows = await s.settled(
                    tenant,
                    lambda rs: sum(r["status"] == "sent" for r in rs) >= len(healthy),
                    timeout=20,
                )
                by_id = {str(r["event_id"]): r for r in rows}
                assert all(by_id[e]["status"] == "sent" for e in healthy)
                delays = sorted(
                    (by_id[e]["sent_at"] - by_id[e]["created_at"]).total_seconds() for e in healthy
                )
                print(  # noqa: T201
                    f"{len(tried)} uncovered publishes in {elapsed:.0f}s; healthy delay "
                    f"p50 {delays[len(delays) // 2]:.2f}s max {delays[-1]:.2f}s"
                )
                assert delays[-1] < 10, delays[-5:]
                assert 2 <= len(tried) <= 1 + elapsed / 15, tried
                assert len(set(tried)) == len(tried), "the same subject took another one's turn"
                held = [by_id[e] for ids in waiting.values() for e in ids]
                assert all((r["status"], r["retry_count"]) == ("pending", 0) for r in held), held

                await s.js.update_stream(name="sahool", subjects=["sahool.>"])
                corrected = time.monotonic()
                rows = await s.settled(
                    tenant, lambda rs: all(r["status"] == "sent" for r in rs), timeout=60
                )
                recovery_s = time.monotonic() - corrected
            print(f"held events delivered {recovery_s:.1f}s after the correction")  # noqa: T201
            assert all((r["status"], r["retry_count"]) == ("sent", 0) for r in rows), rows
            assert recovery_s < 35, recovery_s
            stored = await s.stored(tenant)
            assert len(stored) == len(rows)
            for entity, expected in waiting.items():
                assert [b["event_id"] for _h, b in stored if b["entity_id"] == entity] == expected

    asyncio.run(case())


def test_an_unconfirmed_subject_is_held_without_an_attempt_or_a_word_about_the_broker(tmp_path):
    """The row keeps its attempts and says why it waits; the outage pause goes on as it was,
    because a stream that did not answer says nothing about the broker being back."""
    from shared.broker_url import SubjectUnconfirmedError

    async def refused(subject, payload, msg_id=None, headers=None):
        raise SubjectUnconfirmedError(f"SUBJECT_UNCONFIRMED: {subject}")

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant = str(uuid.uuid4())
            await s.emit(tenant, "pump-1", {"n": 1}, event="EQUIPMENT_CREATED")
            worker = s.worker(refused)
            worker.outage_streak = 4
            assert await worker._process_batch() == 1
            row = (await s.rows(tenant))[0]
            assert (row["status"], row["retry_count"], row["claim_token"]) == ("pending", 0, None)
            assert row["last_error"].startswith("SUBJECT_UNCONFIRMED")
            assert worker.outage_streak == 4
            assert worker.subjects_on_hold() == ["sahool.events.equipment.created"]
            await s.discard(tenant)

    asyncio.run(case())


@pytest.mark.parametrize("why", ["sahool is missing", "the acks are slow"])
def test_the_uncovered_number_does_not_drop_out_while_the_hold_is_real(tmp_path, monkeypatch, why):
    """The alert waits for two unbroken minutes. The number fell to 0 for good when ``sahool`` was
    gone and another stream took the event, and again and again when acks of 1.2 s made one batch
    outlast the mark's 45 s. Scaled down here: a mark of 3 s, checks at most 1 s apart."""
    _platform_path()
    from api import event_bus

    from shared.broker_url import make_jetstream_publisher

    monkeypatch.setattr(event_bus, "OUTBOX_SUBJECT_HOLD_FRESH_SECONDS", 3.0)

    async def case():
        broker = _Broker(tmp_path)
        async with _Stack(broker) as s:
            if why == "sahool is missing":
                await s.js.delete_stream("sahool")
                await s.js.add_stream(name="renamed", subjects=["sahool.>"])
            else:
                await s.js.update_stream(name="sahool", subjects=["sahool.events.irrigation.>"])
            tenant = str(uuid.uuid4())
            for n in range(5):
                await s.emit(tenant, f"pump-{n}", {"n": n}, event="EQUIPMENT_CREATED")
            publish = make_jetstream_publisher(s.relay_nc)
            if why == "the acks are slow":
                for n in range(60):
                    await s.emit(tenant, f"valve-{n}", {"n": n})

                async def slow(subject, payload, msg_id=None, headers=None):
                    await publish(subject, payload, msg_id=msg_id, headers=headers)
                    await asyncio.sleep(0.2)

                slow.__dict__.update(publish.__dict__)
            else:
                slow = publish
            worker = s.worker(slow, poll_interval_sec=0.2, outage_pause_max_sec=1.0)

            async def number():
                b = await event_bus.outbox_backlog(s.admin, flag_enabled=True)
                return b["held_subject_not_covered"]

            async with s.running(worker):
                await s.settled(tenant, lambda rs: any(r["last_error"] for r in rs), timeout=15)
                samples = []
                started = time.monotonic()
                while time.monotonic() - started < 11:
                    samples.append(await number())
                    await asyncio.sleep(0.1)
                print(f"{samples.count(0)} of {len(samples)} samples read 0")  # noqa: T201
                assert set(samples) == {5}, f"{samples.count(0)} of {len(samples)} samples read 0"
                broker.stop()
                stopped = time.monotonic()
                while await number() and time.monotonic() - stopped < 15:
                    await asyncio.sleep(0.2)
                assert time.monotonic() - stopped < 7, "it stands though nobody can check"
            await s.discard(tenant)

    asyncio.run(case())


def test_renewing_the_marks_leaves_leased_locked_and_dead_rows_alone(tmp_path):
    """One statement marks the first free live row of each subject: never the row another relay
    is publishing, never a dead one, and it does not wait for a row somebody has locked."""

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant = str(uuid.uuid4())
            events = ("FIELD_CREATED", "EQUIPMENT_CREATED", "ALERT_CREATED", "FARM_CREATED")
            for event in events:
                for n in range(3):
                    await s.emit(tenant, f"{event}-{n}", {"n": n}, event=event)
            ids = [r["outbox_id"] for r in await s.rows(tenant)]
            leased, dead, locked, only_leased = (ids[at : at + 3] for at in (0, 3, 6, 9))
            await s.admin.execute(
                "UPDATE event_outbox SET claim_token = gen_random_uuid(), "
                "lease_until = now() + interval '60 s' WHERE outbox_id = ANY ($1::bigint[])",
                [leased[0], *only_leased],
            )
            await s.admin.execute(
                "UPDATE event_outbox SET status = 'failed', retry_count = $2, last_error = 'own' "
                "WHERE outbox_id = $1",
                dead[0],
                MAX_RETRIES,
            )
            subjects = [
                r["nats_subject"]
                for r in await s.admin.fetch(
                    "SELECT DISTINCT nats_subject FROM event_outbox WHERE outbox_id = ANY ($1)",
                    [*leased, *dead, *locked, *only_leased],
                )
            ]
            assert len(subjects) == 4
            before = {r["outbox_id"]: r for r in await s.rows(tenant)}
            other = await asyncpg.connect(ADMIN_DSN)
            try:
                tx = other.transaction()
                await tx.start()
                await other.execute(
                    "SELECT 1 FROM event_outbox WHERE outbox_id = $1 FOR UPDATE", locked[0]
                )
                await asyncio.wait_for(s.worker(_never)._renew_hold_marks(subjects), 3)
                await tx.rollback()
            finally:
                await other.close()
            after = {r["outbox_id"]: r for r in await s.rows(tenant)}
            changed = sorted(k for k in after if after[k] != before[k])
            assert changed == [leased[1], dead[1]], (changed, leased, dead, locked, only_leased)
            for k in changed:
                assert after[k]["last_error"].startswith("SUBJECT_NOT_COVERED"), after[k]
                assert after[k]["retry_count"] == 0 and after[k]["claim_token"] is None
            await s.discard(tenant)

    asyncio.run(case())


@pytest.mark.parametrize("sahool", ["narrowed", "missing"])
def test_an_event_another_stream_took_is_not_sent_and_is_copied_there_once(tmp_path, sahool):
    """A PubAck names the stream that stored the message. Any stream that captures the subject
    acknowledges it, and the row was marked ``sent`` though ``sahool`` never had the event."""

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            if sahool == "narrowed":
                await s.js.update_stream(name="sahool", subjects=["sahool.events.irrigation.>"])
            else:
                await s.js.delete_stream("sahool")
            await s.js.add_stream(name="capture", subjects=["sahool.events.equipment.>"])
            tenant = str(uuid.uuid4())
            emitted = [
                (await s.emit(tenant, "pump-1", {"n": n}, event="EQUIPMENT_CREATED")).event_id
                for n in range(3)
            ]
            healthy = (await s.emit(tenant, "valve-1", {"n": 0})).event_id
            worker = s.worker(poll_interval_sec=0.2, outage_pause_max_sec=1.0)
            async with s.running(worker):
                await asyncio.sleep(8)  # several checks of the subject
                by_id = {str(r["event_id"]): r for r in await s.rows(tenant)}
                states = [(by_id[e]["status"], by_id[e]["retry_count"]) for e in emitted]
                assert states == [("pending", 0)] * 3, states
                assert by_id[emitted[0]]["last_error"].startswith("SUBJECT_NOT_COVERED"), by_id
                assert by_id[healthy]["status"] == ("sent" if sahool == "narrowed" else "pending")
                copies = (await s.js.stream_info("capture")).state.messages
                assert copies == 1, f"{copies} copies went into the wrong stream"

                await s.js.delete_stream("capture")
                if sahool == "narrowed":
                    await s.js.update_stream(name="sahool", subjects=["sahool.>"])
                else:
                    await s.js.add_stream(name="sahool", subjects=["sahool.>"])
                rows = await s.settled(
                    tenant, lambda rs: all(r["status"] == "sent" for r in rs), timeout=30
                )
            assert all((r["status"], r["retry_count"]) == ("sent", 0) for r in rows), rows
            stored = [b["event_id"] for _h, b in await s.stored(tenant)]
            assert [e for e in stored if e != healthy] == emitted and healthy in stored, stored

    asyncio.run(case())


def test_a_mirror_or_a_consumer_stream_of_sahool_does_not_hold_anything(tmp_path):
    """Streams that copy from ``sahool`` never acknowledge a publish: the ack still names it."""

    async def case():
        from nats.js.api import StreamConfig, StreamSource

        async with _Stack(_Broker(tmp_path)) as s:
            await s.js.add_stream(
                StreamConfig(name="sahool-mirror", mirror=StreamSource(name="sahool"))
            )
            await s.js.add_stream(
                StreamConfig(name="sahool-copy", sources=[StreamSource(name="sahool")])
            )
            tenant = str(uuid.uuid4())
            for n in range(5):
                await s.emit(tenant, "valve-m", {"n": n})
            worker = s.worker()
            assert await worker._process_batch() == 5
            rows = await s.rows(tenant)
            assert all((r["status"], r["retry_count"]) == ("sent", 0) for r in rows), rows
            assert len(await s.stored(tenant)) == 5 and worker.subjects_on_hold() == []

    asyncio.run(case())


@pytest.mark.parametrize("fault", ["subject", "outage"])
def test_a_hold_after_the_lease_was_lost_writes_nothing(tmp_path, fault):
    """The row belongs to another relay by the time the refusal arrives: releasing its lease here
    would let a third one publish the same event beside it."""
    _platform_path()
    from shared.broker_url import SubjectNotCoveredError

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant, other = str(uuid.uuid4()), uuid.uuid4()
            await s.emit(tenant, "valve-t", {"n": 0})

            async def taken_over(subject, payload, msg_id=None, headers=None):
                await s.admin.execute(
                    "UPDATE event_outbox SET claim_token = $1, lease_until = now() + "
                    "interval '60 s' WHERE event_id = $2::uuid",
                    other,
                    msg_id,
                )
                if fault == "subject":
                    raise SubjectNotCoveredError(f"SUBJECT_NOT_COVERED: {subject}")
                raise ConnectionRefusedError("down")

            await s.worker(taken_over)._process_batch()
            (row,) = await s.rows(tenant)
            assert row["claim_token"] == other, "the other relay's lease was released"
            assert row["last_error"] is None and row["last_attempt_at"] is None, row
            attempts = await s.admin.fetchval(
                "SELECT count(*) FROM outbox_delivery_attempts WHERE outbox_id = $1",
                row["outbox_id"],
            )
            assert attempts == 0, "an attempt was recorded for a row this relay no longer had"
            await s.discard(tenant)

    asyncio.run(case())


def test_an_outage_hold_waits_out_its_backoff_before_the_next_attempt(tmp_path):
    """Without the attempt stamp the first held row is tried again on every poll."""

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant = str(uuid.uuid4())
            for n in range(3):
                await s.emit(tenant, "valve-h", {"n": n})
            calls: list[str] = []

            async def down(subject, payload, msg_id=None, headers=None):
                calls.append(msg_id)
                raise ConnectionRefusedError("down")

            worker = s.worker(down)
            assert await worker._process_batch() == 1
            assert await worker._process_batch() == 0, "the held row was attempted again at once"
            assert len(calls) == 1, calls
            head, *rest = await s.rows(tenant)
            assert head["last_attempt_at"] is not None and head["retry_count"] == 0, head
            assert all(r["last_attempt_at"] is None and r["claim_token"] is None for r in rest)
            await s.discard(tenant)

    asyncio.run(case())


@pytest.mark.parametrize("when", ["before its publish", "after its publish"])
def test_a_relay_that_lost_a_lease_does_not_publish_the_successors(tmp_path, when):
    """Another relay took the head of an aggregate over: whether this one finds out when it
    renews the lease or when it marks the row, it must not publish what comes after it."""

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant = str(uuid.uuid4())
            await s.emit(tenant, "valve-first", {"n": 0})
            for n in (1, 2, 3):
                await s.emit(tenant, "valve-l", {"n": n})
            head = (await s.rows(tenant))[1]
            published: list[int] = []

            async def publish(subject, payload, msg_id=None, headers=None):
                n = json.loads(payload)["payload"]["n"]
                published.append(n)
                if n == (0 if when == "before its publish" else 1):
                    await s.admin.execute(
                        "UPDATE event_outbox SET claim_token = gen_random_uuid(), "
                        "lease_until = now() + interval '60 s' WHERE outbox_id = $1",
                        head["outbox_id"],
                    )

            await s.worker(publish)._process_batch()
            assert published == ([0] if when == "before its publish" else [0, 1]), published
            rows = await s.rows(tenant)
            assert all(r["claim_token"] is None and r["status"] == "pending" for r in rows[2:])
            await s.discard(tenant)

    asyncio.run(case())


def test_a_locked_row_holds_back_its_aggregate_and_nothing_else(tmp_path):
    """SKIP LOCKED leaves out the locked row, not its successors: they must be left out too,
    and a long aggregate behind a locked head must not fill the batch and starve the others."""

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant = str(uuid.uuid4())
            for n in range(12):
                await s.emit(tenant, "valve-a", {"n": n})
            for n in range(100, 103):
                await s.emit(tenant, "valve-b", {"n": n})
            head = (await s.rows(tenant))[0]
            published: list[int] = []

            async def publish(subject, payload, msg_id=None, headers=None):
                published.append(json.loads(payload)["payload"]["n"])

            worker = s.worker(publish, batch_size=5)
            other = await asyncpg.connect(ADMIN_DSN)
            try:
                tx = other.transaction()
                await tx.start()
                await other.execute(
                    "SELECT 1 FROM event_outbox WHERE outbox_id = $1 FOR UPDATE", head["outbox_id"]
                )
                await worker._process_batch()
                assert published == [100, 101, 102], published
                assert await worker._process_batch() == 0
                await tx.rollback()
            finally:
                await other.close()
            while await worker._process_batch():
                pass
            assert published == [100, 101, 102, *range(12)], published

    asyncio.run(case())


def test_a_relay_hung_inside_its_claim_delays_the_others_by_a_bounded_time(tmp_path):
    """Order needs one claimer at a time, so a relay that stops inside the claim transaction
    stops them all, until the server ends its session (5 s after its last statement)."""
    _platform_path()
    from api.event_bus import OUTBOX_CLAIM_IDLE_TIMEOUT_MS, OutboxWorker

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant = str(uuid.uuid4())
            emitted = [(await s.emit(tenant, "valve-g", {"n": n})).event_id for n in range(3)]
            inside = asyncio.Event()

            class Hung(OutboxWorker):
                async def _claimable_ids(self, conn):
                    ids = await super()._claimable_ids(conn)
                    inside.set()
                    await asyncio.sleep(60)
                    return ids

            async def never(*a, **k):
                raise AssertionError("the hung relay published")

            async with asyncpg.create_pool(ADMIN_DSN, min_size=1, max_size=1) as own_pool:
                hung = asyncio.create_task(Hung(own_pool, never)._process_batch())
                await asyncio.wait_for(inside.wait(), 5)
                started = time.monotonic()
                got = await asyncio.wait_for(s.worker()._process_batch(), 20)
                waited = time.monotonic() - started
                hung.cancel()
                await asyncio.gather(hung, return_exceptions=True)
            print(f"waited {waited:.2f}s for a hung claimer")  # noqa: T201
            assert got == 3, "the other relay gave up before the hung one was ended"
            assert waited < OUTBOX_CLAIM_IDLE_TIMEOUT_MS / 1000 + 2, waited
            assert [b["event_id"] for _h, b in await s.stored(tenant)] == emitted

    asyncio.run(case())


def test_a_claim_lock_that_never_frees_gives_the_turn_up(tmp_path, monkeypatch):
    """A session that holds the lock without this code's bounds: the relay returns to its poll
    after the lock timeout, without an error and without keeping the pooled connection."""
    _platform_path()
    from api import event_bus

    monkeypatch.setattr(event_bus, "OUTBOX_CLAIM_LOCK_TIMEOUT_MS", 500)

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant = str(uuid.uuid4())
            await s.emit(tenant, "valve-k", {"n": 0})
            other = await asyncpg.connect(ADMIN_DSN)
            try:
                tx = other.transaction()
                await tx.start()
                await other.fetchval(event_bus._OUTBOX_CLAIM_LOCK_SQL)
                assert await asyncio.wait_for(s.worker()._process_batch(), 5) == 0
                async with s.pool.acquire() as conn:  # the bounds were local to the claim
                    assert await conn.fetchval("SHOW lock_timeout") == "0"
                await tx.rollback()
            finally:
                await other.close()
            await s.drain(s.worker(), tenant)

    asyncio.run(case())


def test_a_30k_backlog_claims_in_under_a_second_and_drains_in_order(tmp_path):
    """C-F180-03 B1: 30k held rows, 20k of them on one aggregate, a third without their key.
    The per-row anti-join took 422 s for one claim; the ready-prefix claim reads only the held
    rows by aggregate. The claim is measured on all of them; the drain, with an in-memory
    publisher, on 6000 of them (draining 30k through a broker takes minutes)."""
    _platform_path()
    from api.event_bus import OutboxWorker

    async def case():
        tenant = str(uuid.uuid4())
        admin = await asyncpg.connect(ADMIN_DSN)
        pool = await asyncpg.create_pool(ADMIN_DSN, min_size=2, max_size=6)
        try:
            await admin.execute(
                """SELECT emit_event_with_threads('load.hot', 'field', 'hot-1', $1::uuid,
                                                  jsonb_build_object('n', g))
                   FROM generate_series(1, 20000) g""",
                tenant,
            )
            await admin.execute(
                """SELECT emit_event_with_threads('load.spread', 'field', 'f' || (g % 500),
                                                  $1::uuid, jsonb_build_object('n', g))
                   FROM generate_series(1, 10000) g""",
                tenant,
            )
            await admin.execute(
                "UPDATE event_outbox SET aggregate_key = NULL "
                "WHERE aggregate_key LIKE $1 || ':%' AND outbox_id % 3 = 0",
                tenant,
            )
            await admin.execute("ANALYZE event_outbox")

            async def down(subject, payload, msg_id=None, headers=None):
                raise ConnectionRefusedError("down")

            probe = OutboxWorker(pool, down)
            started = time.monotonic()
            await probe._process_batch()  # claim, one held attempt, the rest given back
            claim_s = time.monotonic() - started
            assert claim_s < 1.0, f"one claim over a 30k backlog took {claim_s:.2f}s"
            await admin.execute(
                """UPDATE event_outbox o SET last_attempt_at = NULL, last_error = NULL,
                          status = CASE WHEN (e.payload->>'n')::int > 4000 - 2000 *
                                             (e.event_type = 'load.spread')::int
                                        THEN 'sent' ELSE 'pending' END
                   FROM events e WHERE e.event_id = o.event_id AND e.tenant_id = $1::uuid""",
                tenant,
            )

            published: list[tuple[str, str]] = []

            async def fast(subject, payload, msg_id=None, headers=None):
                env = json.loads(payload)
                published.append((env["entity_id"], env["event_id"]))

            async def relay(w):
                while await w._process_batch():
                    pass

            started = time.monotonic()
            await asyncio.wait_for(
                asyncio.gather(*(relay(OutboxWorker(pool, fast, batch_size=500)) for _ in (1, 2))),
                timeout=240,
            )
            drain_s = time.monotonic() - started
            outbox = {
                str(r["event_id"]): r["outbox_id"]
                for r in await admin.fetch(
                    "SELECT o.event_id, o.outbox_id FROM event_outbox o "
                    "JOIN events e ON e.event_id = o.event_id "
                    "WHERE e.tenant_id = $1::uuid AND o.sent_at IS NOT NULL",
                    tenant,
                )
            }
            assert len(published) == 6000 == len(outbox), (len(published), len(outbox))
            last: dict[str, int] = {}
            out_of_order = 0
            for entity, event_id in published:
                position = outbox[event_id]
                if position < last.get(entity, -1):
                    out_of_order += 1
                last[entity] = position
            assert out_of_order == 0, f"{out_of_order} events out of order"
            print(f"claim {claim_s:.3f}s, drain 6000 in {drain_s:.1f}s")  # noqa: T201
        finally:
            await pool.close()
            await admin.close()

    asyncio.run(case())


def _v18_emit_event() -> str:
    v18 = (ROOT / "migrations" / "v18_entity_ids_text.sql").read_text(encoding="utf-8")
    start = v18.index("DROP FUNCTION IF EXISTS emit_event(")
    return v18[start : v18.index("$$ LANGUAGE plpgsql;", start) + len("$$ LANGUAGE plpgsql;")]


_EMITTER_MIGRATIONS = (
    "migrations/v318_event_identity_and_trace_threads.sql",
    "migrations/v347_field_lifecycle_season_identity.sql",
)


def _replay_emitter() -> str:
    # v318 recreates the emitter with a UUID variable. Restore v347's text-season
    # declaration on each replay, just as the ordered manifest does.
    return "\n".join((ROOT / name).read_text(encoding="utf-8") for name in _EMITTER_MIGRATIONS)


def test_a_manifest_rerun_keeps_one_emit_event_fills_the_keys_and_keeps_order(tmp_path):
    """A manifest re-run puts v18's emit_event back until v318 runs again, and an emission in
    flight while v318 is applied keeps v18's body: such rows have no aggregate key. The relay
    orders them all the same, and v318 fills the key of every held row, exactly."""
    probe = "SELECT emit_event('valve.rerun', 'equipment', 'v-r', $1::uuid, $2::jsonb)"

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant = str(uuid.uuid4())
            delivered = await s.admin.fetchval(probe, tenant, '{"n": -1}')
            await s.admin.execute(
                "UPDATE event_outbox SET status = 'sent', aggregate_key = NULL WHERE event_id = $1",
                delivered,
            )
            await s.admin.execute(_v18_emit_event())  # the re-run, stopped right after v18
            sigs = await s.admin.fetch("SELECT oid FROM pg_proc WHERE proname = 'emit_event'")
            assert len(sigs) == 1, "two emit_event overloads after a partial re-run"
            for n in range(3):
                assert await s.admin.fetchval(probe, tenant, json.dumps({"n": n}))
            # What a draft of this file left behind must not survive as a second overload.
            await s.admin.execute(
                "CREATE FUNCTION emit_event_with_threads(p_event_type text, p_correlation_id text) "
                "RETURNS uuid LANGUAGE sql AS 'SELECT NULL::uuid'"
            )

            async def keys():
                return await s.admin.fetch(
                    "SELECT o.aggregate_key, o.status FROM event_outbox o JOIN events e "
                    "ON e.event_id = o.event_id WHERE e.tenant_id = $1::uuid ORDER BY o.outbox_id",
                    tenant,
                )

            assert [r["aggregate_key"] for r in await keys()] == [None] * 4, "v18 wrote a key"
            await s.admin.execute(_replay_emitter())  # the next full pass
            key = f"{tenant}:equipment:v-r"
            assert [r["aggregate_key"] for r in await keys()] == [None, key, key, key]
            sigs = await s.admin.fetch(
                "SELECT proname, pg_get_function_identity_arguments(oid) AS a FROM pg_proc "
                "WHERE proname IN ('emit_event', 'emit_event_with_threads') ORDER BY 1"
            )
            assert [r["proname"] for r in sigs] == ["emit_event", "emit_event_with_threads"], sigs
            assert "p_correlation_id" not in sigs[0]["a"] and "p_dedup_scope" in sigs[1]["a"]
            for n in (3, 4):
                assert await s.admin.fetchval(probe, tenant, json.dumps({"n": n}))
            # The row an emitter in flight across v318 commits after the backfill.
            await s.admin.execute(
                "UPDATE event_outbox SET aggregate_key = NULL WHERE outbox_id = "
                "(SELECT min(outbox_id) FROM event_outbox WHERE aggregate_key = $1)",
                key,
            )
            published: list[int] = []

            async def first_fails_once(subject, payload, msg_id=None, headers=None):
                n = json.loads(payload)["payload"]["n"]
                if n == 0 and not failed:
                    failed.append(n)
                    raise ValueError("one transient failure")
                published.append(n)

            failed: list[int] = []
            await s.drain(s.worker(first_fails_once), tenant)
            assert failed and published == [0, 1, 2, 3, 4], published
            with pytest.raises(asyncpg.PostgresError, match="EVENT_TYPE_INVALID"):
                await s.admin.fetchval(
                    "SELECT emit_event('Bad Type', 'equipment', 'v-r', $1::uuid, '{}'::jsonb)",
                    tenant,
                )

    asyncio.run(case())


def test_the_code_emits_and_claims_on_a_database_without_v318(tmp_path, monkeypatch):
    """Rolling order: the image may be deployed before the migration. In one transaction that
    is rolled back, v318's column and functions are gone: emission and the ordered claim work."""
    _platform_path()
    from api import event_bus

    monkeypatch.setattr(event_bus, "_EMIT_THREADS_STATE", None)
    monkeypatch.setattr(event_bus, "_OUTBOX_KEY_STATE", None)

    async def case():
        admin = await asyncpg.connect(ADMIN_DSN)
        tenant = str(uuid.uuid4())
        try:
            tx = admin.transaction()
            await tx.start()
            await admin.execute(
                "ALTER TABLE event_outbox DROP COLUMN aggregate_key; "
                "DROP FUNCTION emit_event_with_threads(text, text, text, uuid, jsonb, text, text, "
                "uuid, timestamptz, text, text, text);"
            )
            await admin.execute(_v18_emit_event())
            bus = event_bus.EventBus(None, conn=admin)
            for n in range(6):
                out = await bus.emit(
                    event_bus.EventType.IRRIGATION_VALVE_STATE_CHANGED,
                    "equipment",
                    f"v-{n % 2}",
                    tenant,
                    {"n": n},
                    correlation_id="journey-9",
                )
                assert out.event_id, out
            rows = await admin.fetch(
                "SELECT o.outbox_id FROM event_outbox o JOIN events e ON e.event_id = o.event_id "
                "WHERE e.tenant_id = $1::uuid ORDER BY 1",
                tenant,
            )
            ids = [r["outbox_id"] for r in rows]
            worker = event_bus.OutboxWorker(None, _never)
            assert await worker._claimable_ids(admin) == ids
            await admin.execute(
                "UPDATE event_outbox SET lease_until = now() + interval '60 s' WHERE outbox_id = $1",
                ids[2],  # the second event of v-0: its successor waits, v-1 does not
            )
            assert await worker._claimable_ids(admin) == [ids[0], ids[1], ids[3], ids[5]]
            # v318 is then applied under the running platform: "no v318" is an answer to ask
            # again, not one to keep, for the emitter and for the relay.
            assert not await event_bus._outbox_has_aggregate_key(admin)
            await admin.execute(
                _replay_emitter().replace("\nBEGIN;", "\n").replace("\nCOMMIT;", "\n")
            )
            assert not await event_bus._outbox_has_aggregate_key(admin), "asked on every claim"
            monkeypatch.setattr(event_bus, "_EMIT_THREADS_RECHECK_SECONDS", 0.0)
            assert await event_bus._outbox_has_aggregate_key(admin), "the relay kept the old answer"
            out = await bus.emit(
                event_bus.EventType.IRRIGATION_VALVE_STATE_CHANGED,
                "equipment",
                "v-9",
                tenant,
                {"n": 9},
                correlation_id="journey-10",
            )
            stored = await admin.fetchval(
                "SELECT correlation_id FROM events WHERE event_id = $1::uuid", out.event_id
            )
            assert stored == "journey-10", "the emitter kept the old answer"
            assert await worker._claimable_ids(admin) == [
                ids[0],
                ids[1],
                ids[3],
                ids[5],
                ids[5] + 1,
            ]
            await tx.rollback()
        finally:
            await admin.close()

    asyncio.run(case())
    monkeypatch.setattr(event_bus, "_EMIT_THREADS_STATE", None)
    monkeypatch.setattr(event_bus, "_OUTBOX_KEY_STATE", None)


async def _never(subject, payload, msg_id=None, headers=None):  # pragma: no cover
    raise AssertionError("nothing is published here")


def test_a_command_that_causes_two_transitions_is_two_events(tmp_path):
    """The identity is the command and what it did, not the command alone."""

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant, command, lifecycle = (str(uuid.uuid4()) for _ in range(3))
            await s.admin.execute(
                """INSERT INTO commands (command_id, command_type, actor_id, tenant_id, payload,
                                         source, status)
                   VALUES ($1::uuid, 'field.advance', 'tester', $2::uuid, '{}'::jsonb, 'web',
                           'succeeded')""",
                command,
                tenant,
            )
            await s.admin.execute(
                "INSERT INTO field_lifecycle (lifecycle_id, field_id, tenant_id) "
                "VALUES ($1::uuid, $2, $3::uuid)",
                lifecycle,
                f"field-{lifecycle}",
                tenant,
            )
            for stage in ("PREPARED", "PLANTED"):
                await s.admin.execute(
                    "INSERT INTO field_lifecycle_transitions (lifecycle_id, to_stage, changed_by, "
                    "command_id) VALUES ($1::uuid, $2::text::field_lifecycle_stage, 'tester', "
                    "$3::uuid)",
                    lifecycle,
                    stage,
                    command,
                )
            rows = await s.rows(tenant)
            stages = [json.loads(r["payload"])["to_stage"] for r in rows]
            assert stages == ["PREPARED", "PLANTED"], stages

            scoped = [
                await s.emit(tenant, "valve-c", {"n": n}, command_id=command, dedup_scope=scope)
                for n, scope in enumerate(("op-1", "op-2", "op-1"))
            ]
            assert [e.was_duplicate for e in scoped] == [False, False, True], scoped
            await s.drain(s.worker(), tenant)
            assert len(await s.stored(tenant)) == 4

    asyncio.run(case())


def test_one_command_that_corrects_two_operations_is_two_trueup_events(tmp_path):
    """The true-up names its operation: without it the second correction of one command on one
    field is taken for a replay of the first, and its event is lost."""
    _platform_path()
    from api.event_bus import EventBus
    from api.trueup import TrueUpEngine, TrueUpInput

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant, command, first, second = (str(uuid.uuid4()) for _ in range(4))
            await s.admin.execute(
                """INSERT INTO commands (command_id, command_type, actor_id, tenant_id, payload,
                                         source, status)
                   VALUES ($1::uuid, 'trueup.apply', 'tester', $2::uuid, '{}'::jsonb, 'web',
                           'succeeded')""",
                command,
                tenant,
            )
            engine = TrueUpEngine(s.pool, EventBus(s.pool))
            for operation in (first, second, first):  # the third is the first, replayed
                result = await engine.apply(
                    TrueUpInput(f"field-{tenant}", operation, 1050.0, 14.0, 1000.0),
                    crop="wheat",
                    measured_yield_kg_ha=3000.0,
                    actor_id="tester",
                    tenant_id=tenant,
                    command_id=command,
                )
                assert result.status.value == "applied", result
            rows = await s.rows(tenant)
            operations = [json.loads(r["payload"])["operation_id"] for r in rows]
            assert operations == [first, second], operations
            await s.discard(tenant)

    asyncio.run(case())


def test_v318_that_cannot_take_its_locks_changes_nothing_and_can_run_again(tmp_path):
    """Applied with psql as the manifest runner does, on a schema put back before v318, while a
    session reads ``event_outbox``: the first ALTER has already changed ``events`` when the
    second one gives up, and nothing of it may stay."""
    dsn = urlsplit(ADMIN_DSN)
    undo = (
        "DROP FUNCTION emit_event_with_threads(text, text, text, uuid, jsonb, text, text, uuid, "
        "timestamptz, text, text, text);"
        "ALTER TABLE event_outbox DROP COLUMN aggregate_key;"
        "ALTER TABLE events DROP COLUMN correlation_id, DROP COLUMN causation_id;"
    )

    async def apply() -> tuple[int, str, float]:
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *("psql", "-h", dsn.hostname, "-p", str(dsn.port), "-U", dsn.username),
            *("-d", dsn.path.lstrip("/"), "-v", "ON_ERROR_STOP=1", "-q"),
            *(arg for name in _EMITTER_MIGRATIONS for arg in ("-f", name)),
            cwd=ROOT,
            env={**os.environ, "PGPASSWORD": dsn.password or ""},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), 60)
        return proc.returncode, out.decode(), time.monotonic() - started

    async def schema(conn) -> tuple:
        return tuple(
            await conn.fetchrow(
                """SELECT
                    (SELECT array_agg(attrelid::regclass || '.' || attname ORDER BY attrelid::regclass::text, attname)
                       FROM pg_attribute
                      WHERE attrelid IN ('events'::regclass, 'event_outbox'::regclass)
                        AND attnum > 0 AND NOT attisdropped),
                    (SELECT array_agg(indexname ORDER BY indexname) FROM pg_indexes
                      WHERE tablename IN ('events', 'event_outbox')),
                    (SELECT array_agg(pg_get_functiondef(oid) ORDER BY oid::regprocedure::text) FROM pg_proc
                      WHERE proname IN ('emit_event', 'emit_event_with_threads',
                                        'trg_lifecycle_transition_emit_event'))"""
            )
        )

    async def case():
        admin, reader = await asyncpg.connect(ADMIN_DSN), await asyncpg.connect(ADMIN_DSN)
        try:
            with_v318 = await schema(admin)
            await admin.execute(undo)
            await admin.execute(_v18_emit_event())
            before = await schema(admin)
            assert before != with_v318
            tx = reader.transaction()
            await tx.start()
            await reader.fetchval("SELECT count(*) FROM event_outbox")
            code, out, took = await apply()
            assert code != 0 and "lock timeout" in out, (code, out)
            assert 14 < took < 40, f"gave up after {took:.1f}s"
            assert await schema(admin) == before, "a failed v318 left part of itself behind"
            await tx.rollback()
            code, out, _ = await apply()
            assert code == 0, out
            assert await schema(admin) == with_v318
            # Columns taken off and put back come out of the catalogue in another order: the
            # comparison may not depend on it, whatever ran on this database before.
            for _ in range(2):
                await admin.execute(undo)
                await admin.execute(_replay_emitter())
                assert await schema(admin) == with_v318, "the comparison depends on the row order"
        finally:
            await reader.close()
            await admin.execute(
                _replay_emitter()
            )  # idempotent: the other cases need it whatever happened
            await admin.close()

    asyncio.run(case())


def test_an_idempotent_replay_that_writes_nothing_emits_nothing(tmp_path, monkeypatch):
    """The routes whose write can be a no-op, called through their own handlers as the
    restricted role: the event goes with the row that was written, not with the request."""
    _platform_path()
    from api import platform_runtime
    from api.routers import calibration, decision_record, execution_lineage, fields
    from api.season_models import SeasonUpdateRequest
    from core.canonical_schemas import UserRole, UserSchema

    monkeypatch.setenv("FEATURE_UNIFIED_LINEAGE", "1")
    tenant = str(uuid.uuid4())
    user = UserSchema(user_id="tester", tenant_id=tenant, role=UserRole.OWNER, name_ar="م")

    async def no_mirror(*a, **k):
        return {}

    monkeypatch.setattr(execution_lineage, "_lineage_enabled", lambda: True)
    monkeypatch.setattr(decision_record, "_mirror_decision_to_service", no_mirror)
    monkeypatch.setenv("DECISION_SERVICE_SOR_MODE", "dual_write_compat")

    async def case():
        async with (
            _Stack(_Broker(tmp_path)) as s,
            asyncpg.create_pool(APP_DSN, min_size=1, max_size=5) as app_pool,
        ):
            monkeypatch.setattr(platform_runtime, "_DB_POOL", app_pool)
            field, season = f"fld_{uuid.uuid4().hex[:10]}", f"sea_{uuid.uuid4().hex[:10]}"
            await s.admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, 'f', $2::uuid)",
                field,
                tenant,
            )
            await s.admin.execute(
                "INSERT INTO seasons (season_id, tenant_id, field_id, status) "
                "VALUES ($1, $2::uuid, $3, 'planned')",
                season,
                tenant,
                field,
            )

            async def emitted() -> dict[str, int]:
                return dict(
                    await s.admin.fetch(
                        "SELECT event_type, count(*) FROM events WHERE tenant_id = $1::uuid "
                        "GROUP BY 1",
                        tenant,
                    )
                )

            decision = f"dec_{uuid.uuid4().hex[:12]}"
            record = decision_record.DecisionRecordRequest(
                decision_id=decision, decision_type="irrigation_plan", decision_value={"mm": 10}
            )
            link = execution_lineage.LineageLinkRequest(
                lineage_id=f"lin_{tenant[:8]}", ref_type="decision", ref_id=decision
            )
            override = calibration.ProposeValuesRequest(source_ar="تجربة حقلية", raw_fraction=0.5)
            for _ in range(3):
                await decision_record.record_decision(record, user=user)
                await decision_record.persist_decision_if_enabled(
                    user,
                    decision_id=f"{decision}x",
                    decision_type="irrigation_plan",
                    decision_value={"mm": 10},
                    executable=True,
                )
                await execution_lineage.link_lineage_ref(link, user=user)
                await calibration.set_region_override("tihama", override, user=user)
                await fields.update_season(
                    field, season, SeasonUpdateRequest(status="planned"), user=user
                )
            once = await emitted()
            for _ in range(2):
                await calibration.delete_region_override("tihama", user=user)
            await fields.update_season(
                field, season, SeasonUpdateRequest(notes_ar="تعديل"), user=user
            )
            await s.admin.execute("DELETE FROM seasons WHERE season_id = $1", season)
            deletes = await asyncio.gather(
                *(fields.delete_field(field, user=user) for _ in range(4)), return_exceptions=True
            )
            after = await emitted()
            await s.discard(tenant)
            return once, after, deletes

    once, after, deletes = asyncio.run(case())
    assert once == {
        "decision.recorded": 2,
        "lineage.linked": 1,
        "calibration.override.set": 1,
        "calibration.audit.recorded": 1,
    }, once
    assert after["calibration.audit.recorded"] == 2, after
    assert after["season.updated"] == 1 and after["field.deleted"] == 1, after
    assert sum(isinstance(d, dict) for d in deletes) == 1, deletes


def test_a_claim_waits_for_another_relays_claim_to_commit(tmp_path):
    """C-F180-03 M2, the race itself: a relay computes the ready prefix from a snapshot, so a
    second relay claiming while the first has not committed its leases (with a larger batch,
    or a moment later) could take the next stretch of the same aggregate and publish it
    first. The claim is serialised by one transaction-scoped advisory lock; this holds that
    lock as another relay's claim would and shows the claim waits, then keeps order."""
    _platform_path()
    from api.event_bus import _OUTBOX_CLAIM_LOCK_SQL, OutboxWorker

    async def case():
        async with _Stack(_Broker(tmp_path)) as s:
            tenant = str(uuid.uuid4())
            emitted = [(await s.emit(tenant, "valve-l", {"n": n})).event_id for n in range(10)]
            published: list[str] = []

            async def fast(subject, payload, msg_id=None, headers=None):
                published.append(json.loads(payload)["event_id"])

            other = await asyncpg.connect(ADMIN_DSN)
            try:
                tx = other.transaction()
                await tx.start()
                await other.fetchval(_OUTBOX_CLAIM_LOCK_SQL)  # another relay mid-claim
                task = asyncio.create_task(
                    OutboxWorker(s.pool, fast, batch_size=10)._process_batch()
                )
                await asyncio.sleep(1.5)
                assert not task.done() and not published, "a claim ran beside another relay's claim"
                await tx.commit()
                assert await asyncio.wait_for(task, 10) == 10
            finally:
                await other.close()
            assert published == emitted, "the aggregate was published out of order"
            await s.drain(s.worker(), tenant)

    asyncio.run(case())


# ── The runtime outbox (`runtime_event_outbox`), relayed by a worker of its own ──────────────


async def _silent_after_connect(reader, writer):
    """A broker that accepts the login, then answers nothing more."""
    writer.write(b'INFO {"server_id":"x","version":"2.15.0","max_payload":4096,"headers":true}\r\n')
    while line := await reader.readline():
        if line.startswith(b"PING"):
            writer.write(b"PONG\r\n")
            await reader.read()
    writer.close()


async def test_the_runtime_outbox_worker_holds_its_events_through_an_outage(tmp_path, monkeypatch):
    """`run_outbox_once` counted a broker that was down as the event's own failure: five polls
    made it a dead letter. Now only what is wrong with the event itself spends an attempt, also
    when it is the server, and not the client, that refuses it."""
    _platform_path()
    from api import phase_runtime_workers as workers
    from nats.js.errors import NotFoundError

    from shared import nats_stream_contract as contract

    broker = _Broker(tmp_path, repo_permissions=True, max_payload=4096)
    tenant, events = str(uuid.uuid4()), [f"evt_{uuid.uuid4().hex}" for _ in range(6)]
    created, too_large = "phase9.execution_plan.created", 2
    monkeypatch.setattr(workers, "_UNSTORED_TYPES", {})
    seen: dict = {}

    async with _Stack(broker) as stack:
        for number, event_id in enumerate(events):
            await stack.admin.execute(
                "INSERT INTO runtime_event_outbox (tenant_id, event_id, aggregate_type,"
                " aggregate_id, event_type, payload, created_at) VALUES ($1::uuid, $2, 'plan',"
                " 'p1', $3, $4::jsonb, now() - interval '1 hour' + make_interval(secs => $5))",
                tenant,
                event_id,
                "phase9.not_allowed.thing" if number == 1 else created,
                json.dumps({"n": "x" * 8192 if number == 0 else ""}),
                float(number),
            )
        # Fits the limit by itself and exceeds it with its header, which only the server counts.
        row = await stack.admin.fetchrow(
            f"SELECT {workers.RUNTIME_EVENT_ENVELOPE_COLUMNS['outbox']}"
            " FROM runtime_event_outbox t WHERE event_id = $1",
            events[too_large],
        )
        size = len(json.dumps(workers.runtime_event_envelope(row), default=str).encode())
        await stack.admin.execute(
            "UPDATE runtime_event_outbox SET payload = $2::jsonb WHERE event_id = $1",
            events[too_large],
            json.dumps({"n": "x" * (4090 - size)}),
        )

        async def poll(name: str, url: str, times: int = 1) -> None:
            monkeypatch.setenv("NATS_URL", url)
            started, answers = time.monotonic(), []
            for _ in range(times):
                try:
                    answers.append(await workers.run_outbox_once(stack.pool))
                except workers.EventsHeldError as exc:
                    answers.append(str(exc))
            rows = await stack.admin.fetch(
                "SELECT status, attempts, claim_token IS NULL AS free FROM runtime_event_outbox"
                " WHERE tenant_id = $1::uuid ORDER BY created_at",
                tenant,
            )
            seen[name] = (answers, [tuple(r) for r in rows], time.monotonic() - started)

        password = broker.env["NATS_OUTBOX_WORKER_PASSWORD"]
        url = f"nats://sahool-phase-runtime-outbox-worker:{password}@127.0.0.1:{broker.port}"
        try:
            await poll("refused", url.replace(password, "wrong"), times=6)
            await poll("unset", "", times=6)
            broker.stop()
            await poll("down", url, times=6)
            # Holding the events is worth nothing if the outage ends the loop or reads as a
            # good poll in the heartbeat.
            beats: list = []

            async def two_polls(_seconds):
                beat = (tmp_path / "phase-runtime-outbox.json").read_text(encoding="utf-8")
                beats.append(json.loads(beat))
                if len(beats) == 2:
                    raise asyncio.CancelledError

            with monkeypatch.context() as loop:
                loop.setenv("WORKER_HEARTBEAT_DIR", str(tmp_path))
                loop.setenv("JOBS_DATABASE_URL", ADMIN_DSN)
                loop.setattr(workers, "asyncio", types.SimpleNamespace(sleep=two_polls))
                with pytest.raises(asyncio.CancelledError):
                    await workers.loop_worker("outbox")
            # On a port of its own: the stack's clients keep trying the broker's.
            async with await asyncio.start_server(_silent_after_connect, "127.0.0.1", 0) as silent:
                await poll("silent", f"nats://127.0.0.1:{silent.sockets[0].getsockname()[1]}")
            await broker.start()
            # The server drops the connection for a space in a subject, and the platform's client
            # (2.10.0) sends it all the same: that read as an outage and held all the others.
            await stack.admin.execute(
                "INSERT INTO runtime_event_outbox (tenant_id, event_id, aggregate_type,"
                " aggregate_id, event_type) VALUES ($1::uuid, $2, 'plan', 'p1', $3)",
                tenant,
                f"evt_{uuid.uuid4().hex}",
                "phase9.plan created now x",
            )
            # Nobody stores the event: it was marked published here, and lost.
            await stack.js.delete_stream("sahool")
            await poll("no_stream", url)
            listener = await stack.nc.subscribe("sahool.events.>")
            await stack.nc.flush()
            await poll("only_a_listener", url)
            await listener.unsubscribe()
            # The stream stores the other type alone. Its event is the newest of eight and a poll
            # takes six, but a type that nobody stored goes last: the healthy one leaves.
            other = "phase9.autonomy_cycle.completed"
            await stack.js.add_stream(name="sahool", subjects=[f"sahool.events.{other}"])
            await stack.admin.execute(
                "INSERT INTO runtime_event_outbox (tenant_id, event_id, aggregate_type,"
                " aggregate_id, event_type) VALUES ($1::uuid, $2, 'plan', 'p1', $3)",
                tenant,
                f"evt_{uuid.uuid4().hex}",
                other,
            )
            with pytest.raises(workers.EventsHeldError, match="nats_no_stream_answered"):
                await workers.run_outbox_once(stack.pool, batch_size=6)
            partly = await stack.admin.fetch(
                "SELECT event_type, status FROM runtime_event_outbox"
                " WHERE tenant_id = $1::uuid AND event_type IN ($2, $3)",
                tenant,
                created,
                other,
            )
            await stack.admin.execute(
                "DELETE FROM runtime_event_outbox WHERE tenant_id = $1::uuid AND event_type = $2",
                tenant,
                other,
            )
            # No stream for either type, and then one for the newer: the older type's queue is
            # longer than a poll, and the one that is stored again leaves all the same.
            await stack.js.delete_stream("sahool")
            queue, newest = [f"evt_{uuid.uuid4().hex}" for _ in range(8)], f"evt_{uuid.uuid4().hex}"
            for event_id in (*queue, newest):
                await stack.admin.execute(
                    "INSERT INTO runtime_event_outbox (tenant_id, event_id, aggregate_type,"
                    " aggregate_id, event_type, created_at) VALUES ($1::uuid, $2, 'plan', 'p1',"
                    " $3, now() - make_interval(hours => $4))",
                    tenant,
                    event_id,
                    other if event_id == newest else created,
                    0 if event_id == newest else 2,
                )
            with pytest.raises(workers.EventsHeldError):
                await workers.run_outbox_once(stack.pool)
            both = set(workers._UNSTORED_TYPES)
            await stack.js.add_stream(name="sahool", subjects=[f"sahool.events.{other}"])
            for _ in range(4):
                with contextlib.suppress(workers.EventsHeldError):
                    await workers.run_outbox_once(stack.pool, batch_size=6)
            still = list(workers._UNSTORED_TYPES)
            again = await stack.admin.fetchval(
                "SELECT status FROM runtime_event_outbox WHERE event_id = $1", newest
            )
            await stack.admin.execute(
                "DELETE FROM runtime_event_outbox WHERE event_id = ANY($1::text[])",
                [*queue, newest],
            )
            await stack.js.delete_stream("sahool")
            await contract.ensure_stream(stack.js, apply=True)
            await stack.admin.execute(
                "UPDATE runtime_event_outbox SET status = 'pending', attempts = 0"
                " WHERE tenant_id = $1::uuid",
                tenant,
            )
            await poll("back", url)
            stored: list = []
            for _ in range(50):  # the stream can count a message a moment before it serves it
                with contextlib.suppress(NotFoundError):
                    stored = [
                        (await stack.js.get_msg("sahool", seq)).headers["Nats-Msg-Id"]
                        for seq in (1, 2, 3)
                    ]
                    break
                await asyncio.sleep(0.1)
            kept = (await stack.js.stream_info("sahool")).state.messages
            # Among healthy events the oldest leave first, in whatever order they were written:
            # with more events than a poll takes, one could otherwise wait for ever.
            await stack.admin.execute(
                "DELETE FROM runtime_event_outbox WHERE tenant_id = $1::uuid", tenant
            )
            ages = [n * 7 % 30 for n in range(30)]  # hours, every one once
            await stack.admin.executemany(
                "INSERT INTO runtime_event_outbox (tenant_id, event_id, aggregate_type,"
                " aggregate_id, event_type, created_at) VALUES ($1::uuid, $2, 'plan', 'p1', $3,"
                " now() - make_interval(hours => $4))",
                [(tenant, f"evt_{uuid.uuid4().hex}", created, age) for age in ages],
            )
            left_first = []
            for _ in range(3):
                await workers.run_outbox_once(stack.pool, batch_size=5)
                left_first.append(
                    await stack.admin.fetchval(
                        "SELECT (extract(epoch FROM now() - min(created_at)) / 3600)::int"
                        " FROM runtime_event_outbox WHERE tenant_id = $1::uuid"
                        " AND status = 'pending'",
                        tenant,
                    )
                )
        finally:
            await stack.admin.execute(
                "DELETE FROM runtime_event_outbox WHERE tenant_id = $1::uuid", tenant
            )

    assert left_first == [24, 19, 14]
    assert [(b["current_state"], b["last_success_at"]) for b in beats] == [("waiting", None)] * 2
    assert beats[1]["last_error"].startswith("6 events held: nats_connect_failed"), beats
    held = [("pending", 0, True)] * 6
    for name, reason in (
        ("refused", "authorization violation"),
        ("unset", "nats_url_missing"),
        ("down", "nats_connect_failed: NoServersError"),
        ("silent", "timeout"),
    ):
        answers, rows, seconds = seen[name]
        # Logged in, the client refuses the two events over the limit by itself if their turn
        # comes before the outage is seen: a claimed batch has no order.
        if name == "silent":
            rows = [
                held[n] if n in (0, too_large) and row == ("failed", 1, True) else row
                for n, row in enumerate(rows)
            ]
        assert rows == held, name
        for answer in answers:
            assert str(answer).startswith("6 events held: "), (name, answer)
            assert reason in answer.lower() or reason in answer, (name, answer)
            assert password not in answer
        assert seconds < 15, name  # one wait per poll, whatever the number of events
    # A claimed batch has no order: what is at fault itself may be tried before the outage is seen.
    for name in ("no_stream", "only_a_listener"):
        answers, rows, seconds = seen[name]
        assert " events held: nats_no_" in str(answers[0]), (name, answers)
        assert rows[3:6] == [("pending", 0, True)] * 3, (name, rows)
        assert "published" not in {status for status, _, _ in rows}, name
        assert seconds < 15, name
    assert {row["status"] for row in partly if row["event_type"] == other} == {"published"}
    assert "published" not in {row["status"] for row in partly if row["event_type"] == created}
    assert (both, still) == ({created, other}, [created])
    assert again == "published"
    answers, rows, _ = seen["back"]
    assert (answers, [status for status, _, _ in rows]) == (
        [7],
        ["failed"] * 3 + ["published"] * 3 + ["failed"],
    )
    assert [attempts for n, (_, attempts, _) in enumerate(rows) if n not in (0, too_large)] == (
        [1] * 5
    )
    assert (sorted(stored), kept) == (sorted(events[3:]), 3)


async def test_a_plugin_execution_is_asked_for_once_and_not_lost_in_an_outage(
    tmp_path, monkeypatch
):
    """The row was settled before it was sent: with the broker away the request was lost."""
    _platform_path()
    from api import phase_runtime_workers as workers

    broker = _Broker(tmp_path, repo_permissions=True)
    tenant = str(uuid.uuid4())
    monkeypatch.setenv("PLUGIN_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("PLUGIN_EXECUTOR_URL", "http://executor.invalid")
    seen: list = []
    async with _Stack(broker) as stack:
        for name in ("a", "b"):
            await stack.admin.execute(
                "INSERT INTO marketplace_plugin_execution_runs (tenant_id, app_id,"
                " installation_id, execution_id, action, decision, required_permission,"
                " idempotency_key, payload_digest, sandbox_policy) VALUES ($1::uuid, 'a', 'i',"
                " $2, 'run', 'allow', 'p', $2, 'd', $3::jsonb)",
                tenant,
                f"exec_{name}_{tenant}",
                json.dumps({"network": "deny", "timeout_seconds": 5}),
            )

        async def poll(url: str) -> None:
            monkeypatch.setenv("NATS_URL", url)
            try:
                answer = await workers.run_plugin_once(stack.pool)
            except Exception as exc:  # noqa: BLE001 - recorded and judged below
                answer = type(exc).__name__
            rows = await stack.admin.fetch(
                "SELECT status, claim_token IS NULL AS free FROM marketplace_plugin_execution_runs"
                " WHERE tenant_id = $1::uuid",
                tenant,
            )
            seen.append((answer, sorted(tuple(r) for r in rows)))

        login = "nats://sahool-plugin-runtime-worker:" + broker.env["NATS_PLUGIN_WORKER_PASSWORD"]
        url = f"{login}@127.0.0.1:{broker.port}"
        try:
            await poll("")
            broker.stop()
            await poll(url)
            await broker.start()
            await poll(url)
            await poll(url)
        finally:
            await stack.admin.execute(
                "DELETE FROM marketplace_plugin_execution_runs WHERE tenant_id = $1::uuid", tenant
            )
    unset, held, asked, again = seen
    assert unset == held == ("EventsHeldError", [("planned", True)] * 2)
    assert asked == (2, [("queued", True)] * 2)
    assert again == (0, asked[1])


async def test_a_plugin_execution_that_may_have_been_sent_is_not_asked_for_again(
    tmp_path, monkeypatch
):
    """Only an error that proves the request did not arrive puts it back, and only a row still as
    this worker left it."""
    _platform_path()
    from api import phase_runtime_workers as workers

    broker = _Broker(tmp_path, repo_permissions=True)
    monkeypatch.setenv("PLUGIN_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("PLUGIN_EXECUTOR_URL", "http://executor.invalid")
    seen: dict = {}
    async with _Stack(broker) as stack:

        async def one_poll(
            name: str, meanwhile: str | None, error: Exception | None, status: str = "planned"
        ) -> None:
            """Two executions; ``meanwhile`` runs while the first is being sent.

            A claimed batch has no order: "first" is the one that was tried first."""
            tenant, tried = str(uuid.uuid4()), []
            for number, execution in enumerate(("a", "b")):
                await stack.admin.execute(
                    "INSERT INTO marketplace_plugin_execution_runs (tenant_id, app_id,"
                    " installation_id, execution_id, action, decision, required_permission,"
                    " idempotency_key, payload_digest, sandbox_policy, created_at, status) VALUES"
                    " ($1::uuid, 'a', 'i', $2, 'run', 'allow', 'p', $2, 'd', $3::jsonb,"
                    " now() + make_interval(secs => $4), $5)",
                    tenant,
                    execution,
                    json.dumps({"network": "deny", "timeout_seconds": 5}),
                    float(number),
                    status,
                )

            async def send(_subject, payload, *, msg_id=None, one_try=False):
                tried.append((payload["execution_id"], one_try))
                if meanwhile and len(tried) == 1:
                    await stack.admin.execute(meanwhile, tenant, tried[0][0])
                if error is not None:
                    raise error

            monkeypatch.setattr(workers, "_publish_nats", send)
            try:
                try:
                    answer = await workers.run_plugin_once(stack.pool)
                except workers.EventsHeldError:
                    answer = "held"
                except (ConnectionError, RuntimeError) as exc:
                    answer = str(exc)
                rows = await stack.admin.fetch(
                    "SELECT status FROM marketplace_plugin_execution_runs"
                    " WHERE tenant_id = $1::uuid ORDER BY execution_id <> $2",
                    tenant,
                    tried[0][0],
                )
                modes = [one_try for _, one_try in tried]
                seen[name] = answer, modes, [row["status"] for row in rows]
            finally:
                await stack.admin.execute(
                    "DELETE FROM marketplace_plugin_execution_runs WHERE tenant_id = $1::uuid",
                    tenant,
                )

        runs = "UPDATE marketplace_plugin_execution_runs SET"
        away = workers.BrokerNotReachedError("away")
        await one_poll("dropped", None, ConnectionError("dropped after connecting"))
        await one_poll("closed", None, RuntimeError("closed after sending"))
        await one_poll("away", None, away)
        await one_poll("pending", None, away, "pending")
        await one_poll(
            "cancelled",
            f"{runs} status = 'cancelled' WHERE tenant_id = $1::uuid AND execution_id = $2",
            away,
        )
        await one_poll(
            "taken",
            f"{runs} claim_token = gen_random_uuid() WHERE tenant_id = $1::uuid"
            " AND execution_id <> $2",
            None,
        )
        await one_poll(
            "claimed",
            f"{runs} claim_token = gen_random_uuid() WHERE tenant_id = $1::uuid"
            " AND execution_id = $2",
            away,
        )
    first = [True]  # one execution tried, once
    assert seen["dropped"] == ("dropped after connecting", first, ["queued", "planned"])
    assert seen["closed"] == ("closed after sending", first, ["queued", "planned"])
    assert seen["away"] == ("held", first, ["planned", "planned"])  # one wait per poll
    assert seen["pending"] == ("held", first, ["pending", "pending"])
    assert seen["cancelled"] == ("held", first, ["cancelled", "planned"])
    assert seen["taken"][1:] == (first, ["queued", "planned"])  # another worker's by then
    assert seen["claimed"] == ("held", first, ["queued", "planned"])  # held by another: left alone


async def test_only_an_allowed_plugin_execution_is_asked_for(tmp_path, monkeypatch):
    """The answer is written on the row, and nobody would see a refused one go out all the same."""
    _platform_path()
    from api import phase_runtime_workers as workers

    monkeypatch.setenv("PLUGIN_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("PLUGIN_EXECUTOR_URL", "http://executor.invalid")
    tenant, asked = str(uuid.uuid4()), []

    async def send(_subject, payload, *, msg_id=None, one_try=False):
        asked.append(payload["execution_id"])

    monkeypatch.setattr(workers, "_publish_nats", send)
    limits = {"network": "deny", "timeout_seconds": 5}
    async with _Stack(_Broker(tmp_path, repo_permissions=True)) as stack:

        async def poll(*wanted: tuple[str, str, dict]) -> dict:
            for execution, decision, sandbox in wanted:
                await stack.admin.execute(
                    "INSERT INTO marketplace_plugin_execution_runs (tenant_id, app_id,"
                    " installation_id, execution_id, action, decision, required_permission,"
                    " idempotency_key, payload_digest, sandbox_policy) VALUES ($1::uuid, 'a', 'i',"
                    " $2, 'run', $3, 'p', $2, 'd', $4::jsonb)",
                    tenant,
                    execution,
                    decision,
                    json.dumps(sandbox),
                )
            await workers.run_plugin_once(stack.pool)
            rows = await stack.admin.fetch(
                "SELECT execution_id, status FROM marketplace_plugin_execution_runs"
                " WHERE tenant_id = $1::uuid",
                tenant,
            )
            return dict(tuple(row) for row in rows)

        try:
            judged = await poll(
                ("denied", "deny", limits),
                ("waits for a person", "review", limits),
                ("no sandbox", "allow", {}),
                ("allowed", "allow", limits),
            )
            sent = list(asked)
            monkeypatch.setenv("PLUGIN_EXECUTION_ENABLED", "false")
            off = await poll(("switched off", "allow", limits))
        finally:
            await stack.admin.execute(
                "DELETE FROM marketplace_plugin_execution_runs WHERE tenant_id = $1::uuid", tenant
            )
    assert (sent, asked) == (["allowed"], ["allowed"])
    blocked = dict.fromkeys(("denied", "waits for a person", "no sandbox"), "blocked")
    assert judged == blocked | {"allowed": "queued"}
    assert off == judged | {"switched off": "blocked"}


async def test_a_refused_plugin_execution_waits_and_holds_no_other(tmp_path, monkeypatch, caplog):
    """A refusal took the worker out of its loop: the request was lost, marked as sent, and the
    rest of its batch stayed claimed until the lease ran out."""
    _platform_path()
    from api import phase_runtime_workers as workers

    broker = _Broker(tmp_path, repo_permissions=True, max_payload=4096)
    granted = broker.conf.read_text(encoding="utf-8")
    subject = '"sahool.plugin.execution.requested"'
    assert granted.count(subject) == 1
    broker.conf.write_text(granted.replace(subject, '"sahool.nothing"'), encoding="utf-8")
    tenant, batch = str(uuid.uuid4()), 3
    names = [f"exec_{n}_{tenant}" + "x" * 5000 for n in range(batch)] + [f"exec_{tenant}"]
    monkeypatch.setenv("PLUGIN_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("PLUGIN_EXECUTOR_URL", "http://executor.invalid")
    login = "nats://sahool-plugin-runtime-worker:" + broker.env["NATS_PLUGIN_WORKER_PASSWORD"]
    monkeypatch.setenv("NATS_URL", f"{login}@127.0.0.1:{broker.port}")
    async with _Stack(broker) as stack:
        for number, name in enumerate(names):
            await stack.admin.execute(
                "INSERT INTO marketplace_plugin_execution_runs (tenant_id, app_id,"
                " installation_id, execution_id, action, decision, required_permission,"
                " idempotency_key, payload_digest, sandbox_policy, created_at) VALUES"
                " ($1::uuid, 'a', 'i', $2, 'run', 'allow', 'p', $2, 'd', $3::jsonb,"
                " now() - make_interval(hours => $4))",
                tenant,
                name,
                json.dumps({"network": "deny", "timeout_seconds": 5}),
                batch + 1 - number,
            )

        async def poll() -> list:
            await workers.run_plugin_once(stack.pool, batch_size=batch)
            rows = await stack.admin.fetch(
                "SELECT status, claim_token IS NULL AS free FROM marketplace_plugin_execution_runs"
                " WHERE tenant_id = $1::uuid ORDER BY created_at",
                tenant,
            )
            assert all(row["free"] for row in rows)
            return [row["status"] for row in rows]

        def said() -> list[str]:
            lines = [r.getMessage() for r in caplog.records]
            return [line.rsplit("(", 1)[1] for line in lines if "plugin execution" in line]

        try:
            first, after_first = await poll(), said()
            second, after_second = await poll(), said()
            broker.stop()
            broker.conf.write_text(granted, encoding="utf-8")
            await broker.start()
            heard = await nats.connect(broker.url)
            sub = await heard.subscribe("sahool.plugin.execution.requested")
            await heard.flush()
            for _ in range(60):  # 3 polls in 4 take it
                healed = await poll()
                if healed[-1] != "planned":
                    break
            await poll()
            sent = [json.loads((await sub.next_msg(5)).data)["execution_id"]]
            with pytest.raises(nats.errors.TimeoutError):
                await sub.next_msg(0.5)
            await heard.close()
        finally:
            await stack.admin.execute(
                "DELETE FROM marketplace_plugin_execution_runs WHERE tenant_id = $1::uuid", tenant
            )
    assert first == second == ["planned"] * (batch + 1)
    assert len(after_first) == batch and all("nats_event_too_large" in w for w in after_first)
    assert len(after_second) == batch + 1, "the later one was tried, the others were not said twice"
    assert "nats_refused_event" in after_second[-1]
    assert (healed, sent) == (["planned"] * batch + ["queued"], names[batch:])


async def test_refused_plugin_events_do_not_hold_the_later_ones(tmp_path, monkeypatch, caplog):
    """A refused plugin event has no attempt limit. A batch of them, the oldest, was claimed on
    every poll and no later event was ever tried. An outage refuses none, and is waited for once."""
    _platform_path()
    from api import phase_runtime_workers as workers

    broker = _Broker(tmp_path, repo_permissions=True)
    tenant, batch = str(uuid.uuid4()), 3
    seen: dict = {}
    async with _Stack(broker) as stack:
        for number in range(batch + 2):
            await stack.admin.execute(
                "INSERT INTO marketplace_plugin_runtime_events (tenant_id, app_id,"
                " installation_id, execution_id, event_id, event_type, created_at) VALUES"
                " ($1::uuid, 'a', 'i', 'e', $2, $3, now() + make_interval(secs => $4))",
                tenant,
                f"evt_{uuid.uuid4().hex}",
                "plugin.not_allowed" if number < batch else "field.updated",
                float(number),
            )

        async def poll(name: str, url: str) -> None:
            monkeypatch.setenv("NATS_URL", url)
            started = time.monotonic()
            try:
                answer = await workers.run_plugin_once(stack.pool, batch_size=batch)
            except workers.EventsHeldError as exc:  # the loop writes it in the heartbeat
                answer = str(exc)
            rows = await stack.admin.fetch(
                "SELECT status FROM marketplace_plugin_runtime_events"
                " WHERE tenant_id = $1::uuid ORDER BY created_at",
                tenant,
            )
            seen[name] = [row["status"] for row in rows], time.monotonic() - started, answer

        login = "nats://sahool-plugin-runtime-worker:" + broker.env["NATS_PLUGIN_WORKER_PASSWORD"]
        try:
            async with await asyncio.start_server(_silent_after_connect, "127.0.0.1", 0) as silent:
                port = silent.sockets[0].getsockname()[1]
                await poll("silent", f"nats://127.0.0.1:{port}")
            await poll("unset", "")
            await poll("first", f"{login}@127.0.0.1:{broker.port}")
            await poll("second", f"{login}@127.0.0.1:{broker.port}")
            await poll("away with refused ones", "")
            # Refused once by a wrong permission since put right: older refused ones do not hold them.
            await stack.admin.execute(
                "UPDATE marketplace_plugin_runtime_events SET status = 'failed'"
                " WHERE tenant_id = $1::uuid AND event_type = 'field.updated'",
                tenant,
            )
            for _ in range(60):  # 9 polls in 10 take one of the two
                await poll("healed", f"{login}@127.0.0.1:{broker.port}")
                if seen["healed"][0] == seen["second"][0]:
                    break
        finally:
            await stack.admin.execute(
                "DELETE FROM marketplace_plugin_runtime_events WHERE tenant_id = $1::uuid", tenant
            )

    assert seen["silent"][0] == ["pending"] * (batch + 2)
    assert seen["silent"][1] < 9, "one wait per poll (5 s), not one per event"
    assert seen["unset"][0] == ["pending"] * (batch + 2)
    for name in ("silent", "unset"):
        assert seen[name][2].startswith(f"plugin requests held ({batch + 2} events waiting): ")
    assert "nats_url_missing" in seen["unset"][2]
    # A refused event is tried again too, so the count that the heartbeat tells holds it.
    assert seen["away with refused ones"][2].startswith(
        f"plugin requests held ({batch} events waiting): "
    )
    assert (seen["first"][2], seen["second"][2]) == (batch, batch)
    assert seen["first"][0] == ["failed"] * batch + ["pending"] * 2
    assert seen["second"][0] == ["failed"] * batch + ["published"] * 2
    assert seen["healed"][0] == seen["second"][0]
    refusals = [r.getMessage() for r in caplog.records if "plugin event" in r.getMessage()]
    assert len(refusals) == batch and all("nats_refused_event" in r for r in refusals)
