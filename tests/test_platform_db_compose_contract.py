from pathlib import Path


def uncommented_lines(path: str) -> list[str]:
    return [
        line
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]


def test_v9_platform_database_url_not_blank_default():
    text = "\n".join(uncommented_lines("docker-compose.v9.yml"))
    assert "DATABASE_URL: ${DATABASE_URL:-}" not in text
    assert "sahool_app:${APP_DB_PASSWORD" in text
    assert "JOBS_DATABASE_URL: ${JOBS_DATABASE_URL:-}" not in text
    assert "sahool_jobs:${JOBS_DB_PASSWORD" in text


def test_platform_database_url_has_local_default():
    """كان يُقاس على docker-compose.fixed.yml — نُقل إلى docs/history/compose/ بقرار مالك
    (COMPOSE-ALTERNATES-UNGUARDED-AND-NAME-INCOMPATIBLE-01، 2026-10-17). الخاصّيّةُ نفسُها
    على خدمة المنصّة في v9: افتراضٌ محلّيّ بدورٍ مقيّد، لا `${DATABASE_URL}` عارٍ."""
    import yaml

    compose = yaml.safe_load(Path("docker-compose.v9.yml").read_text(encoding="utf-8"))
    env = compose["services"]["sahool-platform"]["environment"]
    url = str(env["DATABASE_URL"])
    jobs_url = str(env["JOBS_DATABASE_URL"])
    assert url != "${DATABASE_URL}", "DATABASE_URL عارٍ بلا افتراضٍ محلّيّ في خدمة المنصّة"
    assert url.startswith(
        "${PLATFORM_DATABASE_URL:-postgresql://sahool_platform:${PLATFORM_DB_PASSWORD"
    ), url
    assert jobs_url.startswith(
        "${PLATFORM_JOBS_DATABASE_URL:-postgresql://sahool_platform_jobs:${PLATFORM_JOBS_DB_PASSWORD"
    ), jobs_url
    migrate_env = compose["services"]["sahool-migrate"]["environment"]
    assert (
        migrate_env["PLATFORM_REVOKE_DIRECT_IMAGERY_WRITES"]
        == "${PLATFORM_REVOKE_DIRECT_IMAGERY_WRITES:-0}"
    )
    assert (
        migrate_env["PLATFORM_ALLOW_IMAGERY_WRITE_ROLLBACK"]
        == "${PLATFORM_ALLOW_IMAGERY_WRITE_ROLLBACK:-0}"
    )
    helper = Path("migrations/helpers/provision_platform_roles.psql").read_text(encoding="utf-8")
    assert "\nBEGIN;\n" in helper and "\nCOMMIT;\n" in helper


def test_imagery_contract_survives_acl_drift(tmp_path):
    """Exercise the real helper in a disposable cluster, never an application DSN."""
    import os
    import secrets
    import shutil
    import socket
    import subprocess

    if any(not shutil.which(tool) for tool in ("initdb", "pg_ctl", "psql")) or (
        hasattr(os, "geteuid") and os.geteuid() == 0
    ):
        import pytest

        pytest.skip("requires PostgreSQL server tools and a non-root user")

    helper = Path("migrations/helpers/provision_platform_roles.psql").read_text(encoding="utf-8")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = str(listener.getsockname()[1])
    password = secrets.token_hex(24)
    pwfile = tmp_path / "password"
    pwfile.write_text(password + "\n", encoding="utf-8")
    data = str(tmp_path / "cluster")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update(
        PGHOST="127.0.0.1",
        PGPORT=port,
        PGUSER="fixture_owner",
        PGDATABASE="postgres",
        PGPASSWORD=password,
        PLATFORM_DB_PASSWORD=secrets.token_hex(24),
        PLATFORM_JOBS_DB_PASSWORD=secrets.token_hex(24),
    )

    def run(*args, stdin="", check=True):
        return subprocess.run(
            args,
            env=env,
            input=stdin,
            capture_output=True,
            encoding="utf-8",
            check=check,
            timeout=45,
        )

    def sql(statement):
        return run("psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-c", statement).stdout.strip()

    def apply(revoke=False, rollback=False, error=None):
        result = run(
            "psql",
            "-XqAt",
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
            f"revoke_direct_imagery_writes={str(revoke).lower()}",
            "-v",
            f"allow_imagery_write_rollback={str(rollback).lower()}",
            stdin=helper,
            check=False,
        )
        if error:
            assert result.returncode != 0 and error in result.stderr, result.stderr
        else:
            assert result.returncode == 0, result.stderr

    def check_phase(contracted):
        assert sql("SELECT contracted FROM sahool_platform_control.imagery_phase") == (
            "t" if contracted else "f"
        )
        assert sql(
            "SELECT count(*) FROM pg_roles r CROSS JOIN "
            "(VALUES ('INSERT'),('UPDATE'),('DELETE'),('TRUNCATE')) AS p(priv) "
            "WHERE r.rolname IN ('sahool_platform','sahool_platform_jobs') "
            "AND has_table_privilege(r.oid,'public.imagery_automation_fields',p.priv)"
        ) == ("0" if contracted else "6")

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
        sql("CREATE TABLE public.imagery_automation_fields(id int)")
        roles = "sahool_platform,sahool_platform_jobs"
        sql("CREATE ROLE sahool_r27_call_platform")
        apply()
        check_phase(False)
        # Simulate upgrades from the old helper, before the phase was persisted.
        sql("TRUNCATE sahool_platform_control.imagery_phase")
        apply()
        check_phase(False)
        sql("TRUNCATE sahool_platform_control.imagery_phase")
        sql(f"REVOKE INSERT,DELETE ON public.imagery_automation_fields FROM {roles}")
        apply()
        check_phase(True)
        apply(rollback=True)
        check_phase(False)
        apply(revoke=True)
        check_phase(True)
        for rights in ("UPDATE", "INSERT,UPDATE,DELETE"):
            sql(f"GRANT {rights} ON public.imagery_automation_fields TO {roles}")
            apply()
            check_phase(True)
        for rights in ("UPDATE", "INSERT(id)"):
            sql(f"GRANT {rights} ON public.imagery_automation_fields TO PUBLIC")
            apply(error="effective imagery write remains")
            sql(f"REVOKE {rights} ON public.imagery_automation_fields FROM PUBLIC")
            check_phase(True)
        sql("CREATE ROLE bridge")
        sql("CREATE ROLE sahool_jobs")
        sql("GRANT sahool_r27_call_platform TO bridge")
        sql("GRANT bridge TO sahool_jobs")
        apply(rollback=True, error="still reaches")
        check_phase(True)
        sql("REVOKE bridge FROM sahool_jobs")
        apply(rollback=True)
        check_phase(False)
        # Negative marker integrity checks: schema ACL drift, table ACL drift, and table owner drift.
        sql("CREATE ROLE marker_drift_role")
        sql("GRANT USAGE ON SCHEMA sahool_platform_control TO marker_drift_role")
        apply(revoke=True, error="unexpected platform control schema privilege")
        sql("REVOKE ALL ON SCHEMA sahool_platform_control FROM marker_drift_role")
        sql("GRANT UPDATE ON TABLE sahool_platform_control.imagery_phase TO marker_drift_role")
        apply(revoke=True, error="unexpected platform control table privilege")
        sql("REVOKE ALL ON TABLE sahool_platform_control.imagery_phase FROM marker_drift_role")
        sql("ALTER TABLE sahool_platform_control.imagery_phase OWNER TO marker_drift_role")
        apply(revoke=True, error="unexpected platform control table owner")
        sql("ALTER TABLE sahool_platform_control.imagery_phase OWNER TO fixture_owner")
        apply(revoke=True)
        check_phase(True)
    finally:
        run("pg_ctl", "-D", data, "-m", "fast", "-w", "stop")
