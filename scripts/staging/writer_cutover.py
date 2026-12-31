"""Opt-in transactional PostgreSQL cutover for the embedded command inventory.

Run with --check as each actual login first and after provisioning. --install is an
explicit operator action for a private database with pre-provisioned dedicated logins.
Only the checked-in SQL templates are installed. No SQL is supplied by an API client.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.owner_calls import routine  # noqa: E402

SCHEMA = "sahool_owner_calls"
# The lease login can claim queues without knowing a tenant. No HTTP login can.
LOGINS = {
    "sahool-platform": "sahool_platform",
    "platform-lease": "sahool_platform_lease",
    "raster-service": "sahool_raster_api",
    "auth": "sahool_auth_api",
    "actuator-service": "sahool_actuator_api",
    "weather-signal-engine": "sahool_weather_signal_api",
}
QUEUE = {
    "marketplace_plugin_execution_runs",
    "model_promotion_history_runtime",
    "model_rollback_history_runtime",
}
MANIFEST = ROOT / "migrations/helpers/owner_calls_v7.json"
CATALOG = ROOT / "docs/architecture/embedded_writer_commands.json"
SEARCH_PATH = "pg_catalog, public, pg_temp"


def records():
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    meta = {r["table"]: r for r in catalog["records"]}
    doc = json.loads(MANIFEST.read_text(encoding="utf-8"))
    rows = doc["operations"]
    # Pending review metadata is deliberately not an installable operation.
    # Promotion requires separate ACL/catalog approval, not a profile switch.
    pending = doc.get("pending_energy_operations", {}).get("operations", {})
    if set(rows) & set(pending):
        raise ValueError("pending_owner_operation_not_installable")
    if len(meta) != 33 or len(rows) != 127 or doc["version"] != 1:
        raise ValueError("incomplete_owner_catalog")
    if set(meta) != {v["table"] for v in rows.values()}:
        raise ValueError("incomplete_table_coverage")
    for name, v in rows.items():
        sql, table = v["sql"], v["table"]
        if (
            routine(v.get("binding", sql)) != name
            or "$fixed$" in sql
            or not re.search(r"\b" + table + r"\b", sql)
        ):
            raise ValueError("unreviewed_binding")
        if v["scope"] not in ("regular", "lease", "dual"):
            raise ValueError("invalid_owner_scope")
        if (
            v["scope"] == "lease"
            and table not in QUEUE
            or v["scope"] == "dual"
            and table != "model_serving_aliases_runtime"
        ):
            raise ValueError("invalid_worker_scope")
        source = meta[table]
        group = ("lease" if v["scope"] == "lease" else source["runtime"]) + "_" + source["owner"]
        v["definer"] = "s7_" + group.replace("-", "_")
        if not re.fullmatch("[a-z_0-9]{1,63}", v["definer"]):
            raise ValueError("bad_owner_identifier")
        v["service"] = source["runtime"]
    return rows


def allowed(op, runtime):
    if runtime == "platform-lease":
        return op["scope"] in ("lease", "dual")
    return op["service"] == runtime and op["scope"] != "lease"


def identity(name, op):
    return f"{SCHEMA}.{name}(" + ",".join(op["arguments"]) + ")"


def definition(op):
    """A single fixed SQL command. Keep row shapes and PostgreSQL command tags."""
    sql = op["sql"].strip().rstrip(";")
    if op["returns"]:
        columns = ", ".join('"' + n.replace('"', '""') + '" ' + t for n, t in op["returns"])
        return "TABLE(" + columns + ")", "sql", sql
    tag = sql.split()[0].upper()
    if tag == "WITH" and op["table"] == "field_boundary_graph":
        tag = "INSERT"
    if tag not in ("INSERT", "UPDATE", "DELETE"):
        raise ValueError("unknown_dml_tag")
    prefix = "INSERT 0" if tag == "INSERT" else tag
    body = f"""DECLARE changed bigint;
BEGIN
  {sql};
  GET DIAGNOSTICS changed = ROW_COUNT;
  RETURN '{prefix} ' || changed::text;
END"""
    return "text", "plpgsql", body


# Dependencies of the fixed statements and their invoker triggers. Locks require UPDATE
# in PostgreSQL even when the statement is read-only. These grants go to NOLOGIN
# owners only, never to the caller. No owner has membership in a runtime role.
EXTRA = {
    "fields": {
        "SELECT": "farm_access_grants field_state harvest_lots imagery_automation_fields field_geometry_history",
        "SELECT, UPDATE": "seasons irrigation_energy_systems field_irrigation_source_assignments irrigation_sprinkler_packages irrigation_machines irrigation_projects irrigation_pumps irrigation_controllers irrigation_water_sources irrigation_wells",
    },
    "recommendations": {"SELECT": "seasons harvest_lots fields farm_access_grants"},
    "field_lifecycle_transitions": {"SELECT, INSERT": "events event_outbox"},
}


def permissions(ops):
    rights = defaultdict(set)
    for op in ops:
        table, sql = op["table"], op["sql"].strip()
        target = rights[table]
        target.add("SELECT")
        if sql.startswith("INSERT") or table == "field_boundary_graph":
            target.add("INSERT")
        if (
            sql.startswith(("UPDATE", "SELECT"))
            or "DO UPDATE" in sql.upper()
            or op["scope"] == "lease"
        ):
            target.add("UPDATE")
        if sql.startswith("DELETE") or table == "field_boundary_graph":
            target.add("DELETE")
        for priv, tables in EXTRA.get(table, {}).items():
            for t in tables.split():
                rights[t].update(priv.split(", "))
    return rights


async def _install_group(db, owner, group):
    # Roles are cluster-wide. A role adopted in another database is not trusted.
    if not await db.fetchval("SELECT to_regrole($1) IS NOT NULL", owner):
        await db.execute(f"CREATE ROLE {owner} NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS")
    if not await db.fetchval(
        """SELECT NOT (rolcanlogin OR rolinherit OR rolsuper OR rolbypassrls
      OR rolcreaterole OR rolcreatedb OR rolreplication) AND NOT EXISTS
      (SELECT FROM pg_auth_members WHERE roleid=r.oid OR member=r.oid)
      FROM pg_roles r WHERE rolname=$1""",
        owner,
    ):
        raise RuntimeError("unsafe_function_owner")
    await db.execute(f"GRANT USAGE ON SCHEMA public TO {owner}")
    await db.execute(f"GRANT USAGE, CREATE ON SCHEMA {SCHEMA} TO {owner}")
    for table, privileges in permissions(group.values()).items():
        await db.execute(f"GRANT {', '.join(sorted(privileges))} ON public.{table} TO {owner}")
        if "INSERT" in privileges:
            for seq in await db.fetch(
                """SELECT pg_get_serial_sequence('public.'||$1::text,attname) AS seq
                FROM pg_attribute WHERE attrelid=to_regclass('public.'||$1::text)
                AND attnum>0 AND NOT attisdropped""",
                table,
            ):
                if seq["seq"]:
                    await db.execute(f"GRANT USAGE ON SEQUENCE {seq['seq']} TO {owner}")
        if table in QUEUE and all(v["scope"] == "lease" for v in group.values()):
            # The separate queue owner may read and claim pending rows. It cannot insert
            # an event, change tenant data through an arbitrary query or authorize a client.
            for verb in ("SELECT", "UPDATE"):
                policy = "s7_queue_" + verb.lower()
                await db.execute(f"DROP POLICY IF EXISTS {policy} ON public.{table}")
                condition = "USING (true)" + (" WITH CHECK (true)" if verb == "UPDATE" else "")
                await db.execute(
                    f"CREATE POLICY {policy} ON public.{table} FOR {verb} TO {owner} {condition}"
                )
    for name, op in group.items():
        statement = await db.prepare(op["sql"])
        if [p.name for p in statement.get_parameters()] != op["arguments"] or [
            [a.name, a.type.name] for a in statement.get_attributes()
        ] != op["returns"]:
            raise RuntimeError("schema_contract_mismatch_" + name)
        sig = identity(name, op)
        result, lang, body = definition(op)
        await db.execute(f"""CREATE OR REPLACE FUNCTION {sig} RETURNS {result}
              LANGUAGE {lang} VOLATILE SECURITY DEFINER SET search_path={SEARCH_PATH}
              SET row_security=on AS $fixed${body}$fixed$""")
        await db.execute(f"ALTER FUNCTION {sig} OWNER TO {owner}")
        await db.execute(f"REVOKE ALL ON FUNCTION {sig} FROM PUBLIC")
        for runtime, login in LOGINS.items():
            if allowed(op, runtime):
                await db.execute(f"GRANT EXECUTE ON FUNCTION {sig} TO {login}")
    await db.execute(f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM {owner}")


async def install(db):
    ops = records()
    async with db.transaction():
        await db.execute("SET LOCAL lock_timeout='4s'")
        await db.execute("SET LOCAL search_path=pg_catalog,public,pg_temp")
        await db.execute("SELECT pg_advisory_xact_lock(hashtextextended('sahool.writer.v7',0))")
        await db.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
        if not await db.fetchval(
            "SELECT nspowner=current_user::regrole FROM pg_namespace WHERE nspname=$1", SCHEMA
        ):
            raise RuntimeError("untrusted_owner_schema")
        await db.execute(f"REVOKE ALL ON SCHEMA {SCHEMA} FROM PUBLIC")
        if await db.fetchval(
            """SELECT EXISTS (SELECT FROM pg_roles r WHERE NOT rolsuper
                AND rolname NOT IN ('pg_database_owner',current_user)
                AND (has_schema_privilege(oid,'public','CREATE') OR has_schema_privilege(oid,$1::text,'CREATE')))""",
            SCHEMA,
        ):
            raise RuntimeError("untrusted_schema_create")
        for runtime, login in LOGINS.items():
            safe = await db.fetchval(
                """SELECT rolcanlogin AND NOT (rolsuper OR rolbypassrls OR
               rolcreaterole OR rolcreatedb OR rolreplication) FROM pg_roles WHERE rolname=$1""",
                login,
            )
            if not safe:
                raise RuntimeError("dedicated_restricted_login_required_" + runtime)
            await db.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {login}")
        # Login audit events are append-only, outside the 33 hosted tables. A successful
        # authentication must still be able to append its record after a DSN switch.
        await db.execute("GRANT INSERT ON public.auth_audit_log TO sahool_auth_api")
        await db.execute("GRANT USAGE ON SEQUENCE public.auth_audit_log_id_seq TO sahool_auth_api")
        for owner in sorted({r["definer"] for r in ops.values()}):
            await _install_group(db, owner, {k: v for k, v in ops.items() if v["definer"] == owner})
        revocations = list(LOGINS.items())
        # The old scanner may still have cross-tenant SELECT on the platform DB.
        # It must not retain blanket writes once the queue and HTTP roles diverge.
        if await db.fetchval("SELECT to_regrole('sahool_platform_jobs') IS NOT NULL"):
            revocations.append(("sahool-platform", "sahool_platform_jobs"))
        for runtime, login in revocations:
            for table in sorted(targets(ops, runtime)):
                await db.execute(
                    f"REVOKE INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES ON public.{table} FROM {login}"
                )
        for runtime in LOGINS:
            result = await check(db, runtime, provisioning=True)
            if result["status"] != "PASS":
                raise RuntimeError(
                    "provision_failed_" + runtime + "_" + ",".join(result["blockers"])
                )


def targets(ops, runtime):
    source = "sahool-platform" if runtime == "platform-lease" else runtime
    return {v["table"] for v in ops.values() if v["service"] == source}


async def check(db, runtime, *, provisioning=False):
    ops = records()
    login = LOGINS[runtime]
    tables = sorted(targets(ops, runtime))
    blockers = set()
    if not provisioning and not await db.fetchval(
        "SELECT current_user=$1 AND current_user=session_user", login
    ):
        blockers.add("unexpected_session")
    inherited = await db.fetch(
        """SELECT rolname FROM pg_roles
       WHERE pg_has_role($1::name,oid,'MEMBER') AND (rolsuper OR rolbypassrls OR rolcreatedb
       OR rolreplication OR rolcreaterole OR has_schema_privilege(oid,'public','CREATE')
       OR has_schema_privilege(oid,$2::text,'CREATE'))""",
        login,
        SCHEMA,
    )
    if inherited:
        blockers.add("unsafe_role")
    access = await db.fetch(
        """SELECT c.relname, c.relrowsecurity AND c.relforcerowsecurity AS forced,
        EXISTS(SELECT FROM pg_roles r WHERE pg_has_role($1::name,r.oid,'MEMBER')
           AND (r.oid=c.relowner OR has_any_column_privilege(r.oid,c.oid,'INSERT,UPDATE')
              OR has_table_privilege(r.oid,c.oid,'DELETE,TRUNCATE,TRIGGER'))) AS direct
        FROM pg_class c WHERE c.relname=ANY($2) AND c.relnamespace='public'::regnamespace
          AND c.relkind IN ('r','p')""",
        login,
        tables,
    )
    if len(access) != len(tables):
        blockers.add("missing_table")
    for row in access:
        if row["direct"]:
            blockers.add("direct_write_" + row["relname"])
        if not row["forced"] and row["relname"] != "model_registry_version":
            blockers.add("rls_missing_" + row["relname"])
    if runtime == "auth" and not await db.fetchval(
        """SELECT
           has_table_privilege($1::name,'public.auth_audit_log','INSERT')
           AND has_sequence_privilege($1::name,'public.auth_audit_log_id_seq','USAGE')
           AND NOT has_table_privilege($1::name,'public.auth_audit_log','DELETE,TRUNCATE')
           AND NOT has_any_column_privilege($1::name,'public.auth_audit_log','UPDATE')""",
        login,
    ):
        blockers.add("auth_audit_not_append_only")
    if runtime == "sahool-platform" and await db.fetchval(
        """SELECT EXISTS(
        SELECT FROM pg_roles r JOIN pg_class c ON c.relname=ANY($1) AND c.relnamespace='public'::regnamespace
        WHERE pg_has_role(to_regrole('sahool_platform_jobs'),r.oid,'MEMBER') AND
          (r.oid=c.relowner OR has_any_column_privilege(r.oid,c.oid,'INSERT,UPDATE')
             OR has_table_privilege(r.oid,c.oid,'DELETE,TRUNCATE,TRIGGER')))""",
        tables,
    ):
        blockers.add("legacy_platform_jobs_direct_write")
    names = sorted(ops)
    grants = await db.fetch(
        """SELECT p.proname,p.prosrc,p.proconfig,p.prosecdef,r.rolname,
        p.oid=to_regprocedure(x.sig) AS signature_ok, l.lanname,
        (r.rolcanlogin OR r.rolsuper OR r.rolbypassrls OR r.rolcreatedb OR r.rolcreaterole OR
        r.rolreplication OR r.rolinherit OR EXISTS (SELECT FROM pg_auth_members m
            WHERE m.roleid=r.oid OR m.member=r.oid)) AS unsafe_owner,
        EXISTS(SELECT FROM pg_roles a WHERE pg_has_role($1::name,a.oid,'MEMBER')
               AND has_function_privilege(a.oid,p.oid,'EXECUTE')) AS reachable,
        has_function_privilege($1::name,p.oid,'EXECUTE') AND
            has_schema_privilege($1::name,n.oid,'USAGE') AS usable,
        ARRAY(SELECT CASE WHEN a.grantee=0 OR a.is_grantable THEN 'invalid' ELSE
              pg_get_userbyid(a.grantee) END FROM aclexplode(COALESCE(p.proacl,acldefault('f',p.proowner))) a
              WHERE a.grantee<>p.proowner) AS grants
        FROM pg_proc p JOIN pg_namespace n ON p.pronamespace=n.oid
        JOIN pg_roles r ON r.oid=p.proowner JOIN pg_language l ON l.oid=p.prolang
        LEFT JOIN unnest($2::text[],$3::text[]) AS x(name,sig) ON p.proname=x.name
        WHERE n.nspname=$4""",
        login,
        names,
        [identity(k, ops[k]) for k in names],
        SCHEMA,
    )
    if len(grants) != len(ops) or {r["proname"] for r in grants} != set(ops):
        blockers.add("unexpected_routine_inventory")
    usable = 0
    for row in grants:
        key = row["proname"]
        if key not in ops:
            continue
        op = ops[key]
        _, lang, body = definition(op)
        expected = {v for k, v in LOGINS.items() if allowed(op, k)}
        if not (
            row["signature_ok"]
            and row["prosecdef"]
            and not row["unsafe_owner"]
            and row["rolname"] == op["definer"]
            and row["lanname"] == lang
            and row["prosrc"] == body
            and row["proconfig"] == ["search_path=" + SEARCH_PATH, "row_security=on"]
            and set(row["grants"]) == expected
            and row["usable"] == row["reachable"] == (login in expected)
        ):
            blockers.add("bad_routine_" + op["table"])
        elif row["usable"]:
            usable += 1
    return dict(
        runtime=runtime,
        login=login,
        status="HOLD" if blockers else "PASS",
        blockers=sorted(blockers),
        tables=tables,
        executable=usable,
        cutover_authorized=False,
    )


async def main(args):
    import asyncpg

    db = await asyncpg.connect(
        os.environ["WRITER_ADMIN_URL" if args.install else "WRITER_DATABASE_URL"],
        command_timeout=15,
        timeout=8,
    )
    try:
        if args.install:
            await install(db)
            return {"status": "INSTALLED", "cutover_authorized": False}
        async with db.transaction(readonly=True):
            await db.execute("SET LOCAL search_path=pg_catalog,public,pg_temp")
            return await check(db, args.check)
    finally:
        await db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", choices=LOGINS)
    mode.add_argument("--install", action="store_true")
    try:
        result = asyncio.run(main(parser.parse_args()))
    except Exception as error:
        result = {"status": "HOLD", "reason": type(error).__name__, "cutover_authorized": False}
    print(json.dumps(result))
    sys.exit(2 if result["status"] == "HOLD" else 0)
