"""v310 (what staging received by hand in R34, R35 and R45) on a live PostgreSQL.

Each case copies a template built from ``migrations/MANIFEST.txt`` without v310 (v307 included)
and applies v310 with asyncpg. Proven:

* the hand-applied staging state, rebuilt here from the round statements, has the footprint
  measured after running the round scripts themselves (R34 bind job, R35 tenant.sql and
  model/apply.sql, R45 steps); v310 on it verifies and rewrites no catalog row;
* a fresh install leaves that same footprint (the worker identities NOLOGIN); a second apply
  rewrites no catalog row;
* v307 verifies the staging state, R45's five items on R27 roles included, without change,
  and v310 after it; v307 refuses any other form of those five items;
* set_tenant_context runs as SECURITY INVOKER with search_path=pg_catalog, pg_temp and still
  scopes RLS for an unprivileged role; its v9_foundation form is altered again, any other form raises;
* device_command_scope limits the device role to device.create rows of its tenant;
* r39_plan reaches the R27 writer through R45's EXECUTE grant and leaves one outbox row;
* drift raises and rolls back; a database without R27 gets nothing; down then up.

The server is ``TEST_DATABASE_ADMIN_URL`` or ``TEST_DATABASE_URL`` (a superuser: it creates
databases and roles). ``STAGING_OWNERSHIP_SYNC_CERTIFICATION_REQUIRED=1`` turns a missing
database into a failure; without it every case is a declared skip that says why.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]

# Read before any import: on a certifying runner a missing driver fails the module.
_REQUIRED = os.getenv("STAGING_OWNERSHIP_SYNC_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
except ImportError:
    if _REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "migrations"
V307 = "v307_r27_owner_write_functions.sql"
V307_DOWN = "v307_r27_owner_write_functions.down.sql"
V310 = "v310_staging_ownership_sync.sql"
V310_DOWN = "v310_staging_ownership_sync.down.sql"
DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
WORKERS = {
    "sahool_r33_plugin_worker": "sahool_r27_plugin_lease_caller",
    "sahool_r33_actuator_worker": "sahool_r27_actuator_lease_caller",
    "sahool_r34_model_worker": "sahool_r27_model_lease_caller",
}
ROLES = (
    *WORKERS,
    "sahool_r34_model_context_owner",
    "sahool_r39_devices",
    "sahool_r39_device_call",
    "sahool_r38_history_owner",
    "sahool_r39_plan_owner",
)
ROLE_LIST = ", ".join(f"'{r}'" for r in ROLES)

# The five R45 items on R27 roles: three routines R27 owner roles own, two R27 writers that
# sahool_r39_plan_owner may execute. v307 accepts each absent or exactly as R45 left it.
R45_ON_R27 = (
    "r39_register_device",
    "r39_ingest",
    "confirm_imagery_tracking",
    "write_actuator_command_outbox_enqueue",
    "write_iot_command_dispatch_dispatch",
)


# Everything in one database that belongs to or names a v310 role, plus set_tenant_context and
# CONNECT on this database, one line per fact, sorted. Independent of who owns the tables and the
# database: a grantor is reported as "is the object's owner", and set_tenant_context's owner and
# grants (the migration role's, kept by R35 and v310) are not printed. rolcanlogin is left out for the
# worker identities (a deploy concern: staging has logins, v310 creates NOLOGIN roles).
FOOTPRINT_SQL = rf"""
WITH r AS (SELECT oid, rolname FROM pg_roles WHERE rolname IN ({ROLE_LIST}))
SELECT line FROM (
  SELECT 'role ' || rolname || ' ' || concat_ws(',', rolsuper, rolinherit, rolcreaterole, rolcreatedb,
         CASE WHEN rolname LIKE '%\_worker' THEN 'login?' ELSE rolcanlogin::text END,
         rolreplication, rolbypassrls, rolconnlimit, rolvaliduntil, rolconfig) AS line
    FROM pg_roles WHERE oid IN (SELECT oid FROM r)
  UNION ALL
  SELECT 'member ' || roleid::regrole || ' ' || member::regrole || ' ' || admin_option FROM pg_auth_members
   WHERE roleid IN (SELECT oid FROM r) OR member IN (SELECT oid FROM r)
  UNION ALL
  SELECT 'routine ' || concat_ws(' | ', p.oid::regprocedure,
         CASE WHEN p.proname = 'set_tenant_context' THEN 'migration owner' ELSE p.proowner::regrole::text END,
         p.prosecdef, p.proconfig,
         md5(p.prosrc), p.prorettype::regtype, p.proretset, p.provolatile, p.proisstrict, p.proleakproof,
         p.prokind, l.lanname, p.proargnames, p.proargmodes, p.proallargtypes::regtype[],
         CASE WHEN p.proname = 'set_tenant_context' THEN 'grants not owned' ELSE p.proacl::text END,
         p.pronargdefaults, p.proparallel, p.procost, p.prorows)
    FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang
   WHERE p.proowner IN (SELECT oid FROM r) OR p.proname = 'set_tenant_context'
      OR EXISTS (SELECT FROM aclexplode(p.proacl) a WHERE a.grantee IN (SELECT oid FROM r))
  UNION ALL
  SELECT 'schema ' || n.nspname || ' ' || a.grantee::regrole || ' ' || a.privilege_type || ' ' || a.is_grantable
    FROM pg_namespace n, aclexplode(n.nspacl) a WHERE a.grantee IN (SELECT oid FROM r)
  UNION ALL
  SELECT 'relation ' || c.oid::regclass || ' ' || c.relkind::text || ' ' || a.grantee::regrole || ' '
         || a.privilege_type || ' ' || a.is_grantable || ' ' || (a.grantor = c.relowner)
    FROM pg_class c, aclexplode(c.relacl) a WHERE a.grantee IN (SELECT oid FROM r)
  UNION ALL
  SELECT 'column ' || t.attrelid::regclass || '.' || t.attname || ' ' || a.grantee::regrole || ' '
         || a.privilege_type || ' ' || a.is_grantable || ' '
         || (a.grantor = (SELECT relowner FROM pg_class WHERE oid = t.attrelid))
    FROM pg_attribute t, aclexplode(t.attacl) a WHERE a.grantee IN (SELECT oid FROM r)
  UNION ALL
  SELECT 'policy ' || concat_ws(' | ', schemaname, tablename, policyname, permissive, roles, cmd, qual, with_check)
    FROM pg_policies WHERE roles && ARRAY(SELECT rolname FROM r)::name[]
  UNION ALL
  SELECT 'database ' || a.grantee::regrole || ' ' || a.privilege_type || ' ' || a.is_grantable || ' '
         || (a.grantor = d.datdba)
    FROM pg_database d, aclexplode(d.datacl) a
   WHERE d.datname = current_database() AND a.grantee IN (SELECT oid FROM r)
  UNION ALL
  SELECT 'shdepend ' || classid::regclass || ' ' || deptype::text || ' ' || count(*)
    FROM pg_shdepend
   WHERE refclassid = 'pg_authid'::regclass AND refobjid IN (SELECT oid FROM r)
     AND (dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
          OR (dbid = 0 AND classid = 'pg_database'::regclass
              AND objid = (SELECT oid FROM pg_database WHERE datname = current_database())))
   GROUP BY classid, deptype
) f ORDER BY line
"""
# FOOTPRINT_SQL measured (PostgreSQL 16) on a database built from this MANIFEST without v310, in
# a cluster with none of the eight roles, after running the round scripts themselves, unchanged
# but for their database-name and Railway scope guards and the worker passwords: the R34 bind
# job's three statements per worker, R35's tenant.sql ALTERs, R34 model/apply.sql (r34/model/
# apply.sql, sha256 below) and the R35 model worker statements, then the R45 placeholder role and
# its 34 steps (r45/installer.py DATA["steps"], R45 SHA256SUMS). That is the hand-applied state.
#   r34/model/apply.sql   0a510a537e1d5e39e21b49840cf5ba28eec2233f1a70ef788d43b55c7ee3959b
#   r35/tenant.sql        e5d729daa847b1fcc9383c71e908ca3c12accf37f04bbe5a74031d33e1d4fa22
#   r45/installer.py      23b37fd928513a54274da4d81e8960784ff1af84834271c1b80b00969fa0663c
#                         (the script_sha256 of the R45 staging job in r45/evidence/staging.json)
STAGING_FOOTPRINT = (117, "52d23b2f2cd4d72549c576ae0ec8f682a1a2daf4703cb3f338d7a1c6629c5b28")


def _manifest() -> list[str]:
    lines = (MIGRATIONS / "MANIFEST.txt").read_text(encoding="utf-8").splitlines()
    return [s for s in (line.strip() for line in lines) if s and not s.startswith("#")]


def _sql(name: str) -> str:
    return (MIGRATIONS / name).read_text(encoding="utf-8")


def _v310_steps() -> tuple[list[str], list[str]]:
    """The round statements v310 carries verbatim: R34 model/apply.sql's, then R45's."""
    text = _sql(V310)
    model = re.search(r"model_context constant text\[\] := ARRAY\[(.*?)\];\n", text, re.S)
    r45 = re.search(r"r45 constant text\[\] := ARRAY\[(.*?)\];\n", text, re.S)
    assert model and r45
    return (
        re.findall(r"\$v310\$(.*?)\$v310\$", model.group(1), re.S),
        re.findall(r"\$v310\$(.*?)\$v310\$", r45.group(1), re.S),
    )


def _dsn(database: str) -> str:
    head, _, tail = DSN.rpartition("/")
    query = tail.partition("?")[2]
    return f"{head}/{database}" + (f"?{query}" if query else "")


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        if not await conn.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
            return "the DSN role cannot create the throwaway databases and roles (not superuser)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())


@pytest.fixture(autouse=True)
def _database_or_declared_skip():
    if _WHY:
        message = f"v310 live proof has no database: {_WHY}"
        if _REQUIRED:
            pytest.fail(message, pytrace=False)
        pytest.skip(f"declared skip (not a pass): {message}")


async def _admin(sql: str, *args):
    conn = await asyncpg.connect(DSN)
    try:
        return (
            await conn.fetchval(sql, *args)
            if args or sql.lstrip().startswith("SELECT")
            else (await conn.execute(sql))
        )
    finally:
        await conn.close()


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def template():
    """A database holding the manifest without v310 (v307 included); each case copies it."""
    if _WHY:
        yield None
        return
    name = f"v310_tpl_{uuid.uuid4().hex[:10]}"
    roles_before = run(_admin(f"SELECT count(*) FROM pg_roles WHERE rolname IN ({ROLE_LIST})"))

    async def build():
        await _admin(f'CREATE DATABASE "{name}"')
        conn = await asyncpg.connect(_dsn(name))
        try:
            for file in _manifest():
                if file != V310:
                    await conn.execute(_sql(file))
        finally:
            await conn.close()

    run(build())
    yield name
    run(_admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    if roles_before == 0:
        # This module created the roles in a cluster that had none: leave it as it was found.
        async def drop_roles():
            conn = await asyncpg.connect(DSN)
            try:
                for role in ROLES:
                    await conn.execute(f'DROP ROLE IF EXISTS "{role}"')
            finally:
                await conn.close()

        run(drop_roles())


class Db:
    """A throwaway copy of the template, with a superuser connection that records notices."""

    def __init__(self, template_name: str):
        self.name = f"v310_case_{uuid.uuid4().hex[:10]}"
        self.template = template_name
        self.notices: list[str] = []

    async def __aenter__(self):
        await _admin(f'CREATE DATABASE "{self.name}" TEMPLATE "{self.template}"')
        self.conn = await asyncpg.connect(_dsn(self.name))
        self.conn.add_log_listener(lambda _c, msg: self.notices.append(msg.message))
        return self

    async def __aexit__(self, *_exc):
        await self.conn.close()
        await _admin(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')
        return False

    async def up(self, *, allow_install: bool = False) -> None:
        if allow_install:
            await self.conn.execute("SET sahool_v310.allow_install = 'on'")
        try:
            await self.conn.execute(_sql(V310))
        finally:
            if allow_install:
                await self.conn.execute("RESET sahool_v310.allow_install")

    async def down(self) -> None:
        await self.conn.execute(_sql(V310_DOWN))

    async def must_raise(self, file: str, pattern: str) -> None:
        with pytest.raises(asyncpg.RaiseError, match=pattern):
            await self.conn.execute(_sql(file))
        await self.conn.execute("ROLLBACK")  # the failed file leaves its transaction aborted

    async def footprint(self) -> list[str]:
        await self.conn.execute("SET search_path = pg_catalog, pg_temp")
        try:
            return [r["line"] for r in await self.conn.fetch(FOOTPRINT_SQL)]
        finally:
            await self.conn.execute("RESET search_path")

    async def catalog_versions(self) -> list[tuple]:
        """xmin of every catalog row v310 could write: unchanged means nothing was rewritten."""
        rows = await self.conn.fetch(
            """
            SELECT 'proc', p.oid::regprocedure::text, p.xmin::text FROM pg_proc p
             WHERE p.pronamespace = 'public'::regnamespace
            UNION ALL SELECT 'policy', pol.polname || '@' || pol.polrelid::regclass, pol.xmin::text
              FROM pg_policy pol
            UNION ALL SELECT 'class', c.oid::regclass::text, c.xmin::text FROM pg_class c
             WHERE c.relnamespace = 'public'::regnamespace
            UNION ALL SELECT 'attribute', a.attrelid::regclass || '.' || a.attname, a.xmin::text
              FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
             WHERE c.relnamespace = 'public'::regnamespace AND a.attacl IS NOT NULL
            UNION ALL SELECT 'namespace', n.nspname, n.xmin::text FROM pg_namespace n
            UNION ALL SELECT 'database', d.datname, d.xmin::text FROM pg_database d
             WHERE d.datname = current_database()
            UNION ALL SELECT 'member', m.roleid::regrole || '>' || m.member::regrole, m.xmin::text
              FROM pg_auth_members m
            UNION ALL SELECT 'role', r.rolname, r.xmin::text FROM pg_authid r
            ORDER BY 1, 2
            """
        )
        return [tuple(r) for r in rows]

    async def hand_applied_staging_state(self) -> list[str]:
        """The rounds as staging ran them: R34 bind job, R35 job (tenant.sql, model/apply.sql,
        model worker), R45 job. Roles another database of the cluster already has are reused
        (a worker is made a login, as on staging); returns the worker roles this call made logins."""
        c = self.conn
        made_login: list[str] = []
        model, r45 = _v310_steps()

        async def role(name: str, ddl: str) -> None:
            if await c.fetchval("SELECT count(*) FROM pg_roles WHERE rolname = $1", name):
                return
            await c.execute(ddl)

        async with c.transaction():  # R34 bind job
            for worker, caller in list(WORKERS.items())[:2]:
                await self._login_worker(worker, made_login)
                await c.execute(f'GRANT CONNECT ON DATABASE "{self.name}" TO {worker}')
                await c.execute(f"GRANT {caller} TO {worker}")
        async with c.transaction():  # R35 job: tenant.sql, then model/apply.sql, then the worker
            await c.execute("SET LOCAL search_path=pg_catalog")
            await c.execute("ALTER FUNCTION public.set_tenant_context(text) SECURITY INVOKER")
            await c.execute(
                "ALTER FUNCTION public.set_tenant_context(text) SET search_path=pg_catalog,pg_temp"
            )
            await role(
                "sahool_r34_model_context_owner",
                "CREATE ROLE sahool_r34_model_context_owner NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB"
                " NOCREATEROLE NOREPLICATION NOBYPASSRLS",
            )
            for step in model:
                await c.execute(step)
            await self._login_worker("sahool_r34_model_worker", made_login)
            await c.execute(f'GRANT CONNECT ON DATABASE "{self.name}" TO sahool_r34_model_worker')
            await c.execute("GRANT sahool_r27_model_lease_caller TO sahool_r34_model_worker")
        async with c.transaction():  # R45 job
            await c.execute("SET LOCAL search_path=pg_catalog")
            await role(
                "sahool_r39_devices", "CREATE ROLE sahool_r39_devices NOLOGIN INHERIT NOBYPASSRLS"
            )
            for step in r45:  # its 34 steps, in R45's order
                found = re.match(r"CREATE ROLE ([a-z0-9_]+) ", step)
                if found:
                    await role(found.group(1), step)
                elif step == "GRANT sahool_r39_device_call TO sahool_r39_devices;":
                    if not await c.fetchval(
                        "SELECT count(*) FROM pg_auth_members WHERE roleid = 'sahool_r39_device_call'::regrole"
                        " AND member = 'sahool_r39_devices'::regrole"
                    ):
                        await c.execute(step)
                else:
                    await c.execute(step)
        return made_login

    async def _login_worker(self, worker: str, made_login: list[str]) -> None:
        c = self.conn
        if not await c.fetchval("SELECT count(*) FROM pg_roles WHERE rolname = $1", worker):
            await c.execute(
                f"CREATE ROLE {worker} LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE"
                " NOREPLICATION NOBYPASSRLS"
            )
            made_login.append(worker)
        elif not await c.fetchval("SELECT rolcanlogin FROM pg_roles WHERE rolname = $1", worker):
            await c.execute(f"ALTER ROLE {worker} LOGIN")
            made_login.append(worker)


async def _restore_nologin(conn, workers: list[str]) -> None:
    await conn.execute("ROLLBACK")  # harmless when no transaction is open
    for worker in workers:
        await conn.execute(f"ALTER ROLE {worker} NOLOGIN")


def _digest(lines: list[str]) -> tuple[int, str]:
    return len(lines), hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _r45_step(prefix: str) -> str:
    return next(s for s in _v310_steps()[1] if s.startswith(prefix))


def test_hand_applied_staging_state_is_verified_without_change(template):
    async def case():
        async with Db(template) as db:
            made_login = await db.hand_applied_staging_state()
            try:
                lines = await db.footprint()
                assert _digest(lines) == STAGING_FOOTPRINT, (
                    "the rebuilt staging state differs from the round scripts' own:\n"
                    + "\n".join(lines)
                )
                before = await db.catalog_versions()
                db.notices.clear()
                await db.up()
                assert await db.catalog_versions() == before
                assert await db.footprint() == lines
                assert any(f"database {db.name}=verify" in n for n in db.notices), db.notices
                assert any("3 R45 routines owned by R27 roles" in n for n in db.notices), db.notices
            finally:
                await _restore_nologin(db.conn, made_login)

    run(case())


def test_production_like_database_without_r34_r45_is_skipped_without_change(template):
    """Option (b): a database with v307/R27 and no R34-R45 objects (production) is left untouched."""

    async def case():
        async with Db(template) as db:
            c = db.conn
            before = await db.catalog_versions()
            db.notices.clear()
            await db.up()
            assert any(
                "has no R34-R45 objects; skipping (staging-only sync)" in n for n in db.notices
            ), db.notices
            assert await db.catalog_versions() == before
            row = await c.fetchrow(
                "SELECT prosecdef, proconfig FROM pg_proc"
                " WHERE oid = 'public.set_tenant_context(text)'::regprocedure"
            )
            assert (row["prosecdef"], row["proconfig"]) == (
                True,
                ["search_path=public, pg_catalog"],
            )
            # Partial R35 trace alone (without R34/R45 objects) must NOT be skipped; verify raises.
            await c.execute("ALTER FUNCTION public.set_tenant_context(text) SECURITY INVOKER")
            await c.execute(
                "ALTER FUNCTION public.set_tenant_context(text) SET search_path=pg_catalog,pg_temp"
            )
            await db.must_raise(V310, r"staging-sync objects in database .* are partial or differ")

    run(case())


def test_fresh_install_is_the_staging_state(template):
    async def case():
        async with Db(template) as db:
            login_query = (
                "SELECT rolname, rolcanlogin FROM pg_roles WHERE rolname = ANY($1::text[])"
            )
            existing = {
                r["rolname"]: r["rolcanlogin"]
                for r in await db.conn.fetch(login_query, list(WORKERS))
            }
            await db.up(allow_install=True)
            assert any(f"database {db.name}=install" in n for n in db.notices), db.notices
            lines = await db.footprint()
            assert _digest(lines) == STAGING_FOOTPRINT, (
                "a fresh install differs from staging:\n" + "\n".join(lines)
            )
            for name in R45_ON_R27:
                assert [line for line in lines if name + "(" in line], name
            # Identities v310 creates are not logins; ones the cluster already had keep their state.
            after = {
                r["rolname"]: r["rolcanlogin"]
                for r in await db.conn.fetch(login_query, list(WORKERS))
            }
            assert after == {w: existing.get(w, False) for w in WORKERS}


def test_second_apply_changes_nothing(template):
    async def case():
        async with Db(template) as db:
            await db.up(allow_install=True)
            before = await db.catalog_versions()
            footprint = await db.footprint()
            db.notices.clear()
            await db.up()
            assert await db.catalog_versions() == before
            assert await db.footprint() == footprint
            assert any(f"database {db.name}=verify" in n for n in db.notices), db.notices

    run(case())


def test_v307_verifies_the_staging_state_with_r45_and_around_v310(template):
    async def case():
        async with Db(template) as staging:
            made_login = await staging.hand_applied_staging_state()
            try:
                # The next migrator run on staging: v307 (verify) and then v310 (verify), no change.
                before = await staging.catalog_versions()
                staging.notices.clear()
                await staging.conn.execute(_sql(V307))
                await staging.up()
                assert await staging.catalog_versions() == before
                assert any("v307: R27_checked" in n for n in staging.notices), staging.notices
                assert any(f"database {staging.name}=verify" in n for n in staging.notices), (
                    staging.notices
                )
            finally:
                await _restore_nologin(staging.conn, made_login)
        async with Db(template) as db:
            await db.up(allow_install=True)
            before = await db.catalog_versions()
            await db.conn.execute(_sql(V307))
            await db.up()
            await db.conn.execute(_sql(V307))
            assert await db.catalog_versions() == before
            assert any("v307: R27_checked" in n for n in db.notices), db.notices

    run(case())


def test_v307_refuses_any_other_form_of_the_r45_items(template):
    """v307 accepts the five R45 items only as R45 left them, and nothing else on R27 roles."""
    register = _r45_step("CREATE FUNCTION public.r39_register_device(")
    imagery = _r45_step("CREATE FUNCTION public.confirm_imagery_tracking(")
    writer = "public.write_actuator_command_outbox_enqueue(uuid,uuid,uuid,text,text,text,text,jsonb,text)"
    ingest = "public.r39_ingest(uuid,text,text,numeric,text,timestamptz,boolean)"
    register_sig = "public.r39_register_device(uuid,text,text,text,text,text)"
    third = (
        "public.write_users_verified(integer)"  # an R27 routine that is not one of the two writers
    )

    async def case():
        async with Db(template) as db:
            c = db.conn
            await db.up(allow_install=True)
            footprint = await db.footprint()
            for drift, undo, pattern in (
                (
                    register.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION").replace(
                        "RETURN true;", "RETURN false;"
                    ),
                    register.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"),
                    r"routines: differs public\.r39_register_device\(",
                ),
                (
                    imagery.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION").replace(
                        "SET search_path=pg_catalog,pg_temp",
                        "SET search_path=pg_catalog,public,pg_temp",
                    ),
                    imagery.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"),
                    r"routines: differs public\.confirm_imagery_tracking\(",
                ),
                (
                    f"GRANT EXECUTE ON FUNCTION {ingest} TO sahool_r39_devices",
                    f"REVOKE EXECUTE ON FUNCTION {ingest} FROM sahool_r39_devices",
                    r"routines: differs public\.r39_ingest\(",
                ),
                (
                    f"GRANT EXECUTE ON FUNCTION {writer} TO sahool_r39_device_call",
                    f"REVOKE EXECUTE ON FUNCTION {writer} FROM sahool_r39_device_call",
                    r"routines: differs public\.write_actuator_command_outbox_enqueue\(",
                ),
                (
                    f"REVOKE EXECUTE ON FUNCTION {writer} FROM sahool_r39_plan_owner;"
                    f"GRANT EXECUTE ON FUNCTION {writer} TO sahool_r39_plan_owner WITH GRANT OPTION",
                    f"REVOKE GRANT OPTION FOR EXECUTE ON FUNCTION {writer} FROM sahool_r39_plan_owner",
                    r"routines: differs public\.write_actuator_command_outbox_enqueue\(",
                ),
                (
                    "CREATE FUNCTION public.r39_extra() RETURNS int LANGUAGE sql SECURITY DEFINER"
                    " SET search_path=pg_catalog,pg_temp AS 'SELECT 1';"
                    "ALTER FUNCTION public.r39_extra() OWNER TO sahool_r27_owner_devices",
                    "DROP FUNCTION public.r39_extra()",
                    r"routines: unexpected r39_extra\(\)",
                ),
                # Each case below names the one v307 check that catches it (a mutant without
                # that check leaves the database accepted, or raises with another message).
                (  # prosecdef
                    f"ALTER FUNCTION {register_sig} SECURITY INVOKER",
                    f"ALTER FUNCTION {register_sig} SECURITY DEFINER",
                    r"routines: differs public\.r39_register_device\(",
                ),
                (  # proowner (also caught by the ACL grantor check: ALTER OWNER rewrites the ACL)
                    f"ALTER FUNCTION {ingest} OWNER TO sahool_r27_owner_platform",
                    f"ALTER FUNCTION {ingest} OWNER TO sahool_r27_owner_devices",
                    r"routines: differs public\.r39_ingest\(",
                ),
                (  # the plan-owner ACL entry is allowed on the two writers only
                    f"GRANT EXECUTE ON FUNCTION {third} TO sahool_r39_plan_owner",
                    f"REVOKE EXECUTE ON FUNCTION {third} FROM sahool_r39_plan_owner",
                    r"routines: differs public\.write_users_verified\(integer\)",
                ),
                (  # R45 routines are excluded by exact signature, not by name
                    "CREATE FUNCTION public.r39_register_device(t uuid) RETURNS boolean LANGUAGE sql"
                    " SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS 'SELECT true';"
                    "ALTER FUNCTION public.r39_register_device(uuid) OWNER TO sahool_r27_owner_devices",
                    "DROP FUNCTION public.r39_register_device(uuid)",
                    r"unexpected r39_register_device\(uuid\)",
                ),
                (  # no overload, whoever owns it
                    "CREATE FUNCTION public.r39_ingest(t uuid) RETURNS int LANGUAGE sql AS 'SELECT 1'",
                    "DROP FUNCTION public.r39_ingest(uuid)",
                    r"routines: differs public\.r39_ingest\(",
                ),
            ):
                await c.execute(drift)
                await db.must_raise(V307, pattern)
                await c.execute(undo)
                assert await db.footprint() == footprint
                await c.execute(_sql(V307))
                await db.up()

    run(case())


def test_set_tenant_context_is_invoker_and_still_scopes_rls(template):
    async def case():
        async with Db(template) as db:
            c = db.conn
            await db.up(allow_install=True)
            row = await c.fetchrow(
                "SELECT prosecdef, proconfig FROM pg_proc WHERE oid = 'public.set_tenant_context(text)'::regprocedure"
            )
            assert (row["prosecdef"], row["proconfig"]) == (
                False,
                ["search_path=pg_catalog, pg_temp"],
            )
            t1, t2 = uuid.uuid4(), uuid.uuid4()
            for tenant, kind in ((t1, "device.create"), (t1, "other"), (t2, "device.create")):
                await c.execute(
                    "INSERT INTO public.commands(command_id, command_type, actor_id, tenant_id, payload, source)"
                    " VALUES (gen_random_uuid(), $1, 'test', $2, '{}', 'edge')",
                    kind,
                    tenant,
                )
            reader = f"v310_reader_{uuid.uuid4().hex[:8]}"
            await c.execute(
                f'CREATE ROLE "{reader}" NOLOGIN; GRANT USAGE ON SCHEMA public TO "{reader}";'
                f'GRANT SELECT ON public.commands TO "{reader}";'
                f'GRANT EXECUTE ON FUNCTION public.set_tenant_context(text) TO "{reader}"'
            )
            try:
                async with c.transaction():
                    await c.execute(f'SET LOCAL ROLE "{reader}"')
                    assert await c.fetchval("SELECT count(*) FROM public.commands") == 0
                    await c.execute("SELECT public.set_tenant_context($1)", str(t1))
                    assert await c.fetchval(
                        "SELECT current_setting('app.current_tenant', true)"
                    ) == str(t1)
                    assert await c.fetchval("SELECT count(*) FROM public.commands") == 2
                    assert (
                        await c.fetchval("SELECT count(DISTINCT tenant_id) FROM public.commands")
                        == 1
                    )
            finally:
                await c.execute(f'DROP OWNED BY "{reader}"; DROP ROLE "{reader}"')

            # Every manifest run restores the v9_foundation form first; v310 then alters it again.
            foundation = _sql("v9_foundation.sql")
            start = foundation.index("CREATE OR REPLACE FUNCTION set_tenant_context")
            ddl = foundation[
                start : foundation.index(
                    "SECURITY DEFINER SET search_path = public, pg_catalog;", start
                )
            ]
            await c.execute(ddl + "SECURITY DEFINER SET search_path = public, pg_catalog;")
            db.notices.clear()
            await db.up()
            assert any("now runs as SECURITY INVOKER" in n for n in db.notices), db.notices
            await c.execute(
                "ALTER FUNCTION public.set_tenant_context(text) SET search_path = public"
            )
            await db.must_raise(V310, r"neither the v9_foundation nor the R35 form")
            await c.execute(
                "ALTER FUNCTION public.set_tenant_context(text) SET search_path = pg_catalog, pg_temp"
            )
            await db.up()

    run(case())


def test_device_command_scope_limits_the_device_role_to_device_create_in_its_tenant(template):
    async def case():
        async with Db(template) as db:
            c = db.conn
            await db.up(allow_install=True)
            t1, t2 = uuid.uuid4(), uuid.uuid4()
            for tenant, kind in ((t1, "device.create"), (t1, "other"), (t2, "device.create")):
                await c.execute(
                    "INSERT INTO public.commands(command_id, command_type, actor_id, tenant_id, payload, source)"
                    " VALUES (gen_random_uuid(), $1, 'test', $2, '{}', 'edge')",
                    kind,
                    tenant,
                )
            insert = (
                "INSERT INTO public.commands(command_id, command_type, actor_id, tenant_id, payload, source, status)"
                " VALUES (gen_random_uuid(), $1, 'device', $2, '{}', 'edge', 'pending')"
            )

            async def as_device(body):
                async with c.transaction():
                    await c.execute("SET LOCAL ROLE sahool_r39_devices")  # member of the call role
                    await c.execute(f"SELECT set_config('app.current_tenant', '{t1}', true)")
                    await c.execute(f"SELECT set_config('app.tenant_id', '{t1}', true)")
                    return await body()

            rows = await as_device(
                lambda: c.fetch("SELECT command_type, tenant_id FROM public.commands")
            )
            assert [(r["command_type"], r["tenant_id"]) for r in rows] == [("device.create", t1)]
            await as_device(lambda: c.execute(insert, "device.create", t1))
            for kind, tenant in (("other", t1), ("device.create", t2)):
                with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
                    await as_device(
                        lambda kind=kind, tenant=tenant: c.execute(insert, kind, tenant)
                    )
            updated = await as_device(
                lambda: c.fetchval(
                    "WITH u AS (UPDATE public.commands SET status = 'succeeded' RETURNING command_type) SELECT count(*) FROM u"
                )
            )
            assert updated == 2  # the two device.create rows of t1, nothing else
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await as_device(lambda: c.execute("DELETE FROM public.commands"))
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await as_device(lambda: c.execute("UPDATE public.commands SET payload = '{}'"))

    run(case())


def test_r39_plan_reaches_the_r27_writer(template):
    async def case():
        async with Db(template) as db:
            c = db.conn
            await db.up(allow_install=True)
            tenant, field = uuid.uuid4(), uuid.uuid4()
            plan = (
                '{"recommendation_id": "r", "source_state_id": "s", "mode": "shadow", "status": "planned",'
                ' "commands": [{"command_id": "c1", "actuator_type": "valve", "protocol": "mqtt",'
                ' "target_id": "v1", "idempotency_key": "k1", "command": {}}]}'
            )
            async with c.transaction():
                await c.execute("SET LOCAL ROLE sahool_r27_call_platform")
                await c.execute(f"SELECT set_config('app.current_tenant', '{tenant}', true)")
                await c.execute(f"SELECT set_config('app.tenant_id', '{tenant}', true)")
                plan_id = await c.fetchval(
                    "SELECT public.r39_plan($1, $2, $3::jsonb)", tenant, field, plan
                )
                assert plan_id is not None
                # A replay returns the same plan and writes nothing more.
                assert (
                    await c.fetchval(
                        "SELECT public.r39_plan($1, $2, $3::jsonb)", tenant, field, plan
                    )
                    == plan_id
                )
            rows = await c.fetch(
                "SELECT execution_plan_id, command_id FROM public.actuator_command_outbox WHERE tenant_id = $1",
                tenant,
            )
            assert [(r["execution_plan_id"], r["command_id"]) for r in rows] == [(plan_id, "c1")]

    run(case())


def test_drift_raises_and_rolls_back(template):
    async def case():
        async with Db(template) as db:
            c = db.conn
            await db.up(allow_install=True)
            footprint = await db.footprint()
            role = f"v310_drift_{uuid.uuid4().hex[:8]}"
            await c.execute(f'CREATE ROLE "{role}" NOLOGIN')
            try:
                for drift, undo, pattern in (
                    (
                        f'GRANT EXECUTE ON FUNCTION public.model_claim_metadata(uuid,uuid) TO "{role}"',
                        f'REVOKE EXECUTE ON FUNCTION public.model_claim_metadata(uuid,uuid) FROM "{role}"',
                        r"differs public\.model_claim_metadata",
                    ),
                    (
                        "DROP POLICY device_command_scope ON public.commands",
                        None,
                        r"policies: missing commands device_command_scope",
                    ),
                    (
                        "GRANT DELETE ON public.commands TO sahool_r39_device_call",
                        "REVOKE DELETE ON public.commands FROM sahool_r39_device_call",
                        r"table grants: unexpected commands sahool_r39_device_call DELETE",
                    ),
                    (
                        f'GRANT "{role}" TO sahool_r33_plugin_worker',
                        f'REVOKE "{role}" FROM sahool_r33_plugin_worker',
                        rf"role memberships: unexpected {role} > sahool_r33_plugin_worker",
                    ),
                    (
                        "GRANT EXECUTE ON FUNCTION public.lock_invitation(text) TO sahool_r39_plan_owner",
                        "REVOKE EXECUTE ON FUNCTION public.lock_invitation(text) FROM sahool_r39_plan_owner",
                        r"unexpected EXECUTE for sahool_r39_plan_owner on lock_invitation",
                    ),
                    (
                        "ALTER ROLE sahool_r39_plan_owner BYPASSRLS",
                        "ALTER ROLE sahool_r39_plan_owner NOBYPASSRLS",
                        r"roles missing or with other attributes: sahool_r39_plan_owner",
                    ),
                    (
                        "GRANT CREATE ON SCHEMA public TO sahool_r39_plan_owner",
                        "REVOKE CREATE ON SCHEMA public FROM sahool_r39_plan_owner",
                        r"schema grants: unexpected public sahool_r39_plan_owner CREATE",
                    ),
                    (
                        "GRANT SELECT(command_id) ON public.commands TO sahool_r38_history_owner",
                        "REVOKE SELECT(command_id) ON public.commands FROM sahool_r38_history_owner",
                        r"column grants: unexpected commands\.command_id sahool_r38_history_owner SELECT",
                    ),
                    (
                        "ALTER DEFAULT PRIVILEGES FOR ROLE sahool_r39_plan_owner REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC",
                        "ALTER DEFAULT PRIVILEGES FOR ROLE sahool_r39_plan_owner GRANT EXECUTE ON FUNCTIONS TO PUBLIC",
                        r"other dependencies: pg_default_acl:o sahool_r39_plan_owner",
                    ),
                ):
                    await c.execute(drift)
                    await db.must_raise(V310, pattern)
                    if undo is None:
                        await db.down()
                        await db.up(allow_install=True)
                    else:
                        await c.execute(undo)
                    assert await db.footprint() == footprint
                    await db.up()
            finally:
                await c.execute("ROLLBACK")  # harmless when no transaction is open
                await c.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')

            # The R45 items on R27 roles are v310's too: another body, or a missing grant, is drift.
            register = _r45_step("CREATE FUNCTION public.r39_register_device(")
            await c.execute(
                register.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION").replace(
                    "RETURN true;", "RETURN false;"
                )
            )
            await db.must_raise(
                V310, r"R45 items on R27 roles: differs public\.r39_register_device"
            )
            await c.execute(register.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"))
            await db.up()
            writer = "public.write_iot_command_dispatch_dispatch(uuid,uuid,text,text,text,text,text,text,text,boolean,text,jsonb,jsonb)"
            await c.execute(f"REVOKE EXECUTE ON FUNCTION {writer} FROM sahool_r39_plan_owner")
            await db.must_raise(
                V310,
                r"R45 items on R27 roles: missing EXECUTE for sahool_r39_plan_owner on public\.write_iot_command_dispatch_dispatch",
            )
            await c.execute(f"GRANT EXECUTE ON FUNCTION {writer} TO sahool_r39_plan_owner")
            await db.up()
            assert await db.footprint() == footprint

    run(case())


def test_a_copied_database_gets_connect_back_and_nothing_else_is_repaired(template):
    """CREATE DATABASE ... TEMPLATE (as the live tests and a restore under a new name do) does not
    carry the database ACL, so the workers lose CONNECT there. v310 grants it again, in verify
    mode, and changes nothing on a second run; any other drift in the copy still raises."""

    async def case():
        async with Db(template) as db:
            await db.up(allow_install=True)
            await db.conn.close()  # CREATE DATABASE ... TEMPLATE needs the source idle
            for drifted in (False, True):
                copy = f"v310_copy_{uuid.uuid4().hex[:10]}"
                await _admin(f'CREATE DATABASE "{copy}" TEMPLATE "{db.name}"')
                try:
                    conn = await asyncpg.connect(_dsn(copy))
                    notices: list[str] = []
                    conn.add_log_listener(lambda _c, msg, sink=notices: sink.append(msg.message))
                    acl = "SELECT datacl::text, xmin::text FROM pg_database WHERE datname = current_database()"
                    try:
                        if drifted:
                            await conn.execute(
                                "DROP POLICY device_command_scope ON public.commands"
                            )
                            with pytest.raises(
                                asyncpg.RaiseError,
                                match=r"policies: missing commands device_command_scope",
                            ):
                                await conn.execute(_sql(V310))
                            await conn.execute("ROLLBACK")
                            continue
                        await conn.execute(_sql(V310))
                        assert any(f"database {copy}=verify" in n for n in notices), notices
                        granted = sorted(
                            n.rsplit(" ", 1)[1] for n in notices if "granted CONNECT" in n
                        )
                        assert granted == sorted(WORKERS), notices
                        before = await conn.fetchrow(acl)
                        notices.clear()
                        await conn.execute(_sql(V310))
                        assert not [n for n in notices if "granted CONNECT" in n], notices
                        assert await conn.fetchrow(acl) == before
                    finally:
                        await conn.close()
                finally:
                    await _admin(f'DROP DATABASE IF EXISTS "{copy}" WITH (FORCE)')
            db.conn = await asyncpg.connect(_dsn(db.name))  # for the context exit

    run(case())


def test_a_database_without_r27_gets_nothing(template):
    async def case():
        async with Db(template) as db:
            c = db.conn
            # Later v307 callers retire in reverse migration order.
            for rollback in (
                "v357_farm_commercial_records.down.sql",
                "v356_device_telemetry_batch.down.sql",
                "v346_device_owner_commands.down.sql",
                "v345_erp_owner_commands.down.sql",
                "v344_farm_ledger_commands.down.sql",
                "v342_ml_owner_commands.down.sql",
                V307_DOWN,
            ):
                await c.execute(_sql(rollback))
            before = await db.catalog_versions()
            db.notices.clear()
            await db.up()
            assert any("has no R27 installation (v307); nothing to do" in n for n in db.notices), (
                db.notices
            )
            assert await db.catalog_versions() == before
            assert await c.fetchval(
                "SELECT prosecdef FROM pg_proc WHERE proname = 'set_tenant_context'"
            )

    run(case())


def test_down_then_up(template):
    async def case():
        async with Db(template) as db:
            c = db.conn
            acl_query = (
                "SELECT 'class', c.oid::regclass::text,"
                " coalesce(c.relacl, acldefault(CASE WHEN c.relkind = 'S' THEN 's' ELSE 'r' END::\"char\", c.relowner))::text FROM pg_class c"
                " WHERE c.relnamespace = 'public'::regnamespace"
                " UNION ALL SELECT 'column', a.attrelid::regclass || '.' || a.attname, a.attacl::text"
                " FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid"
                " WHERE c.relnamespace = 'public'::regnamespace AND cardinality(a.attacl) > 0"
                " UNION ALL SELECT 'schema', nspname, coalesce(nspacl, acldefault('n', nspowner))::text FROM pg_namespace"
                " UNION ALL SELECT 'database', datname, coalesce(datacl, acldefault('d', datdba))::text"
                " FROM pg_database WHERE datname = current_database()"
                " UNION ALL SELECT 'policy', polname || '@' || polrelid::regclass, '' FROM pg_policy"
                " UNION ALL SELECT 'routine', oid::regprocedure::text,"
                " concat_ws(' ', coalesce(proacl, acldefault('f', proowner)), prosecdef, proconfig) FROM pg_proc"
                " WHERE pronamespace = 'public'::regnamespace"
                " ORDER BY 1, 2"
            )
            pristine = [tuple(r) for r in await c.fetch(acl_query)]
            await db.up(allow_install=True)
            installed = await db.footprint()
            await db.down()
            assert [tuple(r) for r in await c.fetch(acl_query)] == pristine
            await db.down()  # a second down is harmless
            await db.up(allow_install=True)
            assert await db.footprint() == installed
            await c.execute(_sql(V307))

    run(case())


def test_v310_sits_after_v307_before_v240_and_carries_no_login_or_secret():
    files = _manifest()
    assert (
        files.index(V307) < files.index(V310) < files.index("v240_converge_first_pass_schema.sql")
    )
    assert files[-1] == "v206_rls_final_hardening.sql"
    text = _sql(V310)
    code = re.sub(r"--[^\n]*", "", text)
    assert "PASSWORD" not in code.upper()
    assert not re.search(r"(?<!NO)LOGIN\b", code), "v310 creates no login"
    assert "current_database() NOT IN" not in code
    assert not re.search(r"WITH\s+CHECK\s*\(\s*true\s*\)", code, re.I)
    for call in re.findall(r"current_setting\(([^)]*)\)", code):
        assert call.replace(" ", "").endswith(",true"), call
    model, r45 = _v310_steps()
    assert len(model) == 15 and len(r45) == 34  # R34 model/apply.sql 5..19; every R45 step
    for name in R45_ON_R27:
        assert [s for s in r45 if name + "(" in s], name


def test_the_deploy_runners_take_the_v310_routines_back_after_their_broad_grants():
    revoke = "WHERE r.rolname IN ('sahool_r34_model_context_owner', 'sahool_r38_history_owner', 'sahool_r39_plan_owner')"
    for script, roles in (
        ("apply_in_compose.sh", ("app_role", "jobs_role")),
        ("bootstrap_postgres.sh", ("app_role",)),
    ):
        text = (MIGRATIONS / script).read_text(encoding="utf-8")
        for role in roles:
            grant = text.index(f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO :"{role}";')
            block = text[grant:].split("\nSQL\n", 1)[0]
            line = f"SELECT format('REVOKE EXECUTE ON FUNCTION %s FROM %I', p.oid::regprocedure, :'{role}')"
            assert block.count(line) >= 2 and revoke in block, (script, role)


def test_connect_missing_for_only_some_workers_is_a_deliberate_revoke(template):
    async def case():
        async with Db(template) as db:
            c = db.conn
            await db.up(allow_install=True)
            await c.execute(f'REVOKE CONNECT ON DATABASE "{db.name}" FROM sahool_r33_plugin_worker')
            acl = "SELECT datacl::text, xmin::text FROM pg_database WHERE datname = current_database()"
            before = await c.fetchrow(acl)
            db.notices.clear()
            await db.up()  # no raise for that alone
            assert await c.fetchrow(acl) == before  # and no grant
            warned = [n for n in db.notices if "taken as a deliberate revoke" in n]
            assert warned and "sahool_r33_plugin_worker" in warned[0], db.notices
            assert not [n for n in db.notices if "granted CONNECT" in n], db.notices
            await c.execute(f'GRANT CONNECT ON DATABASE "{db.name}" TO sahool_r33_plugin_worker')
            db.notices.clear()
            await db.up()
            assert not [n for n in db.notices if "deliberate revoke" in n], db.notices

    run(case())


def test_a_connect_grant_that_takes_no_effect_raises(template):
    """Run by a role that may not grant CONNECT on a copied database: no "granted" line, and
    verify's "CONNECT missing" raises."""

    async def case():
        async with Db(template) as db:
            await db.up(allow_install=True)
            await db.conn.close()
            copy = f"v310_copy_{uuid.uuid4().hex[:10]}"
            runner = f"v310_runner_{uuid.uuid4().hex[:8]}"
            await _admin(f'CREATE DATABASE "{copy}" TEMPLATE "{db.name}"')
            await _admin(f'CREATE ROLE "{runner}" NOLOGIN')
            try:
                conn = await asyncpg.connect(_dsn(copy))
                notices: list[str] = []
                conn.add_log_listener(lambda _c, msg, sink=notices: sink.append(msg.message))
                try:
                    await conn.execute(f'SET ROLE "{runner}"')
                    with pytest.raises(
                        asyncpg.RaiseError,
                        match=r"CONNECT missing on this database: sahool_r33_actuator_worker",
                    ):
                        await conn.execute(_sql(V310))
                    assert any(f"database {copy}=verify" in n for n in notices), notices
                    assert not [n for n in notices if "granted CONNECT" in n], notices
                finally:
                    await conn.close()
            finally:
                await _admin(f'DROP DATABASE IF EXISTS "{copy}" WITH (FORCE)')
                await _admin(f'DROP ROLE IF EXISTS "{runner}"')
            db.conn = await asyncpg.connect(_dsn(db.name))  # for the context exit

    run(case())


def test_v307_checks_the_owner_of_an_r45_routine_on_its_own(template):
    """An owner swap with the original ACL written back into pg_proc.proacl by a superuser: only
    v307's proowner check can see it."""
    ingest = "public.r39_ingest(uuid,text,text,numeric,text,timestamptz,boolean)"

    async def case():
        async with Db(template) as db:
            c = db.conn
            await db.up(allow_install=True)
            acl = await c.fetchval(
                f"SELECT proacl::text FROM pg_proc WHERE oid = '{ingest}'::regprocedure"
            )
            await c.execute(f"ALTER FUNCTION {ingest} OWNER TO sahool_r27_owner_platform")
            await c.execute(
                f"UPDATE pg_proc SET proacl = $1::text::aclitem[] WHERE oid = '{ingest}'::regprocedure",
                acl,
            )
            assert (
                await c.fetchval(
                    f"SELECT proacl::text FROM pg_proc WHERE oid = '{ingest}'::regprocedure"
                )
                == acl
            )
            await db.must_raise(V307, r"routines: differs public\.r39_ingest\(")

    run(case())


def test_a_grantable_connect_for_a_worker_raises(template):
    async def case():
        async with Db(template) as db:
            c = db.conn
            await db.up(allow_install=True)
            await c.execute(
                f'GRANT CONNECT ON DATABASE "{db.name}" TO sahool_r34_model_worker WITH GRANT OPTION'
            )
            await db.must_raise(
                V310, r"CONNECT on this database is grantable for: sahool_r34_model_worker"
            )

    run(case())
