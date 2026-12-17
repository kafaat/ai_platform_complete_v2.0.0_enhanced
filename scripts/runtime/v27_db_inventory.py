"""Read aggregate v27 counts from the existing local Postgres container.

No Compose interpolation or credentials are required. Counts cover public
tables, not a selected tenant, field, date range, freshness or answer quality.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

if __package__:
    from .v27_optional_services import ROOT, Blocked, docker, local_host
else:
    from v27_optional_services import ROOT, Blocked, docker, local_host

REPORTED = (
    "fields",
    "seasons",
    "field_state",
    "field_indicators",
    "ndvi_timeseries",
    "weather_observations",
    "weather_forecasts",
    "crop_stages",
)
# field_state_projection reads the location/cache join and the imagery tracker.
# raster-service stores assets and STAC provenance separately from legacy series.
ADDITIONAL = (
    "field_geometry_history",
    "season_records",
    "season_crop",
    "soil_observations",
    "weather_automation_locations",
    "weather_automation_cache",
    "field_weather_overlay",
    "historical_weather_daily",
    "imagery_automation_fields",
    "raster_assets",
    "raster_registry",
    "stac_item_registry",
    "event_outbox",
)
TABLES = REPORTED + ADDITIONAL
STATUSES = {"counted", "missing", "inaccessible", "rls_active", "unsupported_relation", "locked"}
SERVICE = "sahool-postgres"

# Only fixed, schema-qualified ordinary tables are eligible. Do not execute
# views or traverse foreign/inherited children as the container's database user.
# A session subject to RLS has no basis for a global count, including zero.
SQL = """
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path = pg_catalog;
SET LOCAL lock_timeout = '500ms';
SET LOCAL statement_timeout = '25s';
DO $inventory$
DECLARE
    target text;
    rel record;
    total bigint;
    status text;
    result jsonb := '{}'::jsonb;
BEGIN
    FOREACH target IN ARRAY ARRAY[__TABLE_NAMES__] LOOP
        total := NULL;
        SELECT c.oid, c.relkind, c.relrowsecurity, c.relhassubclass, c.relnamespace
          INTO rel FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
         WHERE n.nspname='public' AND c.relname=target;
        IF NOT FOUND THEN
            status := 'missing';
        ELSIF rel.relkind <> 'r' OR rel.relhassubclass THEN
            status := 'unsupported_relation';
        ELSIF NOT has_schema_privilege(rel.relnamespace, 'USAGE')
              OR NOT has_table_privilege(rel.oid, 'SELECT') THEN
            status := 'inaccessible';
        ELSIF row_security_active(rel.oid) THEN
            status := 'rls_active';
        ELSE
            BEGIN
                EXECUTE format('SELECT count(*) FROM ONLY public.%I', target) INTO total;
                status := 'counted';
            EXCEPTION
                WHEN insufficient_privilege THEN status := 'inaccessible';
                WHEN lock_not_available THEN status := 'locked';
                WHEN undefined_table THEN status := 'missing';
            END;
        END IF;
        result := result || jsonb_build_object(target, jsonb_build_object(
            'status', status, 'count', total, 'rls_enabled', rel.relrowsecurity));
    END LOOP;
    PERFORM set_config('v27.inventory', result::text, true);
END $inventory$;
SELECT jsonb_build_object(
    'read_only', current_setting('transaction_read_only')::boolean,
    'database_matches', current_database()='sahool',
    'observed_at_utc', to_char(transaction_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
    'tables', current_setting('v27.inventory')::jsonb
) AS inventory;
ROLLBACK;
""".replace("__TABLE_NAMES__", ", ".join(f"'{name}'" for name in TABLES))


def container_id(host: str) -> str:
    cid = docker(
        host,
        "container",
        "ls",
        "--quiet",
        "--no-trunc",
        "--filter",
        "label=com.docker.compose.project=v27",
        "--filter",
        f"label=com.docker.compose.service={SERVICE}",
        "--filter",
        "status=running",
    )
    if not re.fullmatch("[a-f0-9]{64}", cid):
        raise Blocked("one_running_postgres_required")
    labels = json.loads(
        docker(host, "container", "inspect", "--format", "{{json .Config.Labels}}", cid)
    )
    directory = Path(labels["com.docker.compose.project.working_dir"])
    if (
        labels["com.docker.compose.project"] != "v27"
        or labels["com.docker.compose.service"] != SERVICE
        or labels["com.docker.compose.oneoff"].lower() != "false"
        or not directory.is_absolute()
        or directory.resolve() != ROOT
    ):
        raise Blocked("wrong_project_or_directory")
    return cid


def parse_inventory(raw: str) -> dict:
    value = json.loads(raw)
    if (
        value["read_only"] is not True
        or value["database_matches"] is not True
        or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value["observed_at_utc"])
        or set(value["tables"]) != set(TABLES)
    ):
        raise Blocked("invalid_inventory")
    tables = {}
    for name in TABLES:
        data = value["tables"][name]
        count, status, rls = data["count"], data["status"], data["rls_enabled"]
        if (
            status not in STATUSES
            or (status == "counted" and (type(count) is not int or count < 0))
            or (status != "counted" and count is not None)
            or (rls is not None and type(rls) is not bool)
            or (status == "counted" and rls is None)
            or (status == "rls_active" and rls is not True)
        ):
            raise Blocked("invalid_inventory")
        tables[name] = {"count": count, "status": status, "rls_enabled": rls}
    return {
        "project": "v27",
        "scope": "sahool.public aggregate counts across tenants",
        "field_evidence_verified": False,
        "read_only": True,
        "observed_at_utc": value["observed_at_utc"],
        "reported": {n: tables[n] for n in REPORTED},
        "additional": {n: tables[n] for n in ADDITIONAL},
        "incomplete": [n for n in TABLES if tables[n]["status"] != "counted"],
    }


def main() -> int:
    try:
        host = local_host()
        cid = container_id(host)
        # The canonical image permits local socket connections. Never fall back
        # to a TCP host, switch roles, set a tenant or disable row-level security.
        raw = docker(
            host,
            "exec",
            cid,
            "psql",
            "-XqAtw",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            "/var/run/postgresql",
            "-U",
            "sahool_user",
            "-d",
            "sahool",
            "-c",
            SQL,
        )
        if container_id(host) != cid:
            raise Blocked("postgres_container_changed")
        report = parse_inventory(raw)
    except Blocked as exc:
        report = {"blocked": str(exc)}
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, AttributeError, ValueError):
        report = {"blocked": "invalid_or_unavailable_inventory"}
    print(json.dumps(report, sort_keys=True))
    return int(bool(report.get("blocked") or report.get("incomplete")))


if __name__ == "__main__":
    raise SystemExit(main())
