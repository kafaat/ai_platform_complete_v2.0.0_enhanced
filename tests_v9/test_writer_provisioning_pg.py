"""Verify dedicated roles against a disposable full cluster, never a configured DSN."""

import json
import os
import secrets
import shutil
import socket
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from scripts.staging.verify_writer_boundaries import assess

asyncpg = pytest.importorskip("asyncpg")
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_dedicated_logins_survive_full_grant_reprovision(tmp_path):
    if any(not shutil.which(tool) for tool in ("initdb", "pg_ctl", "psql")) or (
        hasattr(os, "geteuid") and os.geteuid() == 0
    ):
        pytest.skip("requires PostgreSQL server tools and a non-root user")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update(
        PGHOST="127.0.0.1",
        PGPORT=str(port),
        PGUSER="fixture_owner",
        PGDATABASE="postgres",
        PGPASSWORD=secrets.token_hex(24),
        PLATFORM_DB_PASSWORD=secrets.token_hex(24),
        PLATFORM_JOBS_DB_PASSWORD=secrets.token_hex(24),
    )
    pwfile = tmp_path / "password"
    pwfile.write_text(env["PGPASSWORD"] + "\n", encoding="utf-8")
    data = str(tmp_path / "cluster")

    def run(*args, stdin=""):
        return subprocess.run(
            args,
            env=env,
            input=stdin,
            capture_output=True,
            encoding="utf-8",
            check=True,
            timeout=45,
        )

    async def connect(user, password):
        return await asyncpg.connect(
            user=user,
            password=password,
            host="127.0.0.1",
            port=port,
            database="postgres",
            ssl=False,
        )

    run(
        "initdb",
        "-D",
        data,
        "-U",
        "fixture_owner",
        "-A",
        "scram-sha-256",
        "--no-locale",
        "-E",
        "UTF8",
        f"--pwfile={pwfile}",
    )
    pwfile.unlink()
    run(
        "pg_ctl",
        "-D",
        data,
        "-l",
        str(tmp_path / "server.log"),
        "-w",
        "start",
        "-o",
        f"-k '' -c listen_addresses=127.0.0.1 -p {port}",
    )
    try:
        admin = await connect("fixture_owner", env["PGPASSWORD"])
        files = [
            line.strip()
            for line in (MIGRATIONS / "MANIFEST.txt").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        helper = (MIGRATIONS / "helpers/provision_platform_roles.psql").read_text(encoding="utf-8")
        args = [
            "-v",
            "ON_ERROR_STOP=1",
            "-v",
            "platform_enabled=true",
            "-v",
            "platform_jobs_enabled=true",
            "-v",
            "app_role=sahool_app",
            "-v",
            "jobs_role=sahool_jobs",
            "-v",
            "dbname=postgres",
            "-v",
            "revoke_direct_imagery_writes=true",
            "-v",
            "allow_imagery_write_rollback=false",
        ]
        try:
            for file in files:
                await admin.execute((MIGRATIONS / file).read_text(encoding="utf-8"))
            await admin.execute("CREATE ROLE sahool_app; CREATE ROLE sahool_jobs;")
            for _ in range(2):
                # Model a prior broad shared-role bootstrap and prove the helper
                # still separates both weather commands from these logins.
                await admin.execute("""
                    GRANT SELECT, INSERT, UPDATE, DELETE ON public.weather_automation_locations,
                        public.weather_automation_cache TO sahool_app,sahool_jobs;
                    GRANT EXECUTE ON FUNCTION public.weather_register_cell(text,float8,float8,text),
                        public.weather_publish_cell(text,jsonb,timestamptz) TO sahool_app,sahool_jobs;
                """)
                try:
                    run("psql", "-XqAt", *args, stdin=helper)
                except subprocess.CalledProcessError as exc:
                    pytest.fail(
                        exc.stderr.replace(env["PLATFORM_DB_PASSWORD"], "***").replace(
                            env["PLATFORM_JOBS_DB_PASSWORD"], "***"
                        )
                    )
                for role in (
                    "sahool_platform",
                    "sahool_platform_jobs",
                    "sahool_app",
                    "sahool_jobs",
                ):
                    assert await admin.fetchval(
                        """
                       SELECT bool_and(NOT has_any_column_privilege($1::name,t,'INSERT,UPDATE')
                                       AND NOT has_table_privilege($1::name,t,'DELETE,TRUNCATE'))
                         FROM unnest(ARRAY['weather_automation_locations','weather_automation_cache']) q(t)
                    """,
                        role,
                    )
                    reg, pub = await admin.fetchrow(
                        """
                        SELECT has_function_privilege($1::name,'public.weather_register_cell(text,float8,float8,text)','EXECUTE'),
                               has_function_privilege($1::name,'public.weather_publish_cell(text,jsonb,timestamptz)','EXECUTE')
                    """,
                        role,
                    )
                    assert reg == (role == "sahool_platform")
                    assert pub == (role == "sahool_platform_jobs")
            # Exercise the installed procedure with a positive grant and a second
            # actor on the same tenant, not just the effective ACLs.
            tenant, farm, field, actor = (str(uuid4()) for _ in range(4))
            await admin.execute(
                "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2,'lab')", farm, tenant
            )
            await admin.execute(
                "INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha) VALUES($1,$2,$3,'lab',1)",
                field,
                tenant,
                farm,
            )
            await admin.execute(
                "INSERT INTO farm_access_grants(tenant_id,user_id,farm_id,granted_by) VALUES($1,$2,$3,'owner')",
                tenant,
                actor,
                farm,
            )
        finally:
            await admin.close()
        app = await connect("sahool_platform", env["PLATFORM_DB_PASSWORD"])
        try:
            result = await assess(app, "sahool-platform", "sahool_platform", producers_only=True)
            assert result["status"] == "PASS", [r for r in result["tables"] if r["blockers"]]
            assert not result["cutover_authorized"]
            for journal in ("field_measurement_events", "field_connector_events"):
                assert await app.fetchval(
                    """
                    SELECT row_security_active($1::text)
                       AND has_table_privilege($1::text,'SELECT')
                       AND has_table_privilege($1::text,'INSERT')
                       AND NOT has_any_column_privilege($1::text,'UPDATE')
                       AND NOT has_table_privilege($1::text,'DELETE,TRUNCATE')
                       AND has_sequence_privilege(pg_get_serial_sequence($1::text,'event_seq'),'USAGE')
                       AND NOT has_sequence_privilege(pg_get_serial_sequence($1::text,'event_seq'),'UPDATE')
                """,
                    journal,
                )
            async with app.transaction():
                await app.execute(
                    """
                    SELECT set_config('app.current_tenant',$1,true),set_config('app.current_user_id',$2,true),
                           set_config('app.current_role','manager',true),set_config('app.enforce_farm_scope','on',true)
                    """,
                    tenant,
                    actor,
                )
                await app.execute("SET LOCAL ROLE sahool_r27_call_platform")
                cmd = "SELECT public.actuator_device_command($1,$2,$3)"
                device = {"device_id": "dev_123456789012", "tenant_id": tenant, "field_id": field}
                await app.fetchval(
                    cmd,
                    tenant,
                    "register",
                    json.dumps({**device, "name": "probe", "type": "other"}),
                )
                now = await app.fetchval("SELECT now()::text")
                sample = json.dumps(
                    {
                        **device,
                        "received_at": now,
                        "recorded_at": now,
                        "recorded_at_declared": False,
                        "sensor_type": "temperature",
                        "measurement_key": "key",
                        "measurement_digest": "first",
                        "value": 12,
                    }
                )
                assert not json.loads(await app.fetchval(cmd, tenant, "reading", sample))[
                    "duplicate"
                ]
                assert json.loads(await app.fetchval(cmd, tenant, "reading", sample))["duplicate"]
                await app.execute("SELECT set_config('app.current_user_id',$1,true)", str(uuid4()))
                with pytest.raises(asyncpg.NoDataFoundError):
                    async with app.transaction():
                        await app.fetchval(cmd, tenant, "reading", sample)
            if dest := os.getenv("WRITER_PROBE_PROOF_DIR"):
                (Path(dest) / "sahool-writer-dedicated-v5.json").write_text(
                    json.dumps(
                        {
                            **result,
                            "environment": "disposable_cluster",
                            "manifest_entries": len(files),
                            "postgres": app.get_server_version().major,
                            "provisioning_passes": 2,
                            "weather_acl_split": True,
                            "journals_append_only": True,
                            "device_scope_and_replay": True,
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
        finally:
            await app.close()
    finally:
        run("pg_ctl", "-D", data, "-w", "-m", "fast", "stop")
