#!/usr/bin/env python3
"""Read-only PostgreSQL evidence from a former writer's actual application login.

Set WRITER_DATABASE_URL and WRITER_DATABASE_ROLE for one application, then run
python scripts/staging/verify_writer_boundaries.py --writer sahool-platform
Exit 2 is HOLD. Exit 0 only passes this DB-privilege preflight. An owner service
receipt, its deployed identity, grants and a replay test still have to be verified.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TRIAGE = ROOT / "docs/architecture/db_writer_ownership_triage.json"
EMBEDDED = ROOT / "docs/architecture/embedded_writer_commands.json"
CALLER = "sahool_r27_call_platform"
ML = (
    "agriai_record_learning(uuid,text,jsonb)",
    "sahool_agriai_learning_owner",
)
LEDGER = ("field_record_farm_ledger(uuid,text,jsonb)", "sahool_farm_ledger_owner")
ERP = ("erp_marketplace_command(uuid,text,jsonb)", "sahool_erp_intake_owner")
DEVICE = ("actuator_device_command(uuid,text,jsonb)", "sahool_device_intake_owner")
PRODUCERS = {
    "iot_devices": DEVICE,
    "device_telemetry": DEVICE,
    **dict.fromkeys(
        (
            "farm_operation_ledger",
            "farm_revenue_records",
            "farm_season_budget_lines",
            "farm_water_records",
            "farm_energy_records",
            "farm_input_records",
            "farm_labor_records",
            "farm_equipment_records",
        ),
        LEDGER,
    ),
    **dict.fromkeys(
        (
            "marketplace_apps",
            "marketplace_installations",
            "webhook_subscriptions",
            "usage_metering_records",
        ),
        ERP,
    ),
    "actuator_command_outbox": (
        "write_actuator_command_outbox_enqueue(uuid,uuid,uuid,text,text,text,text,jsonb,text)",
        "sahool_r27_owner_devices",
    ),
    "iot_command_dispatch": (
        "write_iot_command_dispatch_dispatch(uuid,uuid,text,text,text,text,text,text,text,bool,text,jsonb,jsonb)",
        "sahool_r27_owner_devices",
    ),
    "field_state_snapshots": (
        "write_field_state_snapshots_snapshot(uuid,text,text,jsonb,uuid,timestamptz,int8,int4)",
        "sahool_r27_owner_imagery",
    ),
    **dict.fromkeys(
        (
            "feature_set_specs",
            "training_datasets",
            "scenario_runs",
            "model_lifecycle_decisions",
            "feature_set_versions_runtime",
            "model_versions_runtime",
        ),
        ML,
    ),
}


def embedded_commands():
    """A source owner can run inside another service's database session.

    Retain these sessions in the preflight even after the source ratchet hits zero.
    An unreviewed deletion must not make a deployment appear eligible.
    """
    data = json.loads(EMBEDDED.read_text(encoding="utf-8"))
    records = data["records"]
    if (
        data.get("schema") != "db.embedded-commands.v1"
        or data.get("cutover_authorized") is not False
        or len(records) != 32
        or len({r["table"] for r in records}) != len(records)
        or not all(r["commands"] and r["owner"] != r["runtime"] for r in records)
    ):
        raise ValueError("embedded_writer_inventory_unavailable")
    return records


def triage():
    inventory = json.loads(TRIAGE.read_text(encoding="utf-8"))
    rows = inventory["rows"]
    baseline = json.loads(
        TRIAGE.with_name("db_writer_ownership_baseline.json").read_text(encoding="utf-8")
    )
    if (
        not isinstance(rows, dict)
        or inventory["counts"]["total"] != len(rows)
        or (set(rows) != set(baseline["violations"]) or len(rows) != baseline["violation_count"])
    ):
        raise ValueError("writer_inventory_unavailable")
    return rows


# pg_has_role(...,'SET') accounts for memberships that NOINHERIT roles can
# explicitly adopt. PostgreSQL before 16 uses MEMBER for this distinction.
_TABLES = """
WITH reachable AS (
    SELECT oid, rolsuper, rolbypassrls, rolcreaterole, rolreplication, rolcreatedb
      FROM pg_roles WHERE rolname=current_user OR pg_has_role(current_user,oid,$2::text)
)
SELECT name, t.oid IS NOT NULL AS present, row_security_active(t.oid) AS rls,
       has_table_privilege(t.oid,'SELECT') AS can_read,
       EXISTS (SELECT FROM reachable r WHERE r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolreplication OR r.rolcreatedb
                OR r.oid=t.relowner OR has_any_column_privilege(r.oid,t.oid,'INSERT,UPDATE')
                OR has_table_privilege(r.oid,t.oid,'DELETE,TRUNCATE')) AS direct_write
  FROM unnest($1::text[]) AS m(name)
  LEFT JOIN pg_class t ON t.relname=m.name AND t.relnamespace='public'::regnamespace
   AND t.relkind IN ('r','p')
 ORDER BY name
"""
_ROUTINE = """
SELECT p.prosecdef AND NOT r.rolcanlogin AND NOT r.rolsuper AND NOT r.rolbypassrls
       AND NOT r.rolcreaterole AND NOT r.rolcreatedb AND NOT r.rolreplication
       AND r.rolname=$2 AND p.proconfig IN (ARRAY['search_path=pg_catalog, pg_temp'],
                                            ARRAY['search_path=pg_catalog, public, pg_temp'])
       AND pg_has_role(current_user,$3::name,$4::text)
       AND has_function_privilege($3::name,p.oid,'EXECUTE')
       AND NOT has_function_privilege(current_user,p.oid,'EXECUTE')
       AND NOT EXISTS (SELECT FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) AS a
                        WHERE a.grantee=0 OR a.is_grantable)
  FROM pg_proc p JOIN pg_roles r ON r.oid=p.proowner
 WHERE p.oid=to_regprocedure($1)
"""


async def assess(conn, writer, expected_role, *, producers_only=False):
    active = {r["table"] for r in triage().values() if r["writer"] == writer}
    hosted = {r["table"]: r["owner"] for r in embedded_commands() if r["runtime"] == writer}
    delegated = PRODUCERS if writer == "sahool-platform" else {}
    if producers_only:
        active = set()
        hosted = {}
    targets = active | delegated.keys() | hosted.keys()
    if not targets or not expected_role:
        raise ValueError("empty_writer_scope")
    async with conn.transaction(readonly=True):
        login = await conn.fetchrow(
            "SELECT current_user,session_user,rolsuper,rolbypassrls,rolcreaterole,rolcreatedb "
            "FROM pg_roles WHERE rolname=current_user"
        )
        if (
            not login
            or login["current_user"] != expected_role
            or login["session_user"] != expected_role
            or any(login[k] for k in ("rolsuper", "rolbypassrls", "rolcreaterole", "rolcreatedb"))
        ):
            raise PermissionError("application_login_required")
        mode = "SET" if conn.get_server_version().major >= 16 else "MEMBER"
        routines = {
            routine: bool(await conn.fetchval(_ROUTINE, "public." + routine, owner, CALLER, mode))
            for routine, owner in sorted(set(delegated.values()))
        }
        contracted = False
        if hosted and await conn.fetchval(
            "SELECT to_regnamespace('sahool_owner_calls') IS NOT NULL"
        ):
            if __package__:
                from .writer_cutover import LOGINS, check
            else:
                from writer_cutover import LOGINS, check
            if LOGINS.get(writer) == expected_role:
                contracted = (await check(conn, writer))["status"] == "PASS"
        reports = []
        for row in await conn.fetch(_TABLES, sorted(targets), mode):
            table = row["name"]
            blockers = []
            if table in active:
                blockers.append("source_writer_unresolved")
            if table in hosted and not contracted:
                blockers.append("in_process_owner_requires_runtime_cutover")
            if not row["present"]:
                blockers.append("missing_table")
            # v118 model IDs are global. Allow only the fixed registry operation,
            # and only after the full routine ACL and source check has passed.
            if not row["rls"] and not (contracted and table == "model_registry_version"):
                blockers.append("rls_inactive")
            if row["direct_write"]:
                blockers.append("direct_dml_or_elevated_role")
            if table in delegated:
                if not routines[delegated[table][0]]:
                    blockers.append("owner_call_unavailable")
                if delegated[table] not in (ML, LEDGER, ERP, DEVICE) and not row["can_read"]:
                    blockers.append("receipt_read_missing")
            reports.append(
                {
                    "table": table,
                    "blockers": blockers,
                    **({"embedded_owner": hosted[table]} if table in hosted else {}),
                }
            )
        if len(reports) != len(targets):
            raise ValueError("incomplete_grant_probe")
        return {
            "schema": "db_writer_preflight.v1",
            "writer": writer,
            "read_only": True,
            "scope": "delegated_producers" if producers_only else "writer_inventory",
            "status": "HOLD" if any(r["blockers"] for r in reports) else "PASS",
            "cutover_authorized": False,
            "tables": reports,
        }


async def run(writer, producers_only):
    import asyncpg

    conn = await asyncpg.connect(os.environ["WRITER_DATABASE_URL"], timeout=6, command_timeout=10)
    try:
        return await assess(
            conn, writer, os.environ["WRITER_DATABASE_ROLE"], producers_only=producers_only
        )
    finally:
        await conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--writer",
        required=True,
        choices=sorted(
            {r["writer"] for r in triage().values()}
            | {r["runtime"] for r in embedded_commands()}
            | {"sahool-platform"}
        ),
    )
    parser.add_argument(
        "--producers-only",
        action="store_true",
        help="Only the platform v307/v342/v344/v345/v346 R27 producer contracts",
    )
    args = parser.parse_args()
    try:
        result = asyncio.run(run(args.writer, args.producers_only))
    except Exception:
        # Avoid leaking connection parameters or server diagnostics.
        result = {
            "status": "HOLD",
            "reason": "unverified_role_or_database",
            "cutover_authorized": False,
        }
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
