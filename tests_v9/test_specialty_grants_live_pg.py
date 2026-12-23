"""Specialty grants (F180-N04, v317, ADR-0052) on a live PostgreSQL, as the restricted role.

Each case creates a throwaway database (v317 has no dependency on other tables), applies
``migrations/v317_user_specialty_grants.sql`` as the admin, and runs the platform's own grant
store (``api.routers.rbac``: ``grant_specialty`` / ``revoke_specialty`` / ``load_specialties``)
as the application role from ``TEST_DATABASE_URL`` (NOSUPERUSER, NOBYPASSRLS), with the session
GUCs set exactly as ``tenant_connection`` sets them. Proven here:

* without v317 the store reads nothing and the user stays unloaded (refused, never granted);
* an owner grants a specialty to another user (keyed by the JWT sub); the user then holds it; a
  revoke or an expiry (database time) takes it away; the event history stays;
* a non-owner session cannot insert a grant (RLS), even writing the SQL itself; an owner cannot
  forge another actor, nor grant itself (CHECK);
* nothing is updated, deleted or truncated, not even by the owner or the admin;
* tenant isolation both ways, and a non-owner reads only its own events.

``TEST_DATABASE_ADMIN_URL`` must be a superuser (it creates the databases).
``SPECIALTY_GRANTS_CERTIFICATION_REQUIRED=1`` turns a missing database or driver into a failure;
without it every case is a declared skip that says why.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]

# Switch read before any import: on a certifying runner a missing dependency must fail the
# module, not importorskip it into a green skip (certification-switch-before-importorskip).
_REQUIRED = os.getenv("SPECIALTY_GRANTS_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
except ImportError:
    if _REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")

ROOT = Path(__file__).resolve().parents[1]
V317 = ROOT / "migrations" / "v317_user_specialty_grants.sql"
ADMIN = (
    os.getenv("TEST_DATABASE_ADMIN_URL")
    or "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
APP = (
    os.getenv("TEST_DATABASE_URL")
    or "postgresql://sahool_app_test:app_test_password@127.0.0.1:5433/sahool_test"
)
T1, T2 = str(uuid.uuid4()), str(uuid.uuid4())


def _db(dsn: str, database: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit(parts._replace(path=f"/{database}"))


async def _probe() -> str:
    try:
        admin = await asyncpg.connect(ADMIN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"admin DSN: {type(exc).__name__}: {exc}"
    try:
        if not await admin.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
            return "the admin DSN role cannot create the throwaway database (not superuser)"
    finally:
        await admin.close()
    try:
        app = await asyncpg.connect(APP, timeout=5)
    except Exception as exc:  # noqa: BLE001
        return f"app DSN: {type(exc).__name__}: {exc}"
    try:
        flags = await app.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        if flags["rolsuper"] or flags["rolbypassrls"]:
            return "TEST_DATABASE_URL is not a restricted role (superuser or BYPASSRLS)"
    finally:
        await app.close()
    return ""


_WHY = asyncio.run(_probe())


@pytest.fixture(autouse=True)
def _database_or_declared_skip():
    if _WHY:
        message = f"specialty grants live proof has no database: {_WHY}"
        if _REQUIRED:
            pytest.fail(message, pytrace=False)
        pytest.skip(f"declared skip (not a pass): {message}")


def _platform():
    import api.main  # noqa: F401 — the platform as it is imported in production
    import api.routers.rbac as rbac
    from core.authorization import AuthorityRefused, has_specialty
    from core.canonical_schemas import UserRole, UserSchema

    return rbac, AuthorityRefused, has_specialty, UserRole, UserSchema


class Live:
    """A throwaway database; ``app()`` opens a connection as the restricted role."""

    def __init__(self, *, migrate: bool = True):
        self.name = f"spec_{uuid.uuid4().hex[:10]}"
        self.migrate = migrate
        self.app_role = urlsplit(APP).username

    async def __aenter__(self):
        admin = await asyncpg.connect(ADMIN)
        try:
            await admin.execute(f'CREATE DATABASE "{self.name}"')
            await admin.execute(f'GRANT CONNECT ON DATABASE "{self.name}" TO "{self.app_role}"')
        finally:
            await admin.close()
        self.admin = await asyncpg.connect(_db(ADMIN, self.name))
        await self.admin.execute(f'GRANT USAGE ON SCHEMA public TO "{self.app_role}"')
        if self.migrate:
            await self.apply()
        return self

    async def apply(self):
        await self.admin.execute(V317.read_text(encoding="utf-8"))
        # What the migrator's broad grants hand the application role; v317 itself revokes
        # UPDATE/DELETE/TRUNCATE again, so grant them here to prove the triggers stop them too.
        await self.admin.execute(
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON user_specialty_events TO "{self.app_role}";'
            f'GRANT USAGE, SELECT ON SEQUENCE user_specialty_events_event_seq_seq TO "{self.app_role}"'
        )

    async def __aexit__(self, *_exc):
        await self.admin.close()
        admin = await asyncpg.connect(ADMIN)
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')
        finally:
            await admin.close()
        return False

    async def app(self):
        return await asyncpg.connect(_db(APP, self.name))


async def _session(conn, user) -> None:
    """The three GUCs tenant_connection sets, in the same statement (SET LOCAL semantics)."""
    await conn.execute(
        "SELECT set_config('app.current_tenant', $1, true), "
        "       set_config('app.current_user_id', $2, true), "
        "       set_config('app.current_role', $3, true)",
        str(user.tenant_id),
        str(user.user_id),
        user.role.value,
    )


def _people():
    _rbac, _refused, _has, UserRole, UserSchema = _platform()

    def u(uid, role, tenant=T1):
        return UserSchema(user_id=uid, tenant_id=tenant, role=role, name_ar="x")

    return {
        "owner": u("45", UserRole.OWNER),
        "manager": u("42", UserRole.MANAGER),
        "agro": u("43", UserRole.AGRONOMIST),
        "worker": u("44", UserRole.WORKER),
        "owner_t2": u("99", UserRole.OWNER, T2),
    }


async def _as(live, user, body):
    conn = await live.app()
    try:
        async with conn.transaction():
            await _session(conn, user)
            return await body(conn)
    finally:
        await conn.close()


def _run(coro_factory, **kw):
    async def go():
        async with Live(**kw) as live:
            await coro_factory(live)

    asyncio.run(go())


def test_restricted_role_is_really_restricted():
    async def body(live):
        conn = await live.app()
        try:
            flags = await conn.fetchrow(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
        finally:
            await conn.close()
        assert (flags["rolsuper"], flags["rolbypassrls"]) == (False, False)

    _run(body)


def test_without_v317_the_user_stays_unloaded():
    rbac, _refused, has_specialty, _r, _s = _platform()
    p = _people()

    async def body(live):
        held = await _as(live, p["agro"], lambda c: rbac.load_specialties(c, p["agro"]))
        assert held is None and p["agro"].specialties is None
        assert has_specialty(p["agro"], "soil") is False

    _run(body, migrate=False)


def test_owner_grants_then_revokes_and_expiry_is_database_time():
    rbac, _refused, has_specialty, _r, _s = _platform()
    p = _people()

    async def body(live):
        owner, agro = p["owner"], p["agro"]
        ev = await _as(
            live,
            owner,
            lambda c: rbac.grant_specialty(c, owner, "43", "soil", reason="lab certificate 2026"),
        )
        assert (ev["user_id"], ev["specialty"], ev["action"], ev["actor_user_id"]) == (
            "43",
            "soil",
            "grant",
            "45",
        )
        await _as(
            live,
            owner,
            lambda c: rbac.grant_specialty(
                c,
                owner,
                "43",
                "irrigation",
                reason="expired certificate",
                expires_at=datetime.now(UTC) - timedelta(days=1),
            ),
        )
        held = await _as(live, agro, lambda c: rbac.load_specialties(c, agro))
        assert held == frozenset({"soil"})  # the expired grant does not count
        assert has_specialty(agro, "soil") and not has_specialty(agro, "irrigation")

        await _as(
            live,
            owner,
            lambda c: rbac.revoke_specialty(c, owner, "43", "soil", reason="left the cooperative"),
        )
        held = await _as(live, agro, lambda c: rbac.load_specialties(c, agro))
        assert held == frozenset()
        # The history stays: three events, readable by the owner.
        n = await _as(
            live, owner, lambda c: c.fetchval("SELECT count(*) FROM user_specialty_events")
        )
        assert n == 3

    _run(body)


def test_non_owner_cannot_grant_even_with_raw_sql():
    rbac, AuthorityRefused, _h, _r, _s = _platform()
    p = _people()

    async def body(live):
        for who in ("manager", "agro", "worker"):
            actor = p[who]
            with pytest.raises(AuthorityRefused):
                await _as(
                    live,
                    actor,
                    lambda c, a=actor: rbac.grant_specialty(
                        c, a, "44", "soil", reason="should be refused"
                    ),
                )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await _as(
                    live,
                    actor,
                    lambda c, a=actor: c.execute(
                        "INSERT INTO user_specialty_events (tenant_id, user_id, specialty, action,"
                        " actor_user_id, reason) VALUES ($1::uuid, '44', 'soil', 'grant', $2,"
                        " 'raw insert by a non-owner')",
                        T1,
                        a.user_id,
                    ),
                )

    _run(body)


def test_owner_cannot_forge_an_actor_or_grant_itself():
    p = _people()

    async def body(live):
        owner = p["owner"]
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await _as(
                live,
                owner,
                lambda c: c.execute(
                    "INSERT INTO user_specialty_events (tenant_id, user_id, specialty, action,"
                    " actor_user_id, reason) VALUES ($1::uuid, '43', 'soil', 'grant', '46',"
                    " 'forged actor id here')",
                    T1,
                ),
            )
        for myself in ("45", "45 ", " 45"):  # spacing does not make another person
            with pytest.raises(asyncpg.CheckViolationError):
                await _as(
                    live,
                    owner,
                    lambda c, u=myself: c.execute(
                        "INSERT INTO user_specialty_events (tenant_id, user_id, specialty, action,"
                        " actor_user_id, reason) VALUES ($1::uuid, $2, 'soil', 'grant', '45',"
                        " 'granting myself')",
                        T1,
                        u,
                    ),
                )

    _run(body)


def test_history_is_append_only_for_everyone():
    rbac, _refused, _h, _r, _s = _platform()
    p = _people()

    async def body(live):
        owner = p["owner"]
        await _as(
            live,
            owner,
            lambda c: rbac.grant_specialty(c, owner, "43", "energy", reason="pump audit 2026"),
        )
        for sql in (
            "UPDATE user_specialty_events SET specialty = 'soil'",
            "DELETE FROM user_specialty_events",
        ):
            with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
                await _as(live, owner, lambda c, s=sql: c.execute(s))
        with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
            await live.admin.execute("TRUNCATE user_specialty_events")
        with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
            await live.admin.execute("DELETE FROM user_specialty_events")
        n = await _as(
            live, owner, lambda c: c.fetchval("SELECT count(*) FROM user_specialty_events")
        )
        assert n == 1

    _run(body)


def test_tenant_isolation_and_own_rows_only():
    rbac, _refused, _h, _r, _s = _platform()
    p = _people()

    async def body(live):
        owner, agro, worker, owner_t2 = p["owner"], p["agro"], p["worker"], p["owner_t2"]
        await _as(
            live,
            owner,
            lambda c: rbac.grant_specialty(c, owner, "43", "soil", reason="tenant one grant"),
        )
        await _as(
            live,
            owner_t2,
            lambda c: rbac.grant_specialty(
                c, owner_t2, "43", "irrigation", reason="tenant two grant"
            ),
        )
        # Same sub "43" in another tenant: each tenant sees only its own grant.
        assert await _as(live, agro, lambda c: rbac.load_specialties(c, agro)) == frozenset(
            {"soil"}
        )
        n = await _as(
            live, owner_t2, lambda c: c.fetchval("SELECT count(*) FROM user_specialty_events")
        )
        assert n == 1
        # A non-owner reads only its own events, not another user's.
        assert (
            await _as(
                live, worker, lambda c: c.fetchval("SELECT count(*) FROM user_specialty_events")
            )
            == 0
        )
        # No tenant context: nothing read, nothing written.
        conn = await live.app()
        try:
            assert await conn.fetchval("SELECT count(*) FROM user_specialty_events") == 0
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(
                    "INSERT INTO user_specialty_events (tenant_id, user_id, specialty, action,"
                    " actor_user_id, reason) VALUES ($1::uuid, '43', 'soil', 'grant', '45',"
                    " 'no tenant context set')",
                    T1,
                )
        finally:
            await conn.close()

    _run(body)


def test_cross_tenant_insert_is_refused():
    p = _people()

    async def body(live):
        owner = p["owner"]
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await _as(
                live,
                owner,
                lambda c: c.execute(
                    "INSERT INTO user_specialty_events (tenant_id, user_id, specialty, action,"
                    " actor_user_id, reason) VALUES ($1::uuid, '43', 'soil', 'grant', '45',"
                    " 'into the other tenant')",
                    T2,
                ),
            )

    _run(body)
