"""Disposable strict PostgreSQL rehearsal. Never accepts a configured DSN.

From the repository root: python tests/integration/run_owner_lab.py --proof-dir /private/results
Requires a non-root login, PostgreSQL 17 binaries, PostGIS and the platform test environment.
The private Unix socket and all grants disappear when the lab exits.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.staging import writer_cutover as cut  # noqa: E402


async def provision():
    db = await asyncpg.connect()
    try:
        if not await db.fetchval("SELECT current_user='s7admin' AND inet_server_addr() IS NULL"):
            raise RuntimeError("wrong instance")
        await db.execute("CREATE ROLE sahool_app; CREATE ROLE sahool_jobs")
        # The template gives synthetic fixture users broad reads to isolate the writer
        # property. These grants are never applied by the staging installer.
        for runtime, login in cut.LOGINS.items():
            await db.execute(f"CREATE ROLE {login} LOGIN NOINHERIT NOBYPASSRLS")
            await db.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {login}")
            for table in cut.targets(cut.records(), runtime):
                await db.execute(f"GRANT INSERT,UPDATE,DELETE ON public.{table} TO {login}")
        await cut.install(db)
    finally:
        await db.close()


def run(path, provision_only, *, on_ready=None):
    if os.geteuid() == 0:
        raise PermissionError("initdb requires an unprivileged user")
    path.mkdir(parents=True, exist_ok=True)
    for k in list(os.environ):
        if k.startswith("PG") or ("DATABASE" in k and k.endswith("_URL")):
            os.environ.pop(k)
    with tempfile.TemporaryDirectory(prefix="s7-", dir="/tmp") as socket:
        os.environ.update(
            PYTHONPATH=os.pathsep.join(
                str(p)
                for p in (
                    ROOT,
                    ROOT / "services/sahool-platform",
                    ROOT / "services/field-management-service",
                )
            ),
            PGHOST=socket,
            PGPORT="55437",
            PGDATABASE="postgres",
            PGUSER="s7admin",
            SAHOOL_OWNER_CALLS="required",
            SAHOOL_LOCAL_CUTOVER_TESTS="1",
            WRITER_PROBE_PROOF_DIR=str(path),
            PLATFORM_DB_PASSWORD=secrets.token_hex(24),
            PLATFORM_JOBS_DB_PASSWORD=secrets.token_hex(24),
        )
        data = Path(socket) / "data"

        def shell(*args, cwd=ROOT, stdin=None):
            subprocess.run(args, cwd=cwd, check=True, stdin=stdin, timeout=240)

        shell(
            "initdb",
            "-D",
            data,
            "-U",
            "s7admin",
            "--no-locale",
            "-E",
            "UTF8",
            "--auth-host=reject",
            "--auth-local=trust",
        )
        shell(
            "pg_ctl",
            "-D",
            data,
            "-l",
            Path(socket) / "pg.log",
            "-w",
            "start",
            "-o",
            f"-h '' -k {socket} -p 55437 -F",
        )
        try:
            migrations = ROOT / "migrations"
            files = [
                s.strip()
                for s in (migrations / "MANIFEST.txt").read_text(encoding="utf-8").splitlines()
                if s.strip() and not s.lstrip().startswith("#")
            ]
            plan = Path(socket) / "plan.psql"
            plan.write_text(
                "SET client_min_messages=warning;\n" + "".join("\\i " + s + "\n" for s in files),
                encoding="utf-8",
            )
            shell("psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-f", plan, cwd=migrations)
            asyncio.run(provision())
            # Re-run the existing platform bootstrap *after* the cutover to test the
            # sticky ACL in the actual order used by restart and re-provisioning.
            shell(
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
                "revoke_direct_imagery_writes=true",
                "-v",
                "allow_imagery_write_rollback=false",
                "-f",
                migrations / "helpers/provision_platform_roles.psql",
            )

            async def verify():
                result = {}
                for runtime, login in cut.LOGINS.items():
                    db = await asyncpg.connect(user=login)
                    try:
                        result[runtime] = await cut.check(db, runtime)
                        if result[runtime]["status"] != "PASS":
                            raise RuntimeError(result[runtime]["blockers"])
                    finally:
                        await db.close()
                return result

            report = dict(
                environment="private unix socket",
                manifest_entries=len(files),
                post_bootstrap=asyncio.run(verify()),
                production=False,
            )
            (path / "sahool-bootstrap-v7.json").write_text(
                json.dumps(report, indent=2) + "\n", encoding="utf-8"
            )
            if on_ready is not None:
                on_ready(path)
            if not provision_only:
                os.environ["TEST_DATABASE_URL"] = (
                    f"postgresql://sahool_platform@/postgres?host={socket}&port=55437"
                )
                shell(
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "tests/integration/test_owner_acl_pg.py",
                    "tests_v9/test_strict_service_commands_pg.py",
                    "tests_v9/test_owner_call_variants.py",
                )
        finally:
            shell("pg_ctl", "-D", data, "-m", "fast", "-w", "stop")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proof-dir", type=Path, required=True)
    parser.add_argument("--provision-only", action="store_true")
    args = parser.parse_args()
    run(args.proof_dir.resolve(), args.provision_only)
