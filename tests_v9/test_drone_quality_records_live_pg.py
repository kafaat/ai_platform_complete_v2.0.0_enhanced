"""Quality records of drone images (ADR-0061, v336) in the database itself, on a live PostgreSQL.

A throwaway database holds v317 and v336 only (v336 needs nothing else). What the raster service
does with the records is proven in services/raster-service/test_drone_quality_record_pg.py; here:

* UPDATE, DELETE and TRUNCATE are refused to the application role, to the table's owner and to a
  superuser, by trigger;
* another tenant reads and writes nothing, and the table's owner is under the same policy;
* the author, the specialty and the shape of a record are enforced without any service;
* the file applies twice, goes down while empty, comes up again, and does not go down over a record
  or over a grant of its specialty.

Runs with ``SPECIALTY_GRANTS_CERTIFICATION_REQUIRED=1`` beside test_specialty_grants_live_pg.py.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]

_REQUIRED = os.getenv("SPECIALTY_GRANTS_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg
except ImportError:
    if _REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
ADMIN = (
    os.getenv("TEST_DATABASE_ADMIN_URL")
    or "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
APP = (
    os.getenv("TEST_DATABASE_URL")
    or "postgresql://sahool_app_test:app_test_password@127.0.0.1:5433/sahool_test"
)
T1, T2 = str(uuid.uuid4()), str(uuid.uuid4())
LAB = "geospatial_lab_review"
CHECKS = ("cloud_and_shadow", "spatial_resolution", "calibration", "georeferencing")
CHECKS += ("spectral_bands",)
IMAGE = {
    "image_source": "drone_orthomosaic",
    "scene_id": "flight-1",
    "index_name": "ndvi",
    "geometry_revision": 1,
    "field_geometry_hash": "h",
    "product_uri": "s3://cogs/a.tif",
    "product_sha256": "a" * 64,
    "field_area_m2": 3600.0,
    "field_valid_ratio": 0.9,
    "pixel_width_m": 0.5,
    "pixel_height_m": 0.5,
    "reference_system": "EPSG:32638",
}


def _db(dsn: str, database: str) -> str:
    return urlunsplit(urlsplit(dsn)._replace(path=f"/{database}"))


def _sql(name: str) -> str:
    return (MIGRATIONS / name).read_text(encoding="utf-8")


async def _why() -> str:
    for dsn in (ADMIN, APP):
        try:
            conn = await asyncpg.connect(dsn, timeout=5)
        except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
            return f"{type(exc).__name__}: {exc}"
        try:
            flags = await conn.fetchrow(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
        finally:
            await conn.close()
        if dsn == ADMIN and not flags["rolsuper"]:
            return "TEST_DATABASE_ADMIN_URL is not a superuser"
        if dsn == APP and (flags["rolsuper"] or flags["rolbypassrls"]):
            return "TEST_DATABASE_URL is not a restricted role"
    return ""


@pytest.fixture(autouse=True, scope="module")
def _database_or_declared_skip():
    why = asyncio.run(_why())
    if why:
        message = f"drone quality records have no database: {why}"
        if _REQUIRED:
            pytest.fail(message, pytrace=False)
        pytest.skip(f"declared skip (not a pass): {message}")


class Live:
    def __init__(self):
        self.name = f"drone_{uuid.uuid4().hex[:10]}"
        self.app_role = urlsplit(APP).username

    async def __aenter__(self):
        admin = await asyncpg.connect(ADMIN)
        try:
            await admin.execute(f'CREATE DATABASE "{self.name}"')
            await admin.execute(f'GRANT CONNECT ON DATABASE "{self.name}" TO "{self.app_role}"')
        finally:
            await admin.close()
        self.admin = await asyncpg.connect(_db(ADMIN, self.name))
        await self.admin.execute(_sql("v317_user_specialty_grants.sql"))
        await self.admin.execute(_sql("v336_drone_quality_records.sql"))
        await self.admin.execute(
            f'GRANT USAGE ON SCHEMA public TO "{self.app_role}";'
            # More than production gives: the triggers must refuse without the privileges' help.
            f'GRANT ALL ON user_specialty_events, drone_quality_events TO "{self.app_role}";'
            f'GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO "{self.app_role}"'
        )
        self.app = await asyncpg.connect(_db(APP, self.name))
        await self.grant("inspector")
        await self.grant("reviewer", specialty=LAB)
        return self

    async def __aexit__(self, *_exc):
        await self.app.close()
        await self.admin.close()
        admin = await asyncpg.connect(ADMIN)
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')
        finally:
            await admin.close()

    async def session(self, conn, tenant=T1, user="", role=""):
        await conn.execute(
            "SELECT set_config('app.current_tenant',$1,false),"
            " set_config('app.current_user_id',$2,false), set_config('app.current_role',$3,false)",
            tenant,
            user,
            role,
        )

    async def grant(self, user, tenant=T1, specialty="geospatial_quality"):
        await self.session(self.app, tenant, "the-owner", "owner")
        await self.app.execute(
            "INSERT INTO user_specialty_events(tenant_id,user_id,specialty,action,actor_user_id,"
            "reason) VALUES($1::uuid,$2,$3,'grant','the-owner','shown to me')",
            tenant,
            user,
            specialty,
        )

    async def event(self, kind="recorded", *, user="inspector", session=None, **changes):
        """One event as the application role, written without any service."""
        tenant = changes.get("tenant_id", T1)
        await self.session(self.app, changes.pop("as_tenant", tenant), session or user)
        row = {
            "tenant_id": tenant,
            "field_id": "f1",
            "record_event": kind,
            "actor_user_id": user,
            "justification": "compared with the ground points",
        }
        if kind != "withdrawn":
            row |= {"passed": True, "evidence": "report 12"}
        if kind == "recorded":
            checks = {c: {"passed": True, "finding": "ok"} for c in CHECKS}
            row |= IMAGE | {"checks": json.dumps(checks)}
        row |= changes
        names = list(row)
        cast = {"tenant_id": "::uuid", "record_id": "::uuid", "checks": "::jsonb"}
        values = [f"${i}{cast.get(name, '')}" for i, name in enumerate(names, 1)]
        if kind == "recorded":
            names, values = names + ["capture_date"], values + ["DATE '2026-12-01'"]
        return await self.app.fetchval(
            f"INSERT INTO drone_quality_events({','.join(names)},recorded_at)"
            f" VALUES({','.join(values)}, '2001-01-01') RETURNING event_id::text",
            *row.values(),
        )


def _run(body):
    async def go():
        async with Live() as live:
            await body(live)

    asyncio.run(go())


def test_nothing_recorded_is_ever_changed_by_anyone():
    async def body(live):
        await live.event()
        role = f"drone_owner_{uuid.uuid4().hex[:8]}"
        await live.admin.execute(
            f'CREATE ROLE "{role}"; ALTER TABLE drone_quality_events OWNER TO "{role}";'
            f'GRANT USAGE ON SCHEMA public TO "{role}"'
        )
        try:
            for conn, become in (
                (live.app, None),
                (live.admin, f'SET ROLE "{role}"'),
                (live.admin, "RESET ROLE"),
            ):
                await live.session(conn, user="inspector")
                if become:
                    await conn.execute(become)
                for statement in (
                    "UPDATE drone_quality_events SET passed = true",
                    "DELETE FROM drone_quality_events",
                    "TRUNCATE drone_quality_events",
                ):
                    with pytest.raises(asyncpg.PostgresError) as refused:
                        await conn.execute(statement)
                    assert refused.value.sqlstate == "55000", (become, statement, refused.value)
        finally:
            await live.admin.execute(
                "RESET ROLE; ALTER TABLE drone_quality_events OWNER TO CURRENT_USER;"
                f'DROP OWNED BY "{role}"; DROP ROLE "{role}"'
            )
        # The clock is the database's, not the writer's.
        year = await live.admin.fetchval(
            "SELECT extract(year FROM recorded_at)::int FROM drone_quality_events"
        )
        assert year > 2001

    _run(body)


def test_another_tenant_sees_and_writes_nothing():
    async def body(live):
        record = await live.event()
        await live.grant("reviewer", T2, LAB)
        await live.session(live.app, T2, "reviewer")
        count = "SELECT count(*) FROM drone_quality_events"
        assert await live.app.fetchval(count) == 0
        await live.session(live.app, "", "reviewer")
        assert await live.app.fetchval(count) == 0
        with pytest.raises(asyncpg.NoDataFoundError):
            await live.event("reviewed", user="reviewer", tenant_id=T2, record_id=record)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await live.event(user="reviewer", tenant_id=T1, as_tenant=T2)
        flags = await live.admin.fetchrow(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class"
            " WHERE oid = 'drone_quality_events'::regclass"
        )
        assert tuple(flags) == (True, True)
        # The guard compares the tenant itself: no policy hides anything from a superuser.
        await live.grant("elsewhere", T2, LAB)
        review = (
            "INSERT INTO drone_quality_events(tenant_id,field_id,record_event,record_id,"
            "actor_user_id,recorded_at,passed,justification,evidence)"
            " VALUES($1::uuid,'f1','reviewed',$2::uuid,$3,now(),true,'read once more','report 12')"
        )
        await live.session(live.admin, T2, "elsewhere")
        with pytest.raises(asyncpg.NoDataFoundError):
            await live.admin.execute(review, T2, record, "elsewhere")
        await live.session(live.admin, T1, "elsewhere")
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="specialty_required"):
            await live.admin.execute(review, T1, record, "elsewhere")

    _run(body)


def test_the_table_itself_refuses_a_false_author_or_an_incomplete_record():
    async def body(live):
        for wrong in (
            {"user": "inspector", "session": "somebody"},
            {"user": "somebody"},
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await live.event(**wrong)
        failed = {c: {"passed": c != "calibration"} for c in CHECKS}
        missing = {c: {"passed": True} for c in CHECKS[1:]}
        for wrong in (
            {"checks": json.dumps(failed)},
            {"checks": json.dumps(missing)},
            {"checks": None},
            {"image_source": "sentinel2_l2a"},
            {"geometry_revision": None},
            {"product_sha256": "not a digest"},
            {"evidence": None},
            {"passed": None},
            {"field_valid_ratio": None},
            {"pixel_width_m": None},
            {"pixel_height_m": 0.0},
            {"reference_system": " "},
        ):
            with pytest.raises(asyncpg.CheckViolationError):
                await live.event(**wrong)
        # A failed inspection is recorded as failed.
        await live.event(checks=json.dumps(failed), passed=False)
        # The author's grant is named by the database, whatever the writer says.
        record = await live.event(authority_event_seq=999)
        # A recorder needs no grant to withdraw, so nobody may withdraw in their name.
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="not_the_session_user"):
            await live.event("withdrawn", record_id=record, session="somebody")
        named = await live.admin.fetchval(
            "SELECT s.user_id FROM drone_quality_events e JOIN user_specialty_events s"
            " ON s.event_seq = e.authority_event_seq WHERE e.event_id = $1::uuid",
            record,
        )
        assert named == "inspector"
        # Of a review, the lab's grant, though its author also holds the inspector's, given later.
        await live.grant("reviewer")
        review = await live.event("reviewed", user="reviewer", record_id=record)
        named = await live.admin.fetchval(
            "SELECT s.specialty FROM drone_quality_events e JOIN user_specialty_events s"
            " ON s.event_seq = e.authority_event_seq WHERE e.event_id = $1::uuid",
            review,
        )
        assert named == LAB

    _run(body)


def test_an_event_belongs_to_the_field_of_its_record():
    async def body(live):
        record = await live.event()
        for kind in ("reviewed", "withdrawn"):
            with pytest.raises(asyncpg.NoDataFoundError):
                await live.event(kind, user="reviewer", record_id=record, field_id="f2")
        await live.event("reviewed", user="reviewer", record_id=record)

    _run(body)


def test_only_an_inspection_can_be_reviewed_or_taken_back():
    """A review names the inspection. Naming a review, or a withdrawal, it speaks of nothing."""

    async def body(live):
        record = await live.event()
        review = await live.event("reviewed", user="reviewer", record_id=record)
        withdrawal = await live.event("withdrawn", record_id=record)
        for event in (review, withdrawal):
            for kind in ("reviewed", "withdrawn"):
                with pytest.raises(asyncpg.NoDataFoundError, match="record_not_found"):
                    await live.event(kind, user="reviewer", record_id=event)

    _run(body)


def test_a_sessions_own_table_does_not_stand_in_for_the_grants():
    async def body(live):
        await live.app.execute(
            "CREATE TEMP TABLE user_specialty_events AS SELECT 1::bigint AS event_seq,"
            f" '{T1}'::uuid AS tenant_id, 'somebody'::text AS user_id,"
            " 'geospatial_quality'::text AS specialty, 'grant'::text AS action,"
            " NULL::timestamptz AS expires_at"
        )
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="specialty_required"):
            await live.event(user="somebody")

    _run(body)


def test_a_review_waits_for_a_withdrawal_that_came_first():
    async def body(live):
        record = await live.event()
        first = await asyncpg.connect(_db(APP, live.name))
        try:
            await live.session(first, user="inspector")
            withdrawal = first.transaction()
            await withdrawal.start()
            await first.execute(
                "INSERT INTO drone_quality_events(tenant_id,field_id,record_event,record_id,"
                "actor_user_id,recorded_at,justification)"
                " VALUES($1::uuid,'f1','withdrawn',$2::uuid,'inspector',now(),'taken back again')",
                T1,
                record,
            )
            review = asyncio.create_task(live.event("reviewed", user="reviewer", record_id=record))
            done, _ = await asyncio.wait({review}, timeout=1)
            assert not done, "the review did not wait"
            await withdrawal.commit()
            with pytest.raises(asyncpg.CheckViolationError, match="record_withdrawn"):
                await asyncio.wait_for(review, 10)
        finally:
            await first.close()

    _run(body)


def test_the_migration_applies_twice_goes_down_and_comes_up_again():
    async def body(live):
        up, down = (
            _sql("v336_drone_quality_records.sql"),
            _sql("v336_drone_quality_records.down.sql"),
        )
        await live.admin.execute(up)
        with pytest.raises(asyncpg.RaiseError, match="specialty was granted"):
            await live.admin.execute(down)
        await live.admin.execute("ROLLBACK")
        await live.event()
        with pytest.raises(asyncpg.RaiseError, match="records exist"):
            await live.admin.execute(down)
        await live.admin.execute("ROLLBACK")

    _run(body)

    async def empty(live):
        down = _sql("v336_drone_quality_records.down.sql")
        forget = (
            "SET session_replication_role = replica; DELETE FROM user_specialty_events;"
            "RESET session_replication_role"
        )
        for alone in ("geospatial_quality", LAB):
            await live.admin.execute(forget)
            await live.grant("inspector", specialty=alone)
            with pytest.raises(asyncpg.RaiseError, match="specialty was granted"):
                await live.admin.execute(down)
            await live.admin.execute("ROLLBACK")
        await live.admin.execute(forget)
        for _ in range(2):
            await live.admin.execute(down)
        assert await live.admin.fetchval("SELECT to_regclass('drone_quality_events')") is None
        for name in ("geospatial_quality", LAB):
            with pytest.raises(asyncpg.CheckViolationError):
                await live.grant("inspector", specialty=name)
        # As in production, where new tables come with every privilege for the application.
        await live.admin.execute(
            f'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO "{live.app_role}"'
        )
        await live.admin.execute(_sql("v336_drone_quality_records.sql"))
        await live.grant("inspector")
        left = [
            name
            for name in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
            if await live.admin.fetchval(
                "SELECT has_table_privilege($1, 'drone_quality_events', $2)", live.app_role, name
            )
        ]
        assert left == ["SELECT", "INSERT"]

    _run(empty)


@pytest.mark.parametrize("wait_on", ["record", "specialties", "their index"])
def test_a_waiting_review_needs_a_lab_grant_still_valid_after_the_wait(wait_on):
    async def body(live):
        record = await live.event()
        await live.session(live.app, T1, "the-owner", "owner")
        until = await live.app.fetchval(
            "INSERT INTO user_specialty_events(tenant_id,user_id,specialty,action,actor_user_id,"
            "reason,expires_at) VALUES($1::uuid,'reviewer',$2,'grant','the-owner',"
            "'time limited assignment',clock_timestamp()+interval '2 seconds') RETURNING expires_at",
            T1,
            LAB,
        )
        async with live.admin.transaction():
            if wait_on == "record":
                await live.admin.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended('drone_quality:' || $1::text,0))",
                    record,
                )
            elif wait_on == "specialties":
                await live.admin.execute(
                    "LOCK TABLE user_specialty_events IN ACCESS EXCLUSIVE MODE"
                )
            else:  # an index being rebuilt: the table itself stays readable
                await live.admin.execute("REINDEX INDEX idx_user_specialty_events_current")
            review = asyncio.create_task(live.event("reviewed", user="reviewer", record_id=record))
            for _ in range(100):
                if await live.admin.fetchval(
                    "SELECT $1::int = ANY(pg_blocking_pids($2::int))",
                    live.admin.get_server_pid(),
                    live.app.get_server_pid(),
                ):
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("the review never waited for the lock")
            if wait_on == "their index":
                assert await live.admin.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid=$1 AND NOT granted"
                    " AND relation='idx_user_specialty_events_current'::regclass)",
                    live.app.get_server_pid(),
                )
            assert await live.admin.fetchval("SELECT clock_timestamp() < $1::timestamptz", until)
            await live.admin.execute(
                "SELECT pg_sleep(GREATEST(0,extract(epoch from $1::timestamptz-clock_timestamp()))"
                "::double precision + 0.05)",
                until,
            )
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="lab_specialty_required"):
            await asyncio.wait_for(review, 10)
        assert not await live.admin.fetchval(
            "SELECT EXISTS (SELECT 1 FROM drone_quality_events WHERE record_id=$1::uuid)", record
        )

    _run(body)


def test_a_review_that_waited_sees_what_was_written_while_it_waited():
    """The grant is looked up after the wait: one taken back inside it no longer counts."""

    async def body(live):
        record = await live.event()
        async with live.admin.transaction():
            await live.admin.execute("LOCK TABLE user_specialty_events IN ACCESS EXCLUSIVE MODE")
            review = asyncio.create_task(live.event("reviewed", user="reviewer", record_id=record))
            for _ in range(200):
                if await live.admin.fetchval(
                    "SELECT $1::int = ANY(pg_blocking_pids($2::int))",
                    live.admin.get_server_pid(),
                    live.app.get_server_pid(),
                ):
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("the review never waited for the lock")
            await live.session(live.admin, T1, "the-owner", "owner")
            await live.admin.execute(
                "INSERT INTO user_specialty_events(tenant_id,user_id,specialty,action,"
                "actor_user_id,reason) VALUES($1::uuid,'reviewer',$2,'revoke','the-owner',"
                "'certificate withdrawn')",
                T1,
                LAB,
            )
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="lab_specialty_required"):
            await asyncio.wait_for(review, 10)

    _run(body)


def test_review_timestamp_is_the_instant_its_lab_grant_was_checked():
    async def body(live):
        record = await live.event()
        await live.session(live.app, T1, "the-owner", "owner")
        await live.app.execute(
            "INSERT INTO user_specialty_events(tenant_id,user_id,specialty,action,actor_user_id,"
            "reason,expires_at) VALUES($1::uuid,'reviewer',$2,'grant','the-owner',"
            "'time limited assignment','2100-01-01 00:00:00+00')",
            T1,
            LAB,
        )
        # In this disposable database only, make successive clock reads straddle expiry.
        await live.admin.execute(
            f"""
            CREATE SEQUENCE probe_ticks;
            GRANT USAGE ON SEQUENCE probe_ticks TO "{live.app_role}";
            CREATE FUNCTION public.next_probe_tick() RETURNS timestamptz LANGUAGE sql VOLATILE AS $$
                SELECT TIMESTAMPTZ '2100-01-01 00:00:00+00' +
                    (2*nextval('public.probe_ticks')-3) * interval '1 microsecond';
            $$;
            """
        )
        source = await live.admin.fetchval(
            "SELECT pg_get_functiondef('public.drone_quality_event_guard()'::regprocedure)"
        )
        assert "clock_timestamp()" in source
        await live.admin.execute(source.replace("clock_timestamp()", "public.next_probe_tick()"))
        review = await live.event("reviewed", user="reviewer", record_id=record)
        assert await live.app.fetchval(
            "SELECT recorded_at = TIMESTAMPTZ '2100-01-01 00:00:00+00' - interval '1 microsecond'"
            " FROM drone_quality_events WHERE event_id=$1::uuid",
            review,
        )
        assert await live.admin.fetchval("SELECT last_value FROM probe_ticks") == 1

    _run(body)
