"""DATA-01 PR-2 live: each owner task event gives exactly one platform event.

The owner (field-management-service store functions, in-process) creates and updates a task; its
outbox holds TASK_CREATED and TASK_UPDATED. ``api.routers.tasks.relay_task_events`` copies them
through the platform's own ``EventBus.emit``, commits, and only then acks them at the owner.

Every case runs twice on a real PostgreSQL, as a role RLS applies to: with v18's ``emit_event``
(payload hash and calendar day) and with v318's (a command id only, so two relays of one owner
event are two events unless the relay itself stops them). The platform's two event tables live in
a throwaway schema in front of ``public``, so both variants run on one migrated database, a commit
can be made to fail, and nothing is left behind in the append-only ``events``.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

# Switch read before any import (test_certification_switch_precedes_importorskip): on the
# certifying CI step a missing dependency or an unset database fails the run, not a skip.
_CERTIFICATION_REQUIRED = os.getenv("FIELD_TASK_AUTHORITY_CERTIFICATION_REQUIRED") == "1"
asyncpg = (
    importlib.import_module("asyncpg")
    if _CERTIFICATION_REQUIRED
    else pytest.importorskip("asyncpg")
)
DSN = os.getenv("TEST_DATABASE_URL") or ""
ADMIN = os.getenv("TEST_DATABASE_ADMIN_URL") or DSN
if _CERTIFICATION_REQUIRED and not DSN:
    raise RuntimeError("FIELD_TASK_AUTHORITY_CERTIFICATION_REQUIRED=1 needs TEST_DATABASE_URL")
pytestmark.append(pytest.mark.skipif(not DSN, reason="declared skip (not a pass): no database"))
ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
SQUARE = json.dumps(
    {
        "type": "Polygon",
        "coordinates": [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15.01], [44, 15]]],
    }
)
NOTHING = {"relayed": 0, "duplicates": 0, "failed": 0, "acknowledged": 0}
each_schema = pytest.mark.parametrize("schema", ["v18", "v318"])


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    os.environ.setdefault("JWT_SECRET", "x" * 40)
    import api.main as main
    from api.routers import tasks

    return main, tasks


def _emit_event_sql(schema: str) -> str:
    """v18's ``emit_event`` from its migration, then v318's whole file for the v318 variant."""
    v18 = (ROOT / "migrations/v18_entity_ids_text.sql").read_text(encoding="utf-8")
    sql = re.search(r"CREATE OR REPLACE FUNCTION emit_event\(.*?\$\$ LANGUAGE plpgsql;", v18, re.S)[
        0
    ]
    if schema == "v318":
        # The migration itself once it is in the tree; until then the copy taken from its branch.
        name = "v318_event_identity_and_trace_threads.sql"
        path = ROOT / "migrations" / name
        path = path if path.is_file() else ROOT / "tests_v9/fixtures" / name
        sql += "\n" + path.read_text(encoding="utf-8")
    return sql


class _World:
    """A tenant with one field, the owner in-process, the platform's events in their own schema."""

    def __init__(self, monkeypatch, main, client):
        self.monkeypatch, self.main, self.client = monkeypatch, main, client
        self.tenant, self.field = str(uuid.uuid4()), f"f-{uuid.uuid4().hex[:10]}"
        self.ns = f"relay_{uuid.uuid4().hex[:12]}"
        self.role: str | None = None
        self.pools: list = []

    async def open(self, schema: str):
        from tests_v9.field_task_owner_inprocess import install

        self.admin = await asyncpg.connect(ADMIN)
        app = await asyncpg.connect(DSN)
        try:
            login, bypass = await app.fetchrow(
                "SELECT rolname, rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
        finally:
            await app.close()
        if bypass:  # the shared CI run connects as the owner: act as a role RLS applies to
            self.role = login = f"{self.ns}_role"
            await self.admin.execute(
                f'CREATE ROLE "{login}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                f'GRANT USAGE ON SCHEMA public TO "{login}";'
                f'GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO "{login}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{login}";'
            )
        await self.admin.execute(
            f"""CREATE SCHEMA {self.ns};
            CREATE TABLE {self.ns}.events (LIKE public.events INCLUDING ALL);
            CREATE TABLE {self.ns}.event_outbox (LIKE public.event_outbox INCLUDING ALL);
            ALTER TABLE {self.ns}.events ENABLE ROW LEVEL SECURITY;
            CREATE POLICY tenant_isolation ON {self.ns}.events
                USING (tenant_id::text = NULLIF(current_setting('app.current_tenant', true), ''));
            SET search_path = {self.ns}, public;"""
        )
        await self.admin.execute(_emit_event_sql(schema))
        await self.admin.execute(
            f'GRANT USAGE ON SCHEMA {self.ns} TO "{login}";'
            f'GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA {self.ns} TO "{login}"'
        )
        await self.admin.execute(
            "INSERT INTO fields (field_id, name, tenant_id, geometry)"
            " VALUES ($1, $1, $2::uuid, $3::jsonb)",
            self.field,
            self.tenant,
            SQUARE,
        )
        install(self.monkeypatch, DSN, self.role)
        self.owner_call = self.client._owner_call
        await self.use_pool()

    async def use_pool(self, **options):
        """Serve the platform from a pool that finds its event tables in the throwaway schema."""

        async def act(conn):
            if self.role:
                await conn.execute(f'SET ROLE "{self.role}"')

        settings = {
            "search_path": f"{self.ns}, public",
            "timezone": options.pop("tz", "UTC"),
            "application_name": self.ns,
        }
        pool = await asyncpg.create_pool(
            DSN, min_size=1, setup=act, server_settings=settings, **{"max_size": 4, **options}
        )
        self.pools.append(pool)
        self.monkeypatch.setattr(self.main, "_DB_POOL", pool)
        return pool

    async def close(self):
        for pool in self.pools:
            await pool.close()
        await self.admin.execute(f"DROP SCHEMA IF EXISTS {self.ns} CASCADE")
        for table in ("field_task_event_outbox", "field_tasks", "fields"):
            await self.admin.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", self.tenant)
        if self.role:
            await self.admin.execute(f'DROP OWNED BY "{self.role}"; DROP ROLE "{self.role}"')
        await self.admin.close()

    def on_owner_call(self, hook):
        """Run ``hook(is_ack, call)`` around the owner calls; ``call()`` reaches the owner."""

        async def wrapped(method, path, tenant_id, **kwargs):
            return await hook(
                path == self.client.OWNER_ACK_PATH,
                lambda: self.owner_call(method, path, tenant_id, **kwargs),
            )

        self.monkeypatch.setattr(self.client, "_owner_call", wrapped)

    def owner_answers(self):
        self.monkeypatch.setattr(self.client, "_owner_call", self.owner_call)

    async def task(self) -> str:
        created = await self.client.owner_create_task(
            self.tenant,
            {
                "field_id": self.field,
                "task_type": "irrigation",
                "source_event_type": "weather_operation_plan",
                "event_payload": {"source": "weather_operation_plan"},
            },
            "relay-" + uuid.uuid4().hex,
        )
        return created["task"]["task_id"]

    async def relay(self):
        """The platform's runtime entry: None when the relay was deferred."""
        return await self.client.relay_after_owner_write(self.tenant)

    async def owner_ids(self) -> list[str]:
        return [
            str(r["event_id"])
            for r in await self.admin.fetch(
                "SELECT event_id FROM field_task_event_outbox WHERE tenant_id = $1::uuid"
                " ORDER BY created_at",
                self.tenant,
            )
        ]

    async def pending(self) -> int:
        return await self.admin.fetchval(
            "SELECT count(*) FROM field_task_event_outbox"
            " WHERE tenant_id = $1::uuid AND delivered_at IS NULL",
            self.tenant,
        )

    async def events(self) -> list[tuple[str, str]]:
        """(type, owner event id) of the committed platform events, and one NATS row for each."""
        rows = await self.admin.fetch(
            f"SELECT event_type, tenant_id::text AS tenant, payload->>'owner_event_id' AS owner,"
            f" (SELECT count(*) FROM {self.ns}.event_outbox o WHERE o.event_id = e.event_id) AS sent"
            f" FROM {self.ns}.events e ORDER BY seq"
        )
        assert all(r["tenant"] == self.tenant and r["sent"] == 1 for r in rows)
        return [(r["event_type"], r["owner"]) for r in rows]


def _run(monkeypatch, schema, case):
    main, client = _platform()

    async def go():
        world = _World(monkeypatch, main, client)
        try:
            await world.open(schema)
            await case(world)
        finally:
            await world.close()

    asyncio.run(go())


@each_schema
def test_owner_events_are_relayed_once_and_per_tenant(monkeypatch, schema):
    async def case(w):
        task_id = await w.task()
        await w.client.owner_update_task(w.tenant, task_id, {"status": "in_progress"})
        theirs = await w.client.relay_task_events(str(uuid.uuid4()))
        first = await w.client.relay_task_events(w.tenant)
        second = await w.client.relay_task_events(w.tenant)
        assert theirs == second == NOTHING
        assert first == {**NOTHING, "relayed": 2, "acknowledged": 2}
        assert await w.pending() == 0  # read at the owner: the reported count is not proof
        created, updated = await w.owner_ids()
        assert await w.events() == [("task.created", created), ("task.updated", updated)]

    _run(monkeypatch, schema, case)


@each_schema
def test_the_two_schemas_differ_in_what_emit_event_deduplicates(monkeypatch, schema):
    """The control: without it the v318 cases could silently run on v18's function."""

    async def case(w):
        emit = (
            "SELECT emit_event('task.updated', 'task', 't-1', $1::uuid, '{\"n\": 1}'::jsonb,"
            " 'system', NULL, NULL, '2026-01-01T00:00:00Z')"
        )
        ids = [await w.admin.fetchval(emit, w.tenant) for _ in range(2)]
        assert ids[0] is not None
        assert (ids[1] is None) == (schema == "v18")

    _run(monkeypatch, schema, case)


@each_schema
def test_a_failed_platform_commit_leaves_the_event_pending_at_the_owner(monkeypatch, schema):
    async def case(w):
        await w.task()
        await w.admin.execute(
            f"""CREATE FUNCTION {w.ns}.refuse() RETURNS trigger LANGUAGE plpgsql AS
                $$ BEGIN RAISE EXCEPTION 'the commit fails'; END $$;
            CREATE CONSTRAINT TRIGGER refuse_commit AFTER INSERT ON {w.ns}.events
                DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {w.ns}.refuse();"""
        )
        assert await w.relay() is None
        assert await w.events() == []
        assert await w.pending() == 1, "acked an event the platform never committed: it is lost"
        await w.admin.execute(f"DROP TRIGGER refuse_commit ON {w.ns}.events")
        assert await w.relay() == {**NOTHING, "relayed": 1, "acknowledged": 1}
        assert [owner for _, owner in await w.events()] == await w.owner_ids()

    _run(monkeypatch, schema, case)


@each_schema
@pytest.mark.parametrize(
    "stop",
    ["ack never sent", "ack reply lost", "backend killed after the ack", "cancelled after the ack"],
)
def test_a_relay_stopped_at_the_ack_leaves_exactly_one_event(monkeypatch, schema, stop):
    async def case(w):
        await w.task()
        committed = []

        async def stop_at_the_ack(is_ack, call):
            if not is_ack:
                return await call()
            committed.append(len(await w.events()))
            if stop == "ack never sent":
                raise w.client.TaskOwnerUnavailable(stop)
            answer = await call()
            if stop == "ack reply lost":
                raise w.client.TaskOwnerUnavailable(stop)
            if stop == "cancelled after the ack":
                asyncio.current_task().cancel()
                await asyncio.sleep(0)
            await w.admin.fetch(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity"
                " WHERE application_name = $1",
                w.ns,
            )
            return answer

        w.on_owner_call(stop_at_the_ack)
        await asyncio.gather(w.relay(), return_exceptions=True)
        assert await w.pending() == (1 if stop == "ack never sent" else 0)
        w.owner_answers()
        await w.use_pool()
        again = await w.relay()
        assert [owner for _, owner in await w.events()] == await w.owner_ids()
        assert await w.pending() == 0
        seen_twice = 1 if stop == "ack never sent" else 0
        assert again == {**NOTHING, "duplicates": seen_twice, "acknowledged": seen_twice}
        assert committed == [1], "the owner was acked before the platform's commit"

    _run(monkeypatch, schema, case)


@each_schema
def test_an_event_the_platform_refuses_stays_pending_and_the_others_go_through(
    monkeypatch, schema, caplog
):
    async def case(w):
        refused = await w.task()
        await w.task()
        await w.admin.execute(
            f"ALTER TABLE {w.ns}.events ADD CONSTRAINT refuses CHECK (entity_id <> '{refused}')"
        )
        bad, good = await w.owner_ids()
        assert await w.relay() == {**NOTHING, "relayed": 1, "failed": 1, "acknowledged": 1}
        assert [owner for _, owner in await w.events()] == [good]
        assert await w.pending() == 1
        assert bad in caplog.text and "CheckViolationError" in caplog.text
        assert await w.relay() == {**NOTHING, "failed": 1}  # alone: nothing to ack
        await w.admin.execute(f"ALTER TABLE {w.ns}.events DROP CONSTRAINT refuses")
        assert await w.relay() == {**NOTHING, "relayed": 1, "acknowledged": 1}
        assert sorted(owner for _, owner in await w.events()) == sorted([bad, good])

    _run(monkeypatch, schema, case)


@each_schema
def test_two_concurrent_relays_write_each_event_once(monkeypatch, schema):
    async def case(w):
        await w.client.owner_update_task(w.tenant, await w.task(), {"status": "in_progress"})
        both_read = asyncio.Barrier(2)

        async def read_together(is_ack, call):
            answer = await call()
            if not is_ack:
                await asyncio.wait_for(both_read.wait(), 10)
            return answer

        w.on_owner_call(read_together)
        results = await asyncio.gather(w.relay(), w.relay())
        assert [owner for _, owner in await w.events()] == await w.owner_ids()
        assert sorted(r["relayed"] for r in results) == [0, 2]
        assert sorted(r["duplicates"] for r in results) == [0, 2]
        assert await w.pending() == 0

    _run(monkeypatch, schema, case)


@each_schema
def test_a_replay_on_another_calendar_day_is_a_duplicate(monkeypatch, schema):
    """v18's key takes the day in the session's time zone, v318's has no day: neither may matter."""

    async def case(w):
        await w.task()
        late = (datetime.now(UTC) - timedelta(days=2)).replace(hour=22, minute=30)
        await w.admin.execute(
            "UPDATE field_task_event_outbox SET created_at = $2 WHERE tenant_id = $1::uuid",
            w.tenant,
            late,
        )
        assert (await w.relay())["relayed"] == 1
        # The event comes back two days later, on sessions where that instant is the next day.
        await w.admin.execute(
            "UPDATE field_task_event_outbox SET delivered_at = NULL WHERE tenant_id = $1::uuid",
            w.tenant,
        )
        await w.use_pool(tz="Asia/Aden")
        assert await w.relay() == {**NOTHING, "duplicates": 1, "acknowledged": 1}
        assert [owner for _, owner in await w.events()] == await w.owner_ids()

    _run(monkeypatch, schema, case)


def test_the_relay_holds_no_connection_while_the_owner_answers(monkeypatch):
    async def case(w):
        await w.task()
        pool = await w.use_pool(max_size=1)
        free = []

        async def take_the_only_connection(is_ack, call):
            async with pool.acquire(timeout=1) as conn:
                free.append(await conn.fetchval("SELECT 1"))
            return await call()

        w.on_owner_call(take_the_only_connection)
        assert await w.relay() == {**NOTHING, "relayed": 1, "acknowledged": 1}
        assert free == [1, 1]

    _run(monkeypatch, "v18", case)


def test_a_relay_waits_a_bounded_time_for_another_one(monkeypatch):
    async def case(w):
        await w.task()
        w.monkeypatch.setattr(w.client, "RELAY_LOCK_TIMEOUT_MS", 200)
        async with w.admin.transaction():
            await w.admin.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                f"field-task-relay:{w.tenant}",
            )
            assert await asyncio.wait_for(w.relay(), 10) is None
            assert (await w.events(), await w.pending()) == ([], 1)
        assert (await w.relay())["relayed"] == 1

    _run(monkeypatch, "v18", case)
