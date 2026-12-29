"""weather-signal-engine split writer on a migrated Postgres (live PG, restricted roles).

The engine replaces a field's current weather signals with delete-then-insert inside one
transaction per field. Two writers for the same (tenant, field) used to race: each DELETE runs
before the other's INSERT commits, so neither sees the other's rows and both insert. The fix
takes ``pg_advisory_xact_lock`` keyed on (tenant, field) in its own statement before the DELETE,
so READ COMMITTED refreshes the snapshot after the wait. ``_write_scoped`` sets
``app.current_tenant`` for the transaction, which the FORCE RLS ``tenant_isolation`` policy of
``weather_signals`` (v74, WITH CHECK through ``sahool_effective_tenant_id()``) requires. In split
mode ``run()`` refuses a writer DSN that is blank or equal to the jobs DSN, and
``verify_role_split`` refuses a reader that could write, including through membership of the
writer role (a NOINHERIT member can still ``SET ROLE`` to it).

This file drives that real code against the migrated schema through throwaway NOBYPASSRLS login
roles it creates from the admin DSN (dropped afterwards); no connection is faked. Concurrency is
made deterministic by holding the first writer's transaction open (its own real
``process_overlay`` took the lock) and polling ``pg_locks`` for the second writer's ungranted
advisory lock, never by sleeping and hoping. Each of these changes fails a test here:

* the advisory lock removed, taken after the DELETE, or taken session-scoped;
* ``tenant_id`` dropped from the lock key (another tenant on the same field_id would wait);
* the ``set_config('app.current_tenant', ...)`` in ``_write_scoped`` removed;
* the blank / equal-to-jobs writer DSN checks or ``verify_role_split`` removed from ``run()``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import sys
import time
import uuid
from datetime import UTC, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration]

_CERTIFICATION_REQUIRED = os.getenv("WEATHER_SIGNAL_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
ENGINE_MAIN = ROOT / "services" / "weather-signal-engine" / "src" / "main.py"
DSN = os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", DSN)
_WAIT_SECONDS = 15.0


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(ADMIN_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        if await conn.fetchval("SELECT to_regclass('public.weather_signals')") is None:
            return "schema not migrated (weather_signals missing)"
        if not await conn.fetchval(
            "SELECT relforcerowsecurity FROM pg_class WHERE oid = 'weather_signals'::regclass"
        ):
            return "weather_signals is not FORCE ROW LEVEL SECURITY (v74 missing)"
        if not await conn.fetchval(
            "SELECT rolsuper OR (rolbypassrls AND rolcreaterole)"
            " FROM pg_roles WHERE rolname = current_user"
        ):
            return "TEST_DATABASE_ADMIN_URL must name the schema owner (it creates roles)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        f"WEATHER_SIGNAL_CERTIFICATION_REQUIRED=1 but the live database is unusable: {_WHY}"
    )
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _load_engine():
    return _load_weather_module("weather_signal_engine_live", ENGINE_MAIN)


def _load_weather_module(module_name: str, path: Path):
    """Load the worker as its image does: ``core`` from sahool-platform, ``shared`` from root."""
    saved = {k: v for k, v in sys.modules.items() if k == "core" or k.startswith("core.")}
    foreign = any(
        not str(getattr(mod, "__file__", "") or "").startswith(str(PLATFORM))
        for mod in saved.values()
    )
    if foreign:
        for name in saved:
            sys.modules.pop(name)
    added = [p for p in (str(PLATFORM), str(ROOT)) if p not in sys.path]
    sys.path[:0] = added
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for p in added:
            sys.path.remove(p)
        if foreign:
            for name in [k for k in sys.modules if k == "core" or k.startswith("core.")]:
                sys.modules.pop(name)
            sys.modules.update(saved)


def _with_credentials(dsn: str, user: str, password: str) -> str:
    parts = urlsplit(dsn)
    host = parts.hostname or "127.0.0.1"
    netloc = f"{user}:{password}@{host}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


# One test of this file at a time, across xdist workers too: tests create and drop cluster
# roles, and one temporarily changes the owner of the shared weather_signals table.
_SERIAL_LOCK = 0x57534C49  # "WSLI"


class Live:
    """Throwaway roles: a writer, a reader, a reader that is a NOINHERIT writer member, and a
    reader that is a NOINHERIT member of a NOLOGIN group holding INSERT/DELETE."""

    def __init__(self):
        suffix = uuid.uuid4().hex[:10]
        self.writer = f"wsw_{suffix}"
        self.reader = f"wsr_{suffix}"
        self.member = f"wsm_{suffix}"
        self.group = f"wsg_{suffix}"
        self.grouped = f"wsq_{suffix}"
        self.created: list[str] = []
        self.tenant = str(uuid.uuid4())
        self.other_tenant = str(uuid.uuid4())
        self.field = f"wsf-{suffix}"
        self.dsn = {}
        self.engine = _load_engine()

    async def __aenter__(self):
        self.admin = await asyncpg.connect(ADMIN_DSN)
        try:
            # Held until self.admin closes in __aexit__; a session lock dies with its connection.
            await self.admin.execute("SELECT pg_advisory_lock($1)", _SERIAL_LOCK)
            await self._create_roles()
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        return self

    async def _create_roles(self):
        for role in (self.writer, self.reader, self.member, self.grouped):
            password = uuid.uuid4().hex
            await self.admin.execute(
                f"CREATE ROLE \"{role}\" LOGIN PASSWORD '{password}' "
                "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;"
                f'GRANT USAGE ON SCHEMA public TO "{role}";'
            )
            self.created.append(role)
            self.dsn[role] = _with_credentials(ADMIN_DSN, role, password)
        await self.admin.execute(
            f'CREATE ROLE "{self.group}" NOLOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT'
        )
        self.created.append(self.group)
        await self.admin.execute(
            f'GRANT SELECT, INSERT, DELETE ON weather_signals TO "{self.writer}";'
            f'GRANT SELECT ON weather_signals, field_weather_overlay TO "{self.reader}";'
            f'GRANT SELECT(tenant_id,field_id,geometry_version) ON fields TO "{self.reader}";'
            f'GRANT SELECT ON weather_signals, field_weather_overlay TO "{self.member}";'
            f'GRANT "{self.writer}" TO "{self.member}";'
            f'GRANT INSERT, DELETE ON weather_signals TO "{self.group}";'
            f'GRANT SELECT ON weather_signals, field_weather_overlay TO "{self.grouped}";'
            f'GRANT "{self.group}" TO "{self.grouped}";'
        )
        flags = await self.admin.fetch(
            "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = ANY($1::text[])",
            self.created,
        )
        assert len(flags) == 5 and not any(r["rolsuper"] or r["rolbypassrls"] for r in flags), (
            "the engine roles must be NOSUPERUSER NOBYPASSRLS here"
        )

    async def __aexit__(self, *exc):
        try:
            await self.admin.execute(
                "DELETE FROM weather_signals WHERE tenant_id = ANY($1::uuid[])",
                [self.tenant, self.other_tenant],
            )
        finally:
            try:
                # Every role gets its own attempt: one failed DROP must not strand the rest.
                failures = []
                for role in reversed(self.created):
                    try:
                        if not await self.admin.fetchval(
                            "SELECT 1 FROM pg_roles WHERE rolname = $1", role
                        ):
                            continue
                        await self.admin.execute(
                            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE usename = $1",
                            role,
                        )
                        await self.admin.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')
                    except Exception as error:  # noqa: BLE001 - re-raised below
                        failures.append(error)
                if failures and not any(exc):
                    raise failures[0]
            finally:
                await self.admin.close()

    def overlay(self, tenant=None) -> dict:
        """The scores row ``_RECENT_OVERLAYS_SQL`` returns, plus the evaluated hours."""
        return {
            "tenant_id": tenant or self.tenant,
            "field_id": self.field,
            "spray_suitability_score": 0.9,
            "disease_risk_score": 0.9,
            "trafficability_score": 10.0,
            "heat_stress_hours": 0,
            "frost_risk_hours": 0,
            "hours_evaluated": 24,
        }

    def signal_types(self) -> list[str]:
        records = self.engine.build_signal_records(self.field, self.tenant, self.overlay())
        types = sorted(r["signal_type"] for r in records)
        assert len(types) >= 2, f"the overlay must produce several signals: {types}"
        return types

    async def counts(self, tenant=None) -> dict[str, int]:
        rows = await self.admin.fetch(
            "SELECT signal_type, count(*) AS n FROM weather_signals"
            " WHERE tenant_id = $1::uuid AND field_id = $2 GROUP BY signal_type",
            tenant or self.tenant,
            self.field,
        )
        return {r["signal_type"]: r["n"] for r in rows}

    async def writer_pool(self):
        return await asyncpg.create_pool(
            self.dsn[self.writer], statement_cache_size=0, min_size=1, max_size=2
        )

    async def hold_first_writer(self, tenant=None):
        """Open a writer transaction whose real ``process_overlay`` has run but not committed."""
        conn = await asyncpg.connect(self.dsn[self.writer], statement_cache_size=0)
        tx = conn.transaction()
        await tx.start()
        await conn.execute(
            "SELECT set_config('app.current_tenant', $1, true)", tenant or self.tenant
        )
        inserted = await self.engine.process_overlay(conn, self.overlay(tenant))
        assert inserted == len(self.signal_types()), inserted
        return conn, tx

    async def advisory_locks(self, *, granted: bool, pid: int | None = None) -> int:
        return await self.admin.fetchval(
            "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING (pid)"
            " WHERE l.locktype = 'advisory' AND l.granted = $1 AND a.usename = $2"
            " AND ($3::int IS NULL OR l.pid = $3::int)",
            granted,
            self.writer,
            pid,
        )

    async def blocked_or_done(self, task) -> str:
        """``blocked`` once the writer waits on an advisory lock, ``done`` if it finished."""
        deadline = time.monotonic() + _WAIT_SECONDS
        while time.monotonic() < deadline:
            if task.done():
                return "done"
            if await self.advisory_locks(granted=False):
                return "blocked"
            await asyncio.sleep(0.02)
        return "timeout"


async def _settle(task, pool):
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    pool.terminate()


def test_the_split_writer_replaces_signals_under_force_rls_with_the_tenant_setting():
    async def scenario():
        async with Live() as live:
            types = live.signal_types()
            pool = await live.writer_pool()
            try:
                for _ in range(2):
                    written = await live.engine._write_scoped(pool, live.overlay())
                    assert written == len(types), written
            finally:
                pool.terminate()
            assert await live.counts() == dict.fromkeys(types, 1), (
                "a replay replaces the current signals: one row per type"
            )

            # Negative control: the same real write on the same role without the tenant
            # setting is refused by the FORCE RLS policy, so the setting is what admits it.
            conn = await asyncpg.connect(live.dsn[live.writer], statement_cache_size=0)
            try:
                with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
                    await live.engine.process_overlay(conn, live.overlay())
            finally:
                await conn.close()
            assert await live.counts() == dict.fromkeys(types, 1)

    asyncio.run(scenario())


def test_a_second_writer_for_the_same_tenant_field_waits_and_leaves_one_row_per_type():
    async def scenario():
        async with Live() as live:
            types = live.signal_types()
            first, tx = await live.hold_first_writer()
            first_pid = first.get_server_pid()
            pool = await live.writer_pool()
            second = asyncio.ensure_future(live.engine._write_scoped(pool, live.overlay()))
            try:
                assert await live.advisory_locks(granted=True, pid=first_pid) == 1, (
                    "the first writer holds one advisory lock while its transaction is open"
                )
                state = await live.blocked_or_done(second)
                assert state == "blocked", (
                    f"the second writer for the same tenant and field must wait, got {state}"
                )
                await tx.commit()
                assert await live.advisory_locks(granted=True, pid=first_pid) == 0, (
                    "the lock is transaction scoped: commit releases it"
                )
                assert await asyncio.wait_for(second, _WAIT_SECONDS) == len(types)
            finally:
                await _settle(second, pool)
                await first.close()
            assert await live.counts() == dict.fromkeys(types, 1), (
                "after the wait the second DELETE sees the first INSERT: one row per type"
            )

    asyncio.run(scenario())


def test_another_tenant_on_the_same_field_id_does_not_wait():
    async def scenario():
        async with Live() as live:
            types = live.signal_types()
            first, tx = await live.hold_first_writer()
            pool = await live.writer_pool()
            other = asyncio.ensure_future(
                live.engine._write_scoped(pool, live.overlay(live.other_tenant))
            )
            try:
                state = await live.blocked_or_done(other)
                assert state == "done", (
                    f"field_id is not global across tenants: another tenant must not wait ({state})"
                )
                assert other.result() == len(types)
                assert await live.counts(live.other_tenant) == dict.fromkeys(types, 1)
                await tx.commit()
            finally:
                await _settle(other, pool)
                await first.close()
            assert await live.counts() == dict.fromkeys(types, 1)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "case", ["blank", "spaces", "same_as_jobs", "reader_is_writer_member", "reader_in_write_group"]
)
def test_run_refuses_a_writer_that_is_not_separate(case, monkeypatch):
    async def scenario():
        async with Live() as live:
            served = []

            async def no_serve(pool, writer_pool):
                served.append(writer_pool)

            monkeypatch.setattr(live.engine, "_serve", no_serve)
            monkeypatch.setenv("SAHOOL_STARTUP_CONNECT_DEADLINE_SECONDS", "2")
            jobs = live.dsn[
                {"reader_is_writer_member": live.member, "reader_in_write_group": live.grouped}.get(
                    case, live.reader
                )
            ]
            writer = {
                "blank": "",
                "spaces": "   ",
                "same_as_jobs": jobs,
                "reader_is_writer_member": live.dsn[live.writer],
                "reader_in_write_group": live.dsn[live.writer],
            }[case]
            monkeypatch.setattr(live.engine, "JOBS_DSN", jobs)
            monkeypatch.setenv("WEATHER_SIGNAL_WRITER_DATABASE_URL", writer)
            if case in ("reader_is_writer_member", "reader_in_write_group"):
                with pytest.raises(RuntimeError, match="separation failed"):
                    await live.engine.run()
            else:
                with pytest.raises(ValueError, match="distinct weather signal writer"):
                    await live.engine.run()
            assert served == [], "a refused split must never start serving"

    asyncio.run(scenario())


def test_run_serves_a_separate_reader_and_writer(monkeypatch):
    async def scenario():
        async with Live() as live:
            served = []

            async def no_serve(pool, writer_pool):
                served.append(writer_pool)

            monkeypatch.setattr(live.engine, "_serve", no_serve)
            monkeypatch.setattr(live.engine, "JOBS_DSN", live.dsn[live.reader])
            monkeypatch.setenv("WEATHER_SIGNAL_WRITER_DATABASE_URL", live.dsn[live.writer])
            await live.engine.run()
            assert len(served) == 1 and served[0] is not None, "split mode serves the writer pool"

    asyncio.run(scenario())


# Each variant gives the reader a way to write weather_signals (or to read past RLS) other
# than the writer role itself (lab 1873-v1: R7, R8, R9, M3, M4 and the three remaining bypasses). The reader is a
# NOINHERIT login role, so every grant through a membership is reachable only by SET ROLE.
_READER_WRITE_PATHS = {
    "delete": ['GRANT DELETE ON weather_signals TO "{x}"'],
    "truncate": ['GRANT TRUNCATE ON weather_signals TO "{x}"'],
    "column_update": ['GRANT UPDATE (payload) ON weather_signals TO "{x}"'],
    "bypassrls": ['ALTER ROLE "{x}" BYPASSRLS'],
    # Not a write path, but SET ROLE to it reads every tenant's signals past the RLS policy.
    "bypassrls_member": ['CREATE ROLE "{m}" NOLOGIN NOINHERIT BYPASSRLS', 'GRANT "{m}" TO "{x}"'],
    "nested_member": [
        'CREATE ROLE "{m}" NOLOGIN NOINHERIT',
        'GRANT "{w}" TO "{m}"',
        'GRANT "{m}" TO "{x}"',
    ],
    "admin_option": ['GRANT "{w}" TO "{x}" WITH ADMIN OPTION'],
    "second_writer": [
        'CREATE ROLE "{m}" NOLOGIN NOINHERIT',
        'GRANT INSERT ON weather_signals TO "{m}"',
        'GRANT "{m}" TO "{x}"',
    ],
    "write_all_data": ['GRANT pg_write_all_data TO "{x}"'],
    "superuser_member": ['CREATE ROLE "{m}" NOLOGIN SUPERUSER', 'GRANT "{m}" TO "{x}"'],
}


@pytest.mark.parametrize("path", sorted(_READER_WRITE_PATHS))
def test_verify_role_split_refuses_a_reader_with_any_write_path(path):
    async def scenario():
        async with Live() as live:
            suffix = uuid.uuid4().hex[:10]
            x, m = f"wsx_{suffix}", f"wsy_{suffix}"
            password = uuid.uuid4().hex
            await live.admin.execute(
                f"CREATE ROLE \"{x}\" LOGIN PASSWORD '{password}' "
                "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;"
                f'GRANT USAGE ON SCHEMA public TO "{x}";'
                f'GRANT SELECT ON weather_signals, field_weather_overlay TO "{x}";'
            )
            live.created.append(x)
            for statement in _READER_WRITE_PATHS[path]:
                await live.admin.execute(statement.format(x=x, m=m, w=live.writer))
                # Recorded only once it exists, so a failed CREATE does not break teardown.
                if statement.startswith('CREATE ROLE "{m}"'):
                    live.created.append(m)
            reader = await asyncpg.connect(
                _with_credentials(ADMIN_DSN, x, password), statement_cache_size=0
            )
            writer = await asyncpg.connect(live.dsn[live.writer], statement_cache_size=0)
            try:
                with pytest.raises(RuntimeError, match="separation failed"):
                    await live.engine.verify_role_split(reader, writer)
            finally:
                await reader.close()
                await writer.close()

    asyncio.run(scenario())


def test_verify_role_split_refuses_a_reader_that_can_become_the_table_owner():
    """A NOINHERIT member of a non-superuser owner that revoked its own privileges.

    has_table_privilege sees nothing, yet SET ROLE to the owner can re-grant INSERT. The
    table's original owner is restored before teardown, so DROP OWNED never reaches it.
    """

    async def scenario():
        async with Live() as live:
            suffix = uuid.uuid4().hex[:10]
            x, owner = f"wsx_{suffix}", f"wso_{suffix}"
            password = uuid.uuid4().hex
            original = await live.admin.fetchval(
                "SELECT relowner::regrole::text FROM pg_class WHERE oid = 'weather_signals'::regclass"
            )
            await live.admin.execute(
                f"CREATE ROLE \"{x}\" LOGIN PASSWORD '{password}' "
                "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;"
                f'GRANT USAGE ON SCHEMA public TO "{x}";'
                f'GRANT SELECT ON weather_signals, field_weather_overlay TO "{x}";'
            )
            live.created.append(x)
            await live.admin.execute(
                f'CREATE ROLE "{owner}" NOLOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT'
            )
            live.created.append(owner)
            try:
                await live.admin.execute(
                    f'ALTER TABLE weather_signals OWNER TO "{owner}";'
                    f'REVOKE ALL ON weather_signals FROM "{owner}";'
                    f'GRANT "{owner}" TO "{x}";'
                )
                blind = await live.admin.fetchval(
                    "SELECT NOT has_table_privilege($1, 'weather_signals', "
                    "'INSERT,UPDATE,DELETE,TRUNCATE')",
                    owner,
                )
                assert blind, (
                    "the owner must hold no table privilege for this case to mean anything"
                )
                reader = await asyncpg.connect(
                    _with_credentials(ADMIN_DSN, x, password), statement_cache_size=0
                )
                writer = await asyncpg.connect(live.dsn[live.writer], statement_cache_size=0)
                try:
                    with pytest.raises(RuntimeError, match="separation failed"):
                        await live.engine.verify_role_split(reader, writer)
                finally:
                    await reader.close()
                    await writer.close()
            finally:
                # Back to the original owner, with the owner's own privileges it had before.
                await live.admin.execute(
                    f"ALTER TABLE weather_signals OWNER TO {original};"
                    f"GRANT ALL ON weather_signals TO {original}"
                )

    asyncio.run(scenario())


def test_verify_role_split_refuses_a_writer_that_can_become_a_superuser():
    """A NOINHERIT writer member of a NOBYPASSRLS superuser role: SET ROLE escapes RLS."""

    async def scenario():
        async with Live() as live:
            s = f"wss_{uuid.uuid4().hex[:10]}"
            await live.admin.execute(f'CREATE ROLE "{s}" NOLOGIN SUPERUSER NOBYPASSRLS')
            live.created.append(s)
            await live.admin.execute(f'GRANT "{s}" TO "{live.writer}"')
            reader = await asyncpg.connect(live.dsn[live.reader], statement_cache_size=0)
            writer = await asyncpg.connect(live.dsn[live.writer], statement_cache_size=0)
            try:
                with pytest.raises(RuntimeError, match="separation failed"):
                    await live.engine.verify_role_split(reader, writer)
            finally:
                await reader.close()
                await writer.close()

    asyncio.run(scenario())


def test_same_issue_preserves_row_version_and_forecast_horizon():
    async def scenario():
        async with Live() as live:
            pool = await live.writer_pool()
            try:
                now = await live.admin.fetchval("SELECT now()")
                record = live.overlay() | {"time": now, "forecast_source": "grid"}

                async def snapshot():
                    return await live.admin.fetch(
                        "SELECT id, time, valid_until, xmin FROM weather_signals WHERE tenant_id=$1::uuid AND field_id=$2 ORDER BY id",
                        live.tenant,
                        live.field,
                    )

                await live.engine._write_scoped(pool, record)
                rows = await snapshot()
                assert len(rows) == len(live.signal_types())
                for row in rows:
                    assert (
                        row["valid_until"] - now
                    ).total_seconds() == live.engine.SIGNAL_TTL_HOURS * 3600
                await live.engine._write_scoped(pool, record)
                assert await snapshot() == rows
                await live.engine._write_scoped(pool, record | {"field_geometry_version": 2})
                moved = await snapshot()
                assert len(moved) == len(rows)
                assert {row["id"] for row in rows}.isdisjoint(row["id"] for row in moved)
                newer = await live.admin.fetchval("SELECT clock_timestamp()")
                await live.engine._write_scoped(pool, record | {"time": newer})
                changed = await snapshot()
                assert len(rows) == len(changed)
                assert {row["id"] for row in rows}.isdisjoint(row["id"] for row in changed)
            finally:
                await pool.close()

    asyncio.run(scenario())


def test_new_issue_retires_missing_types_and_quiet_issue_cannot_be_undone():
    """Simulate a delayed scheduler using the real split writer and a separate reader."""

    async def scenario():
        async with Live() as live:
            pool = await live.writer_pool()
            reader = await asyncpg.connect(live.dsn[live.reader], statement_cache_size=0)
            try:
                version = await live.admin.fetchval(
                    "INSERT INTO fields(field_id,tenant_id,name,lat,lon,geometry) "
                    "VALUES($1,$2,'test',15.5,44.5,"
                    "ST_AsGeoJSON(ST_MakeEnvelope(44,15,45,16,4326))::jsonb) "
                    "RETURNING geometry_version",
                    live.field,
                    live.tenant,
                )
                first = await live.admin.fetchval("SELECT now() - interval '5 minutes'")
                second = await live.admin.fetchval("SELECT now() - interval '3 minutes'")
                third = await live.admin.fetchval("SELECT now() - interval '1 minute'")
                original = live.overlay() | {
                    "time": first,
                    "forecast_source": "grid",
                    "field_geometry_version": version,
                }
                reduced = original | {"time": second, "spray_suitability_score": 0.0}
                quiet = reduced | {
                    "time": third,
                    "disease_risk_score": 0.0,
                    "trafficability_score": 100.0,
                }

                async def publish(record):
                    await live.admin.execute(
                        "INSERT INTO field_weather_overlay "
                        "(tenant_id,field_id,time,forecast_source,field_geometry_version)"
                        " VALUES ($1,$2,$3,'grid',$4)",
                        live.tenant,
                        live.field,
                        record["time"],
                        version,
                    )
                    return await live.engine._write_scoped(pool, record, reader=reader)

                assert await publish(original) == len(live.signal_types())
                # Delayed cleanup must not erase a newer issue after waiting for the lock.
                obsolete_boundary = original | {"field_geometry_version": version - 1}
                earlier = await live.admin.fetchval("SELECT now() - interval '2 hours'")
                await live.engine._retire_old_boundary(
                    reader, pool, obsolete_boundary | {"time": earlier}
                )
                assert await live.counts() == dict.fromkeys(live.signal_types(), 1)
                # The cutoff is inclusive for the obsolete issue itself.
                await live.engine._retire_old_boundary(reader, pool, obsolete_boundary)
                assert await live.counts() == {}
                assert await live.engine._write_scoped(pool, original, reader=reader) == len(
                    live.signal_types()
                )
                # A row over an hour old can still have most of its validity remaining.
                await live.admin.execute(
                    "UPDATE weather_signals SET time=now()-interval '2 hours' "
                    "WHERE tenant_id=$1 AND field_id=$2",
                    live.tenant,
                    live.field,
                )
                assert await publish(reduced) == len(live.signal_types()) - 1
                assert "spray_window_open" not in await live.counts()
                # Matching type and scope alone do not prove ownership.
                await live.admin.execute(
                    "INSERT INTO weather_signals(tenant_id,field_id,signal_type,time,valid_until)"
                    " VALUES ($1,$2,'disease_risk_high',now(),now()+interval '1 hour')",
                    live.tenant,
                    live.field,
                )
                assert await publish(quiet) == 0
                assert await live.counts() == {"disease_risk_high": 1}
                for obsolete in (original, reduced):
                    retired = await live.engine._write_scoped(pool, obsolete, reader=reader)
                    assert retired is None
                assert await live.counts() == {"disease_risk_high": 1}
            finally:
                await reader.close()
                await pool.close()
                await live.admin.execute(
                    "DELETE FROM field_weather_overlay WHERE tenant_id=$1 AND field_id=$2",
                    live.tenant,
                    live.field,
                )
                await live.admin.execute(
                    "DELETE FROM fields WHERE tenant_id=$1 AND field_id=$2",
                    live.tenant,
                    live.field,
                )

    asyncio.run(scenario())


def _grid_feed(source, issued, *, cells=3, cold=-5):
    """Two centres in the field and a hotter, wetter third outside it."""
    stamp = "%Y-%m-%dT%H:00:00Z"
    data = {"source": source, "issued": issued.strftime(stamp), "cells": []}
    for i, lon in enumerate((44.25, 44.75, 45.25)[:cells]):
        hours = [
            {
                "time": (issued + timedelta(hours=h)).strftime(stamp),
                "temperature_2m_c": 55 if i == 2 else cold if h < 6 else 12,
                "humidity_percent": 40,
                "wind_speed_10m_ms": 1,
                "precipitation_mm": (0.25, 0.75, 10)[i],
                "precipitation_probability": 50,
                "et0_mm": 0.25,
                "delta_t_c": 1,
            }
            for h in range(24)
        ]
        data["cells"].append({"grid_id": f"{source}-{i}", "lat": 15.5, "lon": lon, "hours": hours})
    return json.dumps(data).encode()


def _overlay_update_grant() -> str:
    """The columns scripts/deploy/weather_roles.psql lets the projection worker compute again."""
    return re.search(
        r"GRANT UPDATE \([^)]*\)\s+ON public\.field_weather_overlay TO",
        (ROOT / "scripts/deploy/weather_roles.psql").read_text(encoding="utf-8"),
    )[0]


async def _current_issue(conn):
    """The server's forecast hour. Avoid starting in the final seconds of an issue."""
    now = await conn.fetchval("SELECT clock_timestamp()")
    if now.minute == 59 and now.second >= 50:
        await asyncio.sleep(61 - now.second)
        now = await conn.fetchval("SELECT clock_timestamp()")
    return now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


async def _exercise_forecast_writers(conn, grid, overlay, tenant, field, source):
    # The importer explicitly qualifies public.*. Keep these grants and the test
    # identities uncommitted. CREATE refuses a collision with an existing login.
    await conn.execute("""
        CREATE ROLE sahool_weather_grid LOGIN NOSUPERUSER NOINHERIT NOBYPASSRLS;
        CREATE ROLE test_weather_projector LOGIN NOSUPERUSER NOINHERIT NOBYPASSRLS;
        GRANT USAGE ON SCHEMA public TO sahool_weather_grid, test_weather_projector;
        GRANT SELECT ON public.weather_grid, public.weather_forecasts
            TO sahool_weather_grid, test_weather_projector;
        GRANT INSERT (source,forecast_reference_time,grid_id,time,temperature_2m_c,
            humidity_percent,wind_speed_10m_ms,precipitation_mm,precipitation_probability,
            et0_mm,delta_t_c,ensemble_member) ON public.weather_forecasts TO sahool_weather_grid;
        GRANT USAGE ON SEQUENCE public.weather_forecasts_id_seq TO sahool_weather_grid;
        GRANT SELECT (tenant_id,field_id,geom,geometry_version) ON public.fields
            TO test_weather_projector;
        GRANT SELECT, INSERT ON public.field_weather_overlay TO test_weather_projector;
    """)
    await conn.execute(f"{_overlay_update_grant()} test_weather_projector")
    version = await conn.fetchval(
        "INSERT INTO public.fields(field_id,tenant_id,name,lat,lon,geometry) "
        "VALUES ($1,$2,'test',15.5,44.5,ST_AsGeoJSON(ST_MakeEnvelope(44,15,45,16,4326))::jsonb) "
        "RETURNING geometry_version",
        field,
        tenant,
    )
    await conn.executemany(
        "INSERT INTO public.weather_grid(grid_id,source,resolution_deg,lat,lon,geom) "
        "VALUES ($1,$2,0.1,15.5,$3,ST_SetSRID(ST_Point($3,15.5),4326))",
        [(f"{source}-{i}", source, lon) for i, lon in enumerate((44.25, 44.75, 45.25))],
    )
    issued = await _current_issue(conn)
    stale = issued - timedelta(hours=2)
    batch = grid.parse_feed(_grid_feed(source, issued), source)

    with pytest.raises(ValueError, match="restricted grid login"):
        await grid.ingest(conn, source, batch)
    await conn.execute("SET LOCAL ROLE sahool_weather_grid")
    with pytest.raises(ValueError, match="restricted grid login"):
        await grid.ingest(conn, source, batch)
    await conn.execute("RESET ROLE")
    await conn.execute("SET LOCAL SESSION AUTHORIZATION sahool_weather_grid")
    with pytest.raises(ValueError, match="stale or future"):
        await grid.ingest(conn, source, grid.parse_feed(_grid_feed(source, stale), source))
    with pytest.raises(ValueError, match="complete registered grid"):
        partial = grid.parse_feed(_grid_feed(source, issued, cells=2), source)
        await grid.ingest(conn, source, partial)

    # A conflict with one existing observation must roll back all 71 new ones.
    first = batch[2][0]
    await conn.execute(grid.INSERT, source, issued, *first)
    changed = grid.parse_feed(_grid_feed(source, issued, cold=-4), source)
    with pytest.raises(ValueError, match="conflicting forecast"):
        await grid.ingest(conn, source, changed)
    observations = (
        "SELECT grid_id,time,temperature_2m_c FROM public.weather_forecasts "
        "WHERE source=$1 AND forecast_reference_time=$2 AND ensemble_member=0"
    )
    (remaining,) = await conn.fetch(observations, source, issued)
    assert tuple(remaining) == first[:3]
    await conn.execute("SET LOCAL SESSION AUTHORIZATION test_weather_projector")
    with pytest.raises(ValueError, match="missing or invalid observation"):
        await overlay.project(conn, tenant, field, source, issued)

    await conn.execute("SET LOCAL SESSION AUTHORIZATION sahool_weather_grid")
    assert await grid.ingest(conn, source, batch) == 71
    assert await grid.ingest(conn, source, batch) == 0
    assert len(await conn.fetch(observations, source, issued)) == 72

    await conn.execute("SET LOCAL SESSION AUTHORIZATION test_weather_projector")
    assert await conn.fetchval(
        "SELECT row_security_active('public.fields'::regclass) "
        "AND row_security_active('public.field_weather_overlay'::regclass)"
    )
    other = uuid.uuid4()
    with pytest.raises(ValueError, match="current UTC forecast hour"):
        await overlay.project(conn, tenant, field, source, stale)
    with pytest.raises(ValueError, match="no eligible grid"):
        await overlay.project(conn, other, field, source, issued)
    assert await overlay.project(conn, tenant, field, source, issued) == "inserted"
    assert await overlay.project(conn, tenant, field, source, issued) == "already_recorded"
    query = "SELECT * FROM public.field_weather_overlay WHERE field_id=$1"
    (row,) = await conn.fetch(query, field)
    assert (row["tenant_id"], row["time"], row["forecast_source"]) == (tenant, issued, source)
    assert row["field_geometry_version"] == version
    assert row["grid_cells_count"] == 2 and row["hours_evaluated"] == 24
    assert row["temperature_max_c"] == 12 and row["frost_risk_hours"] == 6
    assert row["frost_evaluable_hours"] == row["heat_evaluable_hours"] == 24
    assert row["precipitation_sum_mm"] == 12 and row["et0_sum_mm"] == 6
    await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(other))
    assert await conn.fetch(query, field) == []

    # The two centres are still covered, but the row belongs to the old boundary: the same
    # issue is computed again for the new one, and only once.
    await conn.execute("SET LOCAL SESSION AUTHORIZATION DEFAULT")
    await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
    changed_version = await conn.fetchval(
        "UPDATE public.fields SET geometry=ST_AsGeoJSON(ST_MakeEnvelope(44,15,44.95,16,4326))"
        "::jsonb WHERE tenant_id=$1 AND field_id=$2 RETURNING geometry_version",
        tenant,
        field,
    )
    assert changed_version != version
    await conn.execute("SET LOCAL SESSION AUTHORIZATION test_weather_projector")
    assert await overlay.project(conn, tenant, field, source, issued) == "replaced"
    assert await overlay.project(conn, tenant, field, source, issued) == "already_recorded"
    (again,) = await conn.fetch(query, field)
    assert dict(again) == dict(row) | {"field_geometry_version": changed_version}


def test_grid_ingestion_and_field_projection_use_restricted_postgres_roles():
    weather = ROOT / "services" / "weather-service"
    grid = _load_weather_module("live_grid_import", weather / "grid_import.py")
    overlay = _load_weather_module("live_overlay_writer", weather / "overlay_writer.py")

    async def scenario():
        conn = await asyncpg.connect(ADMIN_DSN, statement_cache_size=0)
        tenant = uuid.uuid4()
        field, source = f"field-{tenant.hex}", f"grid-{tenant.hex}"
        try:
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute("SELECT pg_advisory_xact_lock($1)", _SERIAL_LOCK)
                await _exercise_forecast_writers(conn, grid, overlay, tenant, field, source)
            finally:
                await tx.rollback()
            assert not await conn.fetchval(
                "SELECT EXISTS(SELECT FROM public.weather_grid WHERE source=$1) "
                "OR EXISTS(SELECT FROM public.weather_forecasts WHERE source=$1) "
                "OR EXISTS(SELECT FROM public.fields WHERE tenant_id=$2) "
                "OR EXISTS(SELECT FROM public.field_weather_overlay WHERE tenant_id=$2)",
                source,
                tenant,
            )
        finally:
            await conn.close()

    asyncio.run(scenario())


async def _signals(live):
    return {
        row["signal_type"]
        for row in await live.admin.fetch(
            "SELECT signal_type FROM weather_signals WHERE tenant_id=$1::uuid AND field_id=$2"
            " AND valid_until > NOW()",
            live.tenant,
            live.field,
        )
    }


def test_a_new_issue_ends_the_signals_it_judged_and_no_other():
    """An issue without a single hour that could show frost ended a live frost warning."""

    async def scenario():
        async with Live() as live:
            pool = await live.writer_pool()
            try:
                now = await live.admin.fetchval("SELECT now()")
                hours = {"frost_evaluable_hours": 24, "heat_evaluable_hours": 24}
                calm = {
                    "spray_suitability_score": 0.0,
                    "disease_risk_score": 0.0,
                    "trafficability_score": 100.0,
                }

                async def age():
                    await live.admin.execute(
                        "UPDATE weather_signals SET time = time - interval '2 hours'"
                        " WHERE tenant_id=$1::uuid AND field_id=$2",
                        live.tenant,
                        live.field,
                    )

                async def issue(minutes, **values):
                    record = (
                        live.overlay()
                        | hours
                        | {"forecast_source": "grid", "field_geometry_version": 1}
                        | values
                    )
                    await live.engine._write_scoped(
                        pool, record | {"time": now - timedelta(minutes=minutes)}
                    )

                await issue(50, frost_risk_hours=6)
                assert await _signals(live) == {*live.signal_types(), "frost_imminent"}
                await age()
                await issue(40)
                assert await _signals(live) == set(live.signal_types())
                assert set((await live.counts()).values()) == {1}, "one signal of each type"

                await issue(30, frost_risk_hours=6)
                await age()
                # No hour of this issue could show frost: it does not say the danger has passed.
                await issue(20, **calm, frost_evaluable_hours=0)
                assert await _signals(live) == {"frost_imminent"}
                await issue(15, **calm, hours_evaluated=0)
                assert await _signals(live) == {"frost_imminent"}
                await issue(10, **calm)
                assert await _signals(live) == set()

                # A warning for another boundary ends even where this issue could not judge it.
                await issue(8, **calm, frost_risk_hours=6)
                await issue(6, **calm, frost_evaluable_hours=0, field_geometry_version=2)
                assert await _signals(live) == set()

                # A call without an issue time still replaces the types it raises and no other.
                undated = live.overlay() | hours | calm
                await live.engine._write_scoped(pool, undated | {"frost_risk_hours": 6})
                for version in (None, 2):
                    await live.engine._write_scoped(
                        pool, undated | {"field_geometry_version": version}
                    )
                    assert await _signals(live) == {"frost_imminent"}
            finally:
                await pool.close()

    asyncio.run(scenario())


def test_a_changed_boundary_replaces_the_overlay_of_its_hour_and_its_signals():
    overlays = _load_weather_module(
        "live_overlay_writer", ROOT / "services" / "weather-service" / "overlay_writer.py"
    )

    async def scenario():
        async with Live() as live:
            tenant, source = uuid.UUID(live.tenant), f"grid-{live.field}"
            role = live.writer
            boundary = "ST_AsGeoJSON(ST_MakeEnvelope({},15,{},16,4326))::jsonb"
            try:
                # The grants of scripts/deploy/weather_roles.psql, no wider.
                await live.admin.execute(
                    f'GRANT SELECT (tenant_id,field_id,geom,geometry_version) ON fields TO "{role}";'
                    f'GRANT SELECT ON weather_grid, weather_forecasts TO "{role}";'
                    f'GRANT SELECT, INSERT ON field_weather_overlay TO "{role}";'
                    + f'{_overlay_update_grant()} "{role}"'
                )
                await live.admin.execute(
                    "INSERT INTO fields(field_id,tenant_id,name,lat,lon,geometry)"
                    f" VALUES ($1,$2,'overlay',15.5,44.5,{boundary.format(44, 45)})",
                    live.field,
                    tenant,
                )
                issued = await _current_issue(live.admin)
                for name, lon, temperature in (("cold", 44.5, -5.0), ("mild", 46.5, 15.0)):
                    grid = f"{live.field}-{name}"
                    await live.admin.execute(
                        "INSERT INTO weather_grid VALUES"
                        " ($1,$2,0.1,15.5,$3,ST_SetSRID(ST_Point($3,15.5),4326))",
                        grid,
                        source,
                        lon,
                    )
                    await live.admin.execute(
                        "INSERT INTO weather_forecasts (time,grid_id,forecast_reference_time,source,"
                        " temperature_2m_c,humidity_percent,wind_speed_10m_ms,precipitation_mm,"
                        " precipitation_probability,et0_mm,delta_t_c)"
                        " SELECT $1::timestamptz + h*interval '1 hour',$2,$1,$3,$4,40,1,0,0,0.1,1"
                        " FROM generate_series(0,23) h",
                        issued,
                        grid,
                        source,
                        temperature,
                    )
                pool = await live.writer_pool()
                reader = await asyncpg.connect(live.dsn[live.reader], statement_cache_size=0)
                try:

                    async def project():
                        async with pool.acquire() as conn:
                            return await overlays.project(conn, tenant, live.field, source, issued)

                    async def stored():
                        row = await live.admin.fetchrow(
                            "SELECT * FROM field_weather_overlay WHERE tenant_id=$1 AND field_id=$2",
                            tenant,
                            live.field,
                        )
                        return dict(row)

                    async def signal(row):
                        return await live.engine._write_scoped(pool, row, reader=reader)

                    async def move(west, east):
                        await live.admin.execute(
                            f"UPDATE fields SET geometry = {boundary.format(west, east)}"
                            " WHERE tenant_id=$1 AND field_id=$2",
                            tenant,
                            live.field,
                        )

                    assert await project() == "inserted"
                    assert await project() == "already_recorded"
                    cold = await stored()
                    assert cold["field_geometry_version"] == 1 and cold["frost_risk_hours"] == 24
                    assert await signal(cold)
                    assert "frost_imminent" in await _signals(live)

                    # Still cold after the edit: the farmer keeps a frost warning this same hour.
                    await move(44, 44.9)
                    assert await signal(cold) is None
                    assert await _signals(live) == set()
                    assert await project() == "replaced"
                    assert await project() == "already_recorded"
                    edited = await stored()
                    assert edited["field_geometry_version"] == 2
                    # The engine read the row before it was computed again.
                    assert await signal(cold) is None
                    assert await _signals(live) == set()
                    assert await signal(edited)
                    assert "frost_imminent" in await _signals(live)

                    await move(46, 47)
                    assert await project() == "replaced"
                    mild = await stored()
                    assert mild["field_geometry_version"] == 3 and mild["temperature_min_c"] == 15
                    assert mild["frost_risk_hours"] == 0
                    await signal(mild)
                    assert "frost_imminent" not in await _signals(live)

                    # A row from another source is never computed over, whatever its boundary.
                    async def recorded(source, version):
                        await live.admin.execute(
                            "UPDATE field_weather_overlay SET forecast_source=$3,"
                            " field_geometry_version=$4 WHERE tenant_id=$1 AND field_id=$2",
                            tenant,
                            live.field,
                            source,
                            version,
                        )

                    await recorded("other", 1)
                    with pytest.raises(ValueError, match="different forecast source"):
                        await project()
                    assert (await stored())["field_geometry_version"] == 1
                    # A row that does not say its boundary is.
                    await recorded(source, None)
                    assert await project() == "replaced"
                    assert await stored() == mild

                    # A slower writer that read the earlier boundary never leaves its row.
                    await move(44, 45)
                    async with live.admin.transaction():
                        await live.admin.execute(
                            "SELECT 1 FROM field_weather_overlay"
                            " WHERE tenant_id=$1 AND field_id=$2 FOR UPDATE",
                            tenant,
                            live.field,
                        )
                        slower = asyncio.create_task(project())
                        for _ in range(200):
                            await asyncio.sleep(0.02)
                            if await live.admin.fetchval(
                                "SELECT count(*) FROM pg_stat_activity"
                                " WHERE usename=$1 AND wait_event_type='Lock'",
                                role,
                            ):
                                break
                        await move(46, 47)
                    with pytest.raises(ValueError, match="changed during projection"):
                        await slower
                    assert await stored() == mild
                finally:
                    await reader.close()
                    await pool.close()
            finally:
                for table, column, value in (
                    ("field_weather_overlay", "field_id", live.field),
                    ("fields", "field_id", live.field),
                    ("weather_forecasts", "source", source),
                    ("weather_grid", "source", source),
                ):
                    await live.admin.execute(f"DELETE FROM {table} WHERE {column} = $1", value)

    asyncio.run(scenario())
