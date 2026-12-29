"""Prove the real bootstrap's ordering without waiting on an actual Docker daemon."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _run(tmp_path, mode):
    for name in ("bootstrap_postgres.sh", "helpers/platform_role_env.sh"):
        target = tmp_path / name
        target.parent.mkdir(exist_ok=True)
        shutil.copy(ROOT / "migrations" / name, target)
    (tmp_path / "MANIFEST.txt").write_text(
        "init.sql\nv206_rls_final_hardening.sql", encoding="utf-8"
    )
    (tmp_path / "init.sql").write_text("SELECT 'first';", encoding="utf-8")
    if mode != "missing":
        (tmp_path / "v206_rls_final_hardening.sql").write_text("SELECT 'last';", encoding="utf-8")
    (tmp_path / "docker").write_text(
        r"""#!/bin/bash
echo "$*" >> calls
if [[ "$1 $2" == "container inspect" ]]; then
    [[ "$MODE" == existing ]]
elif [[ "$*" == *pg_isready* ]]; then
    # The Unix socket would claim success throughout initialization.
    [[ "$*" == *"-h 127.0.0.1 -p 5432"* ]] || exit 0
    echo probe >> attempts
    [[ "$MODE" != timeout && $(wc -l < attempts) -gt 1 ]]
elif [[ "$*" == *"SELECT 1"* ]]; then
    [[ "$*" == *"bootstrap-probe owner target"* ]] || exit 4
    echo sql >> sql_attempts
    [[ "$MODE" != sql_failure ]] || exit 2
    if [[ "$MODE" == wrong_result ]]; then echo 0; else echo 1; fi
elif [[ "$*" == *psql* ]]; then
    cat >> applied
    exit 12 # stop immediately at the first actual migration
fi
""",
        encoding="utf-8",
    )
    (tmp_path / "sleep").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    for name in ("docker", "sleep"):
        (tmp_path / name).chmod(0o755)
    env = dict(
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        MODE=mode,
        PGUSER="owner",
        PGDATABASE="target",
        INGEST_DB_PASSWORD="fixture-only",
    )
    return subprocess.run(
        ["bash", "bootstrap_postgres.sh"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=12,
        check=False,
    )


@pytest.mark.unit
def test_existing_container_is_left_untouched(tmp_path):
    result = _run(tmp_path, "existing")
    assert result.returncode != 0 and "preserved" in result.stderr
    assert (tmp_path / "calls").read_text(encoding="utf-8").splitlines() == [
        "container inspect sahool-postgres-dev"
    ]
    assert not (tmp_path / "applied").exists()


@pytest.mark.unit
def test_final_tcp_and_sql_are_required_before_first_migration(tmp_path):
    result = _run(tmp_path, "delayed")
    assert result.returncode != 0  # the deliberate first migration interruption
    assert (tmp_path / "attempts").read_text(encoding="utf-8").splitlines() == ["probe", "probe"]
    assert (tmp_path / "sql_attempts").read_text(encoding="utf-8") == "sql\n"
    assert (tmp_path / "applied").read_text(encoding="utf-8") == "SELECT 'first';"


@pytest.mark.parametrize("mode", ["timeout", "sql_failure", "wrong_result"])
@pytest.mark.unit
def test_no_migration_on_unready_server(tmp_path, mode):
    result = _run(tmp_path, mode)
    assert result.returncode != 0 and "TCP/SQL readiness timeout" in result.stderr
    assert len((tmp_path / "attempts").read_text(encoding="utf-8").splitlines()) == 30
    assert not (tmp_path / "applied").exists()


@pytest.mark.unit
def test_missing_tail_file_does_not_touch_docker(tmp_path):
    result = _run(tmp_path, "missing")
    assert result.returncode != 0 and "v206_rls_final_hardening.sql" in result.stderr
    assert not (tmp_path / "calls").exists()


@pytest.mark.integration
async def test_decision_snapshot_resume_is_separate_from_platform(monkeypatch):
    """Opt-in, local-only disposable cluster. Never replace the caller's database."""
    import importlib.util
    import sys
    import uuid
    from urllib.parse import urlsplit

    admin = os.getenv("P1_DISPOSABLE_CLUSTER_URL")
    if not admin:
        pytest.skip("needs a disposable loopback PostgreSQL cluster with CREATEDB")
    assert urlsplit(admin).hostname == "127.0.0.1"
    import asyncpg

    spec = importlib.util.spec_from_file_location(
        "decision_upgrade_probe", ROOT / "services/decision-service/migration_runner.py"
    )
    runner = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, runner)
    spec.loader.exec_module(runner)
    migrations = runner.load_migrations()
    first = [m for m in migrations if m.version < "041_"]
    assert first and len(first) < len(migrations)
    db = "c01_" + uuid.uuid4().hex
    snapshot, restored = db + "_previous", db + "_restored"
    root = admin.rsplit("/", 1)[0] + "/"
    tenant = uuid.uuid4()
    control = await asyncpg.connect(admin)
    created = []
    try:
        await control.execute(f'CREATE DATABASE "{snapshot}"')
        created.append(snapshot)
        monkeypatch.setenv("DECISION_SERVICE_ALLOW_SCHEMA_CHANGE", "true")
        monkeypatch.setenv("DATABASE_URL", root + snapshot)
        with monkeypatch.context() as mp:
            mp.setattr(runner, "load_migrations", lambda: first)
            assert (await runner.apply_migrations())["ok"]
        old = await asyncpg.connect(root + snapshot)
        try:
            await old.execute(
                "INSERT INTO decision_record(decision_id,tenant_id,field_id) VALUES ('seed',$1,'prior')",
                tenant,
            )
            before = await runner.applied_versions(old)
        finally:
            await old.close()

        await control.execute(f'CREATE DATABASE "{restored}" TEMPLATE "{snapshot}"')
        created.append(restored)
        monkeypatch.setenv("DATABASE_URL", root + restored)
        # Simulate interruption between DDL and journal insert in the first new version.
        with monkeypatch.context() as mp:
            from dataclasses import replace

            i = len(first)
            broken = [*first, replace(migrations[i], sql=migrations[i].sql + "\nSELECT 1/0;")]
            mp.setattr(runner, "load_migrations", lambda: broken)
            with pytest.raises(asyncpg.DivisionByZeroError):
                await runner.apply_migrations()
        copy = await asyncpg.connect(root + restored)
        try:
            assert await runner.applied_versions(copy) == before
            column = """SELECT EXISTS (SELECT 1 FROM information_schema.columns
                        WHERE table_schema='public' AND table_name='decision_execution_requests'
                        AND column_name='run_opening')"""
            assert not await copy.fetchval(column)
            result = await runner.apply_migrations()
            assert result["ok"]
            assert result["applied_now"] == [m.version for m in migrations[len(first) :]]
            assert await copy.fetchval(column)
            assert (
                await copy.fetchval(
                    "SELECT field_id FROM decision_record WHERE decision_id='seed' AND tenant_id=$1",
                    tenant,
                )
                == "prior"
            )
            assert await runner.applied_versions(copy) == {
                m.version: m.checksum for m in migrations
            }
            assert await copy.fetchval("SELECT to_regclass('public.automation_rules') IS NULL")
            assert await control.fetchval(
                "SELECT to_regclass('public.decision_service_schema_migrations') IS NULL"
            )
        finally:
            await copy.close()
    finally:
        for name in reversed(created):
            await control.execute(f'DROP DATABASE "{name}"')
        await control.close()


@pytest.mark.integration
async def test_platform_upgrade_preserves_utc_rows_and_restricted_roles():
    """Model the previous rule shape in pg_temp, leaving the real table untouched."""
    from urllib.parse import urlsplit

    url = os.getenv("P1_DISPOSABLE_CLUSTER_URL")
    if not url:
        pytest.skip("needs the freshly provisioned disposable Platform cluster")
    assert urlsplit(url).hostname == "127.0.0.1"
    import asyncpg

    conn = await asyncpg.connect(url)
    try:
        roles = await conn.fetch(
            "SELECT rolname,rolsuper,rolbypassrls FROM pg_roles "
            "WHERE rolname IN ('sahool_platform','sahool_platform_jobs','sahool_app')"
        )
        # The dedicated scanner is cross-tenant by contract. HTTP identities are not.
        assert {r["rolname"]: (r["rolsuper"], r["rolbypassrls"]) for r in roles} == {
            "sahool_app": (False, False),
            "sahool_platform": (False, False),
            "sahool_platform_jobs": (False, True),
        }
        assert await conn.fetchval(
            "SELECT to_regclass('public.decision_service_schema_migrations') IS NULL"
        )
        await conn.execute(
            "CREATE TEMP TABLE automation_rules (LIKE public.automation_rules INCLUDING DEFAULTS);"
            "ALTER TABLE pg_temp.automation_rules DROP COLUMN time_basis"
        )
        insert = (
            "INSERT INTO pg_temp.automation_rules "
            "(tenant_id, name, trigger_sensor, trigger_operator, trigger_threshold, "
            "action_device, action_command) VALUES (gen_random_uuid(),$1,'temperature','>',5,'v','close')"
        )
        await conn.execute(insert, "before")
        assert await conn.fetchval(
            "SELECT 'automation_rules'::regclass = 'pg_temp.automation_rules'::regclass"
        )
        await conn.execute(
            (ROOT / "migrations/v338_automation_rule_time_basis.sql").read_text(encoding="utf-8")
        )
        await conn.execute(insert, "after")
        assert dict(await conn.fetch("SELECT name,time_basis FROM pg_temp.automation_rules")) == {
            "before": "utc",
            "after": "farm_local",
        }
        shape = """SELECT attname,atttypid,attnotnull,pg_get_expr(adbin,adrelid)
                   FROM pg_attribute a LEFT JOIN pg_attrdef d ON a.attrelid=d.adrelid AND a.attnum=d.adnum
                   WHERE a.attrelid=$1::regclass AND a.attnum>0 AND NOT a.attisdropped ORDER BY attname"""
        assert await conn.fetch(shape, "public.automation_rules") == await conn.fetch(
            shape, "pg_temp.automation_rules"
        )
    finally:
        await conn.close()
