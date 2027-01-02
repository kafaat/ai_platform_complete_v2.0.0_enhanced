"""v307 (R27 owner-write, lock and lease routines) on a live PostgreSQL.

v307 turns the R27 install script, applied by hand to staging on 2026-12-16, into a manifest
migration. Each case copies a template built from ``migrations/MANIFEST.txt`` without v307 and
applies v307 with asyncpg (no psql meta-commands, like the other runners here). Proven:

* a fresh apply leaves exactly what staging has: 13 NOLOGIN roles, 51 SECURITY DEFINER
  routines with a pinned search_path (SQL, except the two imagery writers the owner replaced
  with plpgsql in R31), each executable by its owner and one caller only, 10 lease-owner
  policies, the table/column/sequence/schema grants and the lease owners' default privileges.
  The whole footprint is compared with the one measured after running install27.sql and then
  apply_imagery31.sql themselves on the same schema;
* a database that still has the install27 body of an imagery writer gets the R31 body (same
  oid, owner and grants); any other body is drift and raises;
* the R31 imagery writers raise P0002 when the field has no visible row and write when it has
  one, the value 0 included;
* a second apply on the same database rewrites no catalog row (the staging case);
* a login identity made a member of a caller role (staging has three since R29) is accepted;
  a member of an owner role is drift and raises;
* a second database in the same cluster installs while the roles already exist;
* the default privileges of the role running migrations are unchanged: a function it creates
  afterwards is still executable by PUBLIC;
* roles holding the broad runtime grants (the shape of sahool_app/sahool_jobs, and the real
  roles when the cluster has them) keep exactly their privileges and gain no R27 routine;
* partial or drifted states raise instead of being repaired, and roll back;
* down removes the R27 objects of one database (the roles are kept while another database
  still uses them, dropped otherwise), and up installs them again.

The server is ``TEST_DATABASE_ADMIN_URL`` or ``TEST_DATABASE_URL`` (a superuser: it creates
databases and roles). ``R27_OWNER_FUNCTIONS_CERTIFICATION_REQUIRED=1`` turns a missing database
into a failure; without it every case is a declared skip that says why.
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
_REQUIRED = os.getenv("R27_OWNER_FUNCTIONS_CERTIFICATION_REQUIRED") == "1"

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
DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
ROLES = (
    "sahool_r27_owner_platform",
    "sahool_r27_owner_devices",
    "sahool_r27_owner_imagery",
    "sahool_r27_call_auth",
    "sahool_r27_call_field",
    "sahool_r27_call_actuator",
    "sahool_r27_call_platform",
    "sahool_r27_model_lease_owner",
    "sahool_r27_model_lease_caller",
    "sahool_r27_actuator_lease_owner",
    "sahool_r27_actuator_lease_caller",
    "sahool_r27_plugin_lease_owner",
    "sahool_r27_plugin_lease_caller",
)
CALLERS_OF = {
    "sahool_r27_owner_platform": {
        "sahool_r27_call_auth",
        "sahool_r27_call_field",
        "sahool_r27_call_actuator",
    },
    "sahool_r27_owner_devices": {"sahool_r27_call_platform"},
    "sahool_r27_owner_imagery": {"sahool_r27_call_platform"},
    "sahool_r27_model_lease_owner": {"sahool_r27_model_lease_caller"},
    "sahool_r27_actuator_lease_owner": {"sahool_r27_actuator_lease_caller"},
    "sahool_r27_plugin_lease_owner": {"sahool_r27_plugin_lease_caller"},
}
ROUTINES_PER_OWNER = {
    "sahool_r27_owner_platform": 26,
    "sahool_r27_owner_devices": 5,
    "sahool_r27_owner_imagery": 5,
    "sahool_r27_model_lease_owner": 6,
    "sahool_r27_actuator_lease_owner": 3,
    "sahool_r27_plugin_lease_owner": 6,
}
R27_OWNED = "p.proowner IN (SELECT oid FROM pg_roles WHERE left(rolname, 11) = 'sahool_r27_')"

# Everything in one database that belongs to or names an R27 role, one line per fact, sorted.
# Independent of who owns the tables: a grantor is reported as "is the object's owner".
FOOTPRINT_SQL = r"""
WITH r AS (SELECT oid, rolname FROM pg_roles WHERE left(rolname, 11) = 'sahool_r27_')
SELECT line FROM (
  SELECT 'role ' || rolname || ' ' || concat_ws(',', rolsuper, rolinherit, rolcreaterole, rolcreatedb,
         rolcanlogin, rolreplication, rolbypassrls, rolconnlimit, rolvaliduntil, rolconfig) AS line
    FROM pg_roles WHERE oid IN (SELECT oid FROM r)
  UNION ALL
  -- Memberships are cluster-wide. A login identity as a member of a caller role is not v307's
  -- (v310 or a deploy grants it, possibly from another database of the cluster) and is left out.
  SELECT 'member ' || roleid::regrole || ' ' || member::regrole FROM pg_auth_members
   WHERE member IN (SELECT oid FROM r)
      OR (roleid IN (SELECT oid FROM r)
          AND NOT roleid::regrole::text ~ '^sahool_r27_(call_[a-z]+|[a-z]+_lease_caller)$')
  UNION ALL
  SELECT 'routine ' || concat_ws(' | ', p.oid::regprocedure, p.proowner::regrole, p.prosecdef, p.proconfig,
         md5(p.prosrc), p.prorettype::regtype, p.proretset, p.provolatile, p.proisstrict, p.proleakproof,
         p.prokind, l.lanname, p.proargnames, p.proargmodes, p.proallargtypes::regtype[], p.proacl,
         p.pronargdefaults, p.proparallel, p.procost, p.prorows)
    FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang
   WHERE p.proowner IN (SELECT oid FROM r)
      OR EXISTS (SELECT FROM aclexplode(p.proacl) a WHERE a.grantee IN (SELECT oid FROM r))
  UNION ALL
  SELECT 'schema ' || n.nspname || ' ' || a.grantee::regrole || ' ' || a.privilege_type || ' '
         || a.is_grantable || ' ' || (a.grantor = n.nspowner)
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
  SELECT 'default_acl ' || concat_ws(' | ', defaclrole::regrole, defaclnamespace, defaclobjtype, defaclacl)
    FROM pg_default_acl WHERE defaclrole IN (SELECT oid FROM r)
       OR EXISTS (SELECT FROM aclexplode(defaclacl) a WHERE a.grantee IN (SELECT oid FROM r))
  UNION ALL
  SELECT 'shdepend ' || classid::regclass || ' ' || deptype::text || ' ' || count(*)
    FROM pg_shdepend
   WHERE refclassid = 'pg_authid'::regclass AND refobjid IN (SELECT oid FROM r)
     AND dbid IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))
   GROUP BY classid, deptype
) f ORDER BY line
"""
# FOOTPRINT_SQL measured after install27.sql
# (sha256 dd5b8110c9f877cdf2cd6162eb29c72545c4a56b68ddf9674c14da7d28da30a0) and then
# apply_imagery31.sql (sha256 e79cd865f0fef1008bce79d45f61add44d0fba8f384d1ee2772da93c766ddefc)
# ran on their own on a database built from this MANIFEST without v307, in a cluster with no
# R27 role (PostgreSQL 16): the state of staging. install27.sql alone gave
# (203, "ccd2525b05d1298f5f0106d06870d1d7d776ead7ceafef3f2ecda7a11689e057"); R31 changes only
# the language and body of the two imagery writers.
STAGING_FOOTPRINT = (203, "3fd960dce6756413141aa37c18631870a5bf74be8d39b8f60021dc88d0b956bf")
R31_PLPGSQL = {
    "write_imagery_automation_fields_vegetation",
    "write_imagery_automation_fields_moisture",
}
# The install27 body of the vegetation writer, as staging had it before R31.
VEGETATION_INSTALL27 = (
    "CREATE OR REPLACE FUNCTION public.write_imagery_automation_fields_vegetation(text, float8, date)\n"
    "RETURNS void LANGUAGE sql SECURITY DEFINER\n"
    "SET search_path = pg_catalog, public, pg_temp AS $body$\n"
    "UPDATE imagery_automation_fields SET last_ndvi_mean = $2, last_ndvi_date = $3::date"
    " WHERE field_id = $1;\n"
    "$body$"
)


def _manifest() -> list[str]:
    lines = (MIGRATIONS / "MANIFEST.txt").read_text(encoding="utf-8").splitlines()
    return [s for s in (line.strip() for line in lines) if s and not s.startswith("#")]


def _sql(name: str) -> str:
    return (MIGRATIONS / name).read_text(encoding="utf-8")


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
        message = f"v307 live proof has no database: {_WHY}"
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
    """A database holding the manifest without v307; each case copies it."""
    if _WHY:
        yield None
        return
    name = f"r27_tpl_{uuid.uuid4().hex[:10]}"
    roles_before = run(
        _admin("SELECT count(*) FROM pg_roles WHERE left(rolname, 11) = 'sahool_r27_'")
    )

    async def build():
        await _admin(f'CREATE DATABASE "{name}"')
        conn = await asyncpg.connect(_dsn(name))
        try:
            for file in _manifest():
                # These later grants depend on v307. This template tests v307 removal too.
                if file not in (
                    V307,
                    "v342_ml_owner_commands.sql",
                    "v344_farm_ledger_commands.sql",
                    "v345_erp_owner_commands.sql",
                    "v346_device_owner_commands.sql",
                    "v356_device_telemetry_batch.sql",
                    "v357_farm_commercial_records.sql",
                ):
                    await conn.execute(_sql(file))
            assert (
                await conn.fetchval("SELECT to_regprocedure('public.lease_reclaim_runs()')") is None
            )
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
                for role in reversed(ROLES):
                    await conn.execute(f'DROP ROLE IF EXISTS "{role}"')
            finally:
                await conn.close()

        run(drop_roles())


class Db:
    """A throwaway copy of the template, with a superuser connection that records notices."""

    def __init__(self, template_name: str):
        self.name = f"r27_case_{uuid.uuid4().hex[:10]}"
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

    async def up(self) -> None:
        await self.conn.execute(_sql(V307))

    async def down(self) -> None:
        await self.conn.execute(_sql(V307_DOWN))

    async def up_must_raise(self, pattern: str) -> None:
        with pytest.raises(asyncpg.RaiseError, match=pattern):
            await self.up()
        await self.conn.execute("ROLLBACK")  # the failed file leaves its transaction aborted

    async def footprint(self) -> list[str]:
        await self.conn.execute("SET search_path = pg_catalog, pg_temp")
        try:
            return [r["line"] for r in await self.conn.fetch(FOOTPRINT_SQL)]
        finally:
            await self.conn.execute("RESET search_path")

    async def catalog_versions(self) -> list[tuple]:
        """xmin of every catalog row v307 could write: unchanged means nothing was rewritten."""
        rows = await self.conn.fetch(
            f"""
            SELECT 'proc', p.oid::regprocedure::text, p.xmin::text FROM pg_proc p WHERE {R27_OWNED}
            UNION ALL SELECT 'policy', pol.polname || '@' || pol.polrelid::regclass, pol.xmin::text
              FROM pg_policy pol
            UNION ALL SELECT 'class', c.oid::regclass::text, c.xmin::text FROM pg_class c
             WHERE c.relnamespace = 'public'::regnamespace
            UNION ALL SELECT 'attribute', a.attrelid::regclass || '.' || a.attname, a.xmin::text
              FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
             WHERE c.relnamespace = 'public'::regnamespace AND a.attacl IS NOT NULL
            UNION ALL SELECT 'namespace', n.nspname, n.xmin::text FROM pg_namespace n
            UNION ALL SELECT 'default_acl', d.defaclrole::regrole::text || d.defaclobjtype::text, d.xmin::text
              FROM pg_default_acl d
            UNION ALL SELECT 'role', r.rolname, r.xmin::text FROM pg_authid r
             WHERE left(r.rolname, 11) = 'sahool_r27_'
            ORDER BY 1, 2
            """
        )
        return [tuple(r) for r in rows]

    async def privileges_of(self, role: str) -> list[tuple]:
        """Every table, column, sequence, routine and schema privilege ``role`` holds here."""
        rows = await self.conn.fetch(
            """
            SELECT 'table', c.oid::regclass::text, p
              FROM pg_class c, unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE',
                                            'REFERENCES','TRIGGER']) p
             WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p','v','m','f')
               AND has_table_privilege($1, c.oid, p)
            UNION ALL
            SELECT 'column', c.oid::regclass || '.' || a.attname, p
              FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0
                   AND NOT a.attisdropped,
                   unnest(ARRAY['SELECT','INSERT','UPDATE','REFERENCES']) p
             WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p')
               AND has_column_privilege($1, c.oid, a.attnum, p)
            UNION ALL
            SELECT 'sequence', c.oid::regclass::text, p
              FROM pg_class c, unnest(ARRAY['USAGE','SELECT','UPDATE']) p
             WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'S'
               AND has_sequence_privilege($1, c.oid, p)
            UNION ALL
            SELECT 'routine', p.oid::regprocedure::text, 'EXECUTE' FROM pg_proc p
             WHERE p.pronamespace = 'public'::regnamespace
               AND has_function_privilege($1, p.oid, 'EXECUTE')
            UNION ALL
            SELECT 'schema', 'public', p FROM unnest(ARRAY['USAGE','CREATE']) p
             WHERE has_schema_privilege($1, 'public', p)
            ORDER BY 1, 2, 3
            """,
            role,
        )
        return [tuple(r) for r in rows]


def _digest(lines: list[str]) -> tuple[int, str]:
    return len(lines), hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def test_fresh_apply_leaves_exactly_the_staging_footprint(template):
    async def case():
        async with Db(template) as db:
            await db.up()
            c = db.conn
            roles = await c.fetch(
                "SELECT rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin,"
                " rolreplication, rolbypassrls, rolconnlimit, rolvaliduntil, rolconfig"
                " FROM pg_roles WHERE left(rolname, 11) = 'sahool_r27_' ORDER BY rolname"
            )
            assert [r["rolname"] for r in roles] == sorted(ROLES)
            for r in roles:
                assert tuple(r)[1:] == (False,) * 7 + (-1, None, None), r

            routines = await c.fetch(
                f"""
                SELECT p.oid::regprocedure::text AS sig, p.proname, p.proowner::regrole::text AS owner,
                       p.prosecdef, p.proconfig, l.lanname,
                       ARRAY(SELECT a.grantee::regrole::text FROM aclexplode(p.proacl) a
                              WHERE a.grantee <> p.proowner) AS callers,
                       EXISTS (SELECT FROM aclexplode(p.proacl) a
                                WHERE a.grantee = p.proowner AND a.privilege_type = 'EXECUTE') AS owner_exec,
                       EXISTS (SELECT FROM aclexplode(p.proacl) a WHERE a.is_grantable) AS grantable,
                       EXISTS (SELECT FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                                WHERE a.grantee = 0) AS public_exec
                  FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang WHERE {R27_OWNED}
                """
            )
            assert len(routines) == 51
            per_owner: dict[str, int] = {}
            for r in routines:
                per_owner[r["owner"]] = per_owner.get(r["owner"], 0) + 1
                language = "plpgsql" if r["proname"] in R31_PLPGSQL else "sql"
                assert r["prosecdef"] and r["lanname"] == language, r
                path = (
                    "pg_catalog, pg_temp"
                    if r["proname"].startswith("lease_")
                    else ("pg_catalog, public, pg_temp")
                )
                assert r["proconfig"] == [f"search_path={path}"], r
                assert r["owner_exec"] and not r["public_exec"] and not r["grantable"], r
                assert len(r["callers"]) == 1 and r["callers"][0] in CALLERS_OF[r["owner"]], r
            assert per_owner == ROUTINES_PER_OWNER

            policies = await c.fetch(
                "SELECT tablename, policyname, cmd, roles, qual, with_check FROM pg_policies"
                " WHERE policyname LIKE 'sahool\\_r27\\_%' ORDER BY 1, 2"
            )
            assert len(policies) == 10
            for p in policies:
                assert p["roles"] == [p["policyname"].rsplit("_", 1)[0]], p
                assert (p["cmd"], p["qual"], p["with_check"]) in {
                    ("SELECT", "true", None),
                    ("UPDATE", "true", "true"),
                }, p

            lines = await db.footprint()
            assert _digest(lines) == STAGING_FOOTPRINT, (
                "v307 differs from what install27.sql and R31 leave:\n" + "\n".join(lines)
            )

    run(case())


def test_an_install27_imagery_body_is_replaced_with_r31_and_any_other_body_raises(template):
    """Staging before R31: the same routine (oid, owner, grants), the R31 body."""

    async def case():
        async with Db(template) as db:
            await db.up()
            c = db.conn
            sig = "public.write_imagery_automation_fields_vegetation(text, float8, date)"
            oid = await c.fetchval("SELECT $1::regprocedure::oid", sig)
            footprint = await db.footprint()
            await c.execute(VEGETATION_INSTALL27)
            assert (
                await c.fetchval(
                    "SELECT l.lanname FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang"
                    " WHERE p.oid = $1",
                    oid,
                )
                == "sql"
            )
            db.notices.clear()
            await db.up()
            assert any("replaced with the R31 body" in n for n in db.notices), db.notices
            assert await c.fetchval("SELECT $1::regprocedure::oid", sig) == oid
            assert await db.footprint() == footprint
            db.notices.clear()
            await db.up()
            assert not any("replaced" in n for n in db.notices), db.notices

            # A body that is neither install27's nor R31's is not replaced: it is drift.
            await c.execute(
                VEGETATION_INSTALL27.replace("last_ndvi_mean = $2", "last_ndvi_mean = $2 + 0")
            )
            await db.up_must_raise(
                r"routines: differs public\.write_imagery_automation_fields_vegetation"
            )

    run(case())


def test_r31_imagery_writers_raise_p0002_without_a_visible_row_and_write_zero(template):
    """Called as their caller role, under the table's forced row-level security."""

    async def case():
        async with Db(template) as db:
            await db.up()
            c = db.conn
            tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
            await c.execute(
                "INSERT INTO imagery_automation_fields"
                " (field_id, tenant_id, bbox_west, bbox_south, bbox_east, bbox_north,"
                "  last_ndvi_mean, last_ndmi_mean, last_msi_mean)"
                " VALUES ('r31-mine', $1::uuid, 0, 0, 1, 1, 0.5, 0.5, 0.5),"
                "        ('r31-other', $2::uuid, 0, 0, 1, 1, 0.5, 0.5, 0.5)",
                tenant,
                other,
            )
            async with c.transaction():
                await c.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                await c.execute("SET LOCAL ROLE sahool_r27_call_platform")
                for field in ("r31-missing", "r31-other"):  # absent, and another tenant's
                    with pytest.raises(asyncpg.PostgresError) as caught:
                        async with c.transaction():
                            await c.execute(
                                "SELECT public.write_imagery_automation_fields_vegetation"
                                "($1, 0, DATE '2026-12-16')",
                                field,
                            )
                    assert caught.value.sqlstate == "P0002", caught.value
                    assert "imagery target unavailable" in str(caught.value)
                    with pytest.raises(asyncpg.PostgresError) as caught:
                        async with c.transaction():
                            await c.execute(
                                "SELECT public.write_imagery_automation_fields_moisture"
                                "($1, 0, DATE '2026-12-16', 0, DATE '2026-12-16')",
                                field,
                            )
                    assert caught.value.sqlstate == "P0002", caught.value
                await c.execute(
                    "SELECT public.write_imagery_automation_fields_vegetation"
                    "('r31-mine', 0, DATE '2026-12-16')"
                )
                await c.execute(
                    "SELECT public.write_imagery_automation_fields_moisture"
                    "('r31-mine', 0, DATE '2026-12-15', 0, DATE '2026-12-14')"
                )
            rows = {
                r["field_id"]: tuple(r)[1:]
                for r in await c.fetch(
                    "SELECT field_id, last_ndvi_mean, last_ndvi_date::text, last_ndmi_mean,"
                    " last_ndmi_date::text, last_msi_mean, last_msi_date::text"
                    " FROM imagery_automation_fields WHERE field_id LIKE 'r31-%'"
                )
            }
            assert rows == {
                "r31-mine": (0.0, "2026-12-16", 0.0, "2026-12-15", 0.0, "2026-12-14"),
                "r31-other": (0.5, None, 0.5, None, 0.5, None),
            }

    run(case())


def test_second_apply_changes_nothing(template):
    """The staging case: every R27 object is already there."""

    async def case():
        async with Db(template) as db:
            await db.up()
            before = await db.catalog_versions()
            footprint = await db.footprint()
            db.notices.clear()
            await db.up()
            assert await db.catalog_versions() == before
            assert await db.footprint() == footprint
            assert any(f"database {db.name}=verify" in n for n in db.notices), db.notices

    run(case())


def test_caller_members_are_accepted_and_owner_members_are_drift(template):
    """Staging gives login identities caller roles (R29); v307 neither owns nor touches them."""

    async def case():
        async with Db(template) as db:
            c = db.conn
            await db.up()
            tag = uuid.uuid4().hex[:8]
            logins = [f"r27_login_auth_{tag}", f"r27_login_worker_{tag}"]
            await c.execute(
                f'CREATE ROLE "{logins[0]}" LOGIN; CREATE ROLE "{logins[1]}" LOGIN;'
                f'GRANT CONNECT ON DATABASE "{db.name}" TO "{logins[0]}", "{logins[1]}";'
                f'GRANT sahool_r27_call_auth TO "{logins[0]}";'
                f'GRANT sahool_r27_model_lease_caller TO "{logins[1]}";'
            )
            try:
                members = await c.fetch(
                    "SELECT roleid::regrole::text, member::regrole::text FROM pg_auth_members"
                    " WHERE member::regrole::text = ANY($1::text[]) ORDER BY 1",
                    logins,
                )
                before = await db.catalog_versions()
                await db.up()
                assert await db.catalog_versions() == before
                assert (
                    await c.fetch(
                        "SELECT roleid::regrole::text, member::regrole::text FROM pg_auth_members"
                        " WHERE member::regrole::text = ANY($1::text[]) ORDER BY 1",
                        logins,
                    )
                    == members
                )
                # A second database of the same cluster still installs.
                async with Db(template) as other:
                    await other.up()
                    assert any("=install" in n for n in other.notices), other.notices

                await c.execute(f'GRANT sahool_r27_owner_platform TO "{logins[0]}"')
                await db.up_must_raise(
                    rf"role memberships: sahool_r27_owner_platform granted to {logins[0]}"
                )
                await c.execute(f'REVOKE sahool_r27_owner_platform FROM "{logins[0]}"')
                await c.execute(f'GRANT "{logins[1]}" TO sahool_r27_call_field')
                await db.up_must_raise(
                    rf"role memberships: {logins[1]} granted to sahool_r27_call_field"
                )
                await c.execute(f'REVOKE "{logins[1]}" FROM sahool_r27_call_field')
                await db.up()
            finally:
                await c.execute("ROLLBACK")  # harmless when no transaction is open
                for login in logins:
                    await c.execute(f'DROP OWNED BY "{login}"; DROP ROLE "{login}"')

    run(case())


def test_second_database_in_the_cluster_installs_with_existing_roles(template):
    async def case():
        async with Db(template) as first, Db(template) as second:
            await first.up()
            second.notices.clear()
            await second.up()
            assert any(
                f"roles=reuse database {second.name}=install" in n for n in second.notices
            ), second.notices
            assert await second.footprint() == await first.footprint()

    run(case())


def test_migration_role_default_privileges_are_unchanged(template):
    async def case():
        async with Db(template) as db:
            c = db.conn
            query = (
                "SELECT defaclrole::regrole::text, defaclnamespace, defaclobjtype::text,"
                " defaclacl::text FROM pg_default_acl WHERE defaclrole NOT IN"
                " (SELECT oid FROM pg_roles WHERE left(rolname, 11) = 'sahool_r27_') ORDER BY 1, 2, 3"
            )
            before = [tuple(r) for r in await c.fetch(query)]
            await db.up()
            assert [tuple(r) for r in await c.fetch(query)] == before
            lease_defaults = await c.fetch(
                "SELECT defaclrole::regrole::text AS own, defaclacl::text AS acl FROM pg_default_acl"
                " WHERE defaclrole IN (SELECT oid FROM pg_roles WHERE left(rolname, 11) = 'sahool_r27_')"
            )
            owners = (
                "sahool_r27_model_lease_owner",
                "sahool_r27_actuator_lease_owner",
                "sahool_r27_plugin_lease_owner",
            )
            assert {(r["own"], r["acl"]) for r in lease_defaults} == {
                (o, "{" + o + "=X/" + o + "}") for o in owners
            }
            await c.execute(
                "CREATE FUNCTION public.r27_after_v307_probe() RETURNS int LANGUAGE sql AS 'SELECT 1'"
            )
            assert await c.fetchval(
                "SELECT has_function_privilege('public', 'public.r27_after_v307_probe()', 'EXECUTE')"
            ), (
                "v307 changed the migration role's default privileges: new functions lost PUBLIC EXECUTE"
            )

    run(case())


def test_runtime_roles_keep_their_privileges_and_gain_no_r27_routine(template):
    async def case():
        async with Db(template) as db:
            c = db.conn
            tag = uuid.uuid4().hex[:8]
            stand_ins = [f"r27_app_{tag}", f"r27_jobs_{tag}"]
            for role in stand_ins:
                await c.execute(
                    f'CREATE ROLE "{role}" NOLOGIN;'
                    f'GRANT USAGE ON SCHEMA public TO "{role}";'
                    f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}";'
                    f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
                    f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{role}";'
                )
            real = [
                r["rolname"]
                for r in await c.fetch(
                    "SELECT rolname FROM pg_roles WHERE rolname IN ('sahool_app', 'sahool_jobs')"
                )
            ]
            try:
                watched = stand_ins + real
                before = {role: await db.privileges_of(role) for role in watched}
                await db.up()
                for role in watched:
                    assert await db.privileges_of(role) == before[role], role
                    assert not await c.fetchval(
                        "SELECT count(*) FROM pg_proc p WHERE has_function_privilege($1, p.oid, 'EXECUTE')"
                        f" AND {R27_OWNED}",
                        role,
                    ), role
            finally:
                await c.execute("ROLLBACK")  # harmless when no transaction is open
                for role in stand_ins:
                    await c.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')

    run(case())


def test_partial_or_drifted_states_raise_and_roll_back(template):
    async def case():
        async with Db(template) as db:
            c = db.conn
            await db.up()
            footprint = await db.footprint()

            await c.execute("DROP FUNCTION public.lease_reclaim_runs()")
            await db.up_must_raise(r"partial or differ.*missing public\.lease_reclaim_runs\(\)")
            assert await c.fetchval("SELECT to_regprocedure('public.lease_reclaim_runs()')") is None
            await db.down()
            await db.up()
            assert await db.footprint() == footprint

            role = f"r27_drift_{uuid.uuid4().hex[:8]}"
            await c.execute(f'CREATE ROLE "{role}" NOLOGIN')
            try:
                await c.execute(
                    f'GRANT EXECUTE ON FUNCTION public.lock_invitation(text) TO "{role}"'
                )
                await db.up_must_raise(r"differs public\.lock_invitation\(text\)")
            finally:
                await c.execute("ROLLBACK")  # harmless when no transaction is open
                await c.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')

            await c.execute("REVOKE UPDATE ON public.users FROM sahool_r27_owner_platform")
            await db.up_must_raise(r"missing users sahool_r27_owner_platform UPDATE")
            await c.execute("GRANT UPDATE ON public.users TO sahool_r27_owner_platform")

            await c.execute(
                "DROP POLICY sahool_r27_plugin_lease_owner_read ON public.marketplace_plugin_runtime_events"
            )
            await db.up_must_raise(r"policies: missing marketplace_plugin_runtime_events")
            await c.execute(
                "CREATE POLICY sahool_r27_plugin_lease_owner_read ON public.marketplace_plugin_runtime_events"
                " FOR SELECT TO sahool_r27_plugin_lease_owner USING (true)"
            )

            extra = f"sahool_r27_extra_{uuid.uuid4().hex[:6]}"
            await c.execute(f'CREATE ROLE "{extra}" NOLOGIN')
            try:
                await db.up_must_raise("unexpected sahool_r27_ roles")
            finally:
                await c.execute("ROLLBACK")  # harmless when no transaction is open
                await c.execute(f'DROP ROLE "{extra}"')
            assert await db.footprint() == footprint
            await db.up()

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
                " UNION ALL SELECT 'schema', nspname,"
                " coalesce(nspacl, acldefault('n', nspowner))::text FROM pg_namespace"
                " UNION ALL SELECT 'policy', polname || '@' || polrelid::regclass, '' FROM pg_policy"
                " UNION ALL SELECT 'routine', oid::regprocedure::text,"
                " coalesce(proacl, acldefault('f', proowner))::text FROM pg_proc"
                " WHERE pronamespace = 'public'::regnamespace"
                " UNION ALL SELECT 'default', defaclrole::regrole::text, defaclacl::text FROM pg_default_acl"
                " ORDER BY 1, 2"
            )
            pristine = [tuple(r) for r in await c.fetch(acl_query)]
            await db.up()
            installed = await db.footprint()
            still_used = await c.fetchval(
                "SELECT count(*) FROM pg_shdepend d JOIN pg_roles r ON r.oid = d.refobjid"
                " WHERE left(r.rolname, 11) = 'sahool_r27_' AND d.refclassid = 'pg_authid'::regclass"
                " AND d.dbid <> (SELECT oid FROM pg_database WHERE datname = current_database())"
            ) + await c.fetchval(
                "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid IN (m.roleid, m.member)"
                " WHERE left(r.rolname, 11) = 'sahool_r27_'"
            )
            db.notices.clear()
            await db.down()
            assert [tuple(r) for r in await c.fetch(acl_query)] == pristine
            roles_left = await c.fetchval(
                "SELECT count(*) FROM pg_roles WHERE left(rolname, 11) = 'sahool_r27_'"
            )
            if still_used:
                # Another database (in CI: the shared migrated one) still uses the roles.
                assert roles_left == 13
                assert any("the 13 roles are kept, still used by" in n for n in db.notices), (
                    db.notices
                )
            else:
                assert roles_left == 0
                assert any("the 13 roles dropped" in n for n in db.notices), db.notices

            await db.down()  # a second down is harmless
            await db.up()
            assert await db.footprint() == installed

    run(case())


def test_v307_sits_before_v240_and_scopes_default_privileges_to_lease_owners():
    files = _manifest()
    assert files.index(V307) < files.index("v240_converge_first_pass_schema.sql")
    assert files[-1] == "v206_rls_final_hardening.sql"
    text = re.sub(r"--[^\n]*", "", _sql(V307))
    statements = re.findall(r"ALTER DEFAULT PRIVILEGES[^;]*;", text)
    assert len(statements) == 3 and all(
        re.fullmatch(
            r"ALTER DEFAULT PRIVILEGES FOR ROLE sahool_r27_(model|actuator|plugin)_lease_owner "
            r"REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;",
            s,
        )
        for s in statements
    ), statements
    assert "current_database() NOT IN" not in text


def test_the_deploy_runners_take_the_r27_routines_back_after_their_broad_grants():
    """apply_in_compose.sh and bootstrap_postgres.sh GRANT EXECUTE ON ALL FUNCTIONS to the runtime
    roles after the migrations; without the revoke sahool_app and sahool_jobs would hold all 51
    routines after one deploy, and v307 would refuse the next one as drift."""
    revoke = "WHERE left(r.rolname, 11) = 'sahool_r27_'"
    for script, roles in (
        ("apply_in_compose.sh", ("app_role", "jobs_role")),
        ("bootstrap_postgres.sh", ("app_role",)),
    ):
        text = (MIGRATIONS / script).read_text(encoding="utf-8")
        for role in roles:
            grant = text.index(f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO :"{role}";')
            block = text[grant:].split("\nSQL\n", 1)[0]
            assert (
                f"REVOKE EXECUTE ON FUNCTION %s FROM %I', p.oid::regprocedure, :'{role}')" in block
            )
            assert revoke in block, (script, role)
