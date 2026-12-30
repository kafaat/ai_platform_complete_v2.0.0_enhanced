"""Execute backup shell control flow with isolated fake PostgreSQL clients."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def environment(tmp_path):
    binary = tmp_path / "bin"
    binary.mkdir()
    scripts = {
        "postgres": 'echo "${TEST_SERVER_VERSION:-postgres (PostgreSQL) 16.9 (Debian 16.9-1.pgdg110+1)}"\n',
        "curl": 'cat >> "$TEST_METRICS"\n',
        "psql": "echo 0\n",
        "pg_verifybackup": 'test -f "$1/backup_manifest"\n',
        "pg_dump": 'for arg in "$@"; do case "$arg" in --file=*) printf dump > "${arg#--file=}";; esac; done\n',
        "pg_restore": 'echo "; archive catalog"\n',
        "pg_basebackup": 'for arg in "$@"; do case "$arg" in --pgdata=*) dest="${arg#--pgdata=}";; esac; done\nmkdir "$dest"\nprintf 16 > "$dest/PG_VERSION"\nprintf manifest > "$dest/backup_manifest"\n',
    }
    for name, script in scripts.items():
        p = binary / name
        p.write_text("#!/bin/bash\nset -eu\n" + script, encoding="utf-8")
        p.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{binary}:{os.environ['PATH']}",
        "BACKUP_DIR": str(tmp_path / "backups"),
        "TEST_METRICS": str(tmp_path / "metrics"),
    }
    env.pop("AWS_ACCESS_KEY_ID", None)
    env.pop("RECOVERY_PG_MAJOR", None)
    env.pop("TEST_SERVER_VERSION", None)
    return env


def run(script, *args, env):
    return subprocess.run(
        ["bash", str(ROOT / "scripts" / script), *map(str, args)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_empty_cleanup_and_full_job_succeed(environment):
    result = run("backup_postgres.sh", "cleanup", env=environment)
    assert result.returncode == 0, result.stderr
    assert "Deleted 0" in result.stderr
    result = run("backup_postgres.sh", "full", env=environment)
    assert result.returncode == 0, result.stderr
    assert 'sahool_backup_success{type="full"} 1' in Path(environment["TEST_METRICS"]).read_text(
        encoding="utf-8"
    )


def test_cleanup_failure_cannot_report_overall_success(environment):
    environment["RETENTION_DAYS_LOCAL"] = "invalid"
    result = run("backup_postgres.sh", "full", env=environment)
    assert result.returncode != 0
    metrics = Path(environment["TEST_METRICS"]).read_text(encoding="utf-8")
    assert 'sahool_backup_success{type="full"} 0' in metrics
    assert 'sahool_backup_success{type="full"} 1' not in metrics, (
        "success belongs after every required stage"
    )


def test_wal_same_segment_replay_and_collision(environment, tmp_path):
    source = tmp_path / "segment"
    source.write_bytes(b"first segment")
    filename = "000000010000000000000001"
    assert (
        run("backup_postgres.sh", "wal_archive", source, filename, env=environment).returncode == 0
    )
    assert (
        run("backup_postgres.sh", "wal_archive", source, filename, env=environment).returncode == 0
    )
    source.write_bytes(b"different segment")
    assert (
        run("backup_postgres.sh", "wal_archive", source, filename, env=environment).returncode != 0
    )
    assert (Path(environment["BACKUP_DIR"]) / "wal" / filename).read_bytes() == b"first segment"


def test_wal_path_traversal_rejected(environment, tmp_path):
    source = tmp_path / "segment"
    source.write_bytes(b"data")
    assert (
        run("backup_postgres.sh", "wal_archive", source, "../outside", env=environment).returncode
        != 0
    )


def test_physical_base_and_pg16_recovery_prepare(environment, tmp_path):
    result = run("backup_postgres.sh", "base", env=environment)
    assert result.returncode == 0, result.stderr
    base = next((Path(environment["BACKUP_DIR"]) / "base").glob("base_*"))
    wal = Path(environment["BACKUP_DIR"]) / "wal"
    target = tmp_path / "recovery"
    args = (
        "--pitr",
        base,
        "--target-dir",
        target,
        "--wal-dir",
        wal,
        "--target-time",
        "2026-09-13T13:00:00.123456+03:00",
    )
    assert run("restore_postgres.sh", *args, "--dry-run", env=environment).returncode == 0
    assert not target.exists(), "dry run must not prepare a data directory"
    result = run("restore_postgres.sh", *args, env=environment)
    assert result.returncode == 0, result.stderr
    assert (target / "recovery.signal").is_file()
    assert "recovery_target_time = '2026-09-13 10:00:00.123456+00'" in (
        target / "postgresql.auto.conf"
    ).read_text(encoding="utf-8")
    assert "recovery_target_action = 'pause'" in (target / "postgresql.auto.conf").read_text(
        encoding="utf-8"
    )
    assert run("restore_postgres.sh", *args, env=environment).returncode != 0


def _physical_base(tmp_path, major: str):
    base = tmp_path / f"base_{major}"
    base.mkdir()
    (base / "PG_VERSION").write_text(major, encoding="utf-8")
    (base / "backup_manifest").write_text("manifest", encoding="utf-8")
    wal = tmp_path / "wal"
    wal.mkdir(exist_ok=True)
    return (
        "--pitr",
        base,
        "--target-dir",
        tmp_path / f"recovery_{major}",
        "--wal-dir",
        wal,
        "--target-time",
        "2026-09-13T10:00:00Z",
        "--dry-run",
    )


def test_recovery_prepare_accepts_the_deployed_major_not_only_16(environment, tmp_path):
    """The Compose v9 database is PostgreSQL 15; a hardcoded 16 refused its every base."""
    for major in ("15", "16"):
        environment["TEST_SERVER_VERSION"] = (
            f"postgres (PostgreSQL) {major}.8 (Debian {major}.8-1.pgdg110+1)"
        )
        result = run("restore_postgres.sh", *_physical_base(tmp_path, major), env=environment)
        assert result.returncode == 0, (major, result.stderr)


@pytest.mark.parametrize(
    "banner",
    [
        "postgres (PostgreSQL) 15.8 (Debian 15.8-1.pgdg110+16)",
        "unknown build 16",
        # A pre-release, or a number glued to other text, is not the released major.
        "postgres (PostgreSQL) 16beta1",
        "postgres (PostgreSQL) 16.9-custom",
    ],
)
def test_recovery_does_not_confuse_a_build_suffix_with_the_server_major(
    environment, tmp_path, banner
):
    environment["TEST_SERVER_VERSION"] = banner
    result = run("restore_postgres.sh", *_physical_base(tmp_path, "16"), env=environment)
    assert result.returncode != 0
    assert "majors must match" in result.stderr or "Cannot identify" in result.stderr


def test_recovery_prepare_refuses_a_major_mismatch_or_an_undeployed_major(environment, tmp_path):
    mismatch = {**environment, "RECOVERY_PG_MAJOR": "16"}
    result = run("restore_postgres.sh", *_physical_base(tmp_path, "15"), env=mismatch)
    assert result.returncode != 0
    assert "majors must match" in result.stderr
    result = run("restore_postgres.sh", *_physical_base(tmp_path, "13"), env=environment)
    assert result.returncode != 0
    assert "supported majors" in result.stderr


def test_logical_dump_is_not_accepted_as_physical_base(environment, tmp_path):
    dump = tmp_path / "logical.dump"
    dump.write_bytes(b"dump")
    assert run("restore_postgres.sh", "--pitr", dump, env=environment).returncode != 0


def test_logical_restore_propagates_verification_failure(environment, tmp_path):
    dump = tmp_path / "logical.dump"
    dump.write_bytes(b"dump")
    client = tmp_path / "bin" / "psql"
    client.write_text("#!/bin/bash\necho verification-failed >&2\nexit 3\n", encoding="utf-8")
    result = run("restore_postgres.sh", dump, "--force", env=environment)
    assert result.returncode == 3
    assert "verification-failed" in result.stderr


# ─── DATA-01: the off-host copy is part of success only when the contract says so ───
def _with_aws(environment, script: str):
    aws = Path(environment["PATH"].split(":")[0]) / "aws"
    aws.write_text("#!/bin/bash\nset -eu\n" + script, encoding="utf-8")
    aws.chmod(0o755)
    environment["AWS_ACCESS_KEY_ID"] = "test-key-id"
    return environment


def _old_dump(environment) -> Path:
    full = Path(environment["BACKUP_DIR"]) / "full"
    full.mkdir(parents=True, exist_ok=True)
    old = full / "sahool_old.dump"
    old.write_text("old", encoding="utf-8")
    stale = 1_600_000_000
    os.utime(old, (stale, stale))
    return old


def _metrics(environment) -> str:
    return Path(environment["TEST_METRICS"]).read_text(encoding="utf-8")


def test_required_remote_copy_upload_failure_fails_the_job_and_skips_cleanup(environment):
    env = _with_aws(environment, "exit 9\n")
    env["BACKUP_REMOTE_MODE"] = "required"
    old = _old_dump(env)
    result = run("backup_postgres.sh", "full", env=env)
    assert result.returncode != 0, result.stderr
    metrics = _metrics(env)
    assert 'sahool_backup_success{type="full"} 0' in metrics
    assert 'sahool_backup_success{type="full"} 1' not in metrics, (
        "a failed off-host copy must not publish backup success"
    )
    assert 'sahool_backup_local_success{type="full"} 1' in metrics
    assert old.exists(), "retention cleanup must not run when the required copy is missing"
    assert len(list(old.parent.glob("sahool_2*.dump"))) == 1, "the new local archive is kept"


def test_required_remote_copy_without_client_or_credentials_fails(environment):
    environment["BACKUP_REMOTE_MODE"] = "required"
    old = _old_dump(environment)
    result = run("backup_postgres.sh", "full", env=environment)
    assert result.returncode != 0
    assert "required" in result.stderr
    assert 'sahool_backup_success{type="full"} 1' not in _metrics(environment), (
        "a failed off-host copy must not publish backup success"
    )
    assert old.exists()


def test_required_remote_copy_read_back_mismatch_fails(environment):
    env = _with_aws(environment, 'case "$1" in s3) exit 0;; s3api) echo 1;; esac\n')
    env["BACKUP_REMOTE_MODE"] = "required"
    old = _old_dump(env)
    result = run("backup_postgres.sh", "full", env=env)
    assert result.returncode != 0
    assert "read-back mismatch" in result.stderr
    assert old.exists()


def test_required_remote_copy_verified_allows_cleanup_and_success(environment):
    # The fake dump is the four bytes "dump".
    env = _with_aws(environment, 'case "$1" in s3) exit 0;; s3api) echo 4;; esac\n')
    env["BACKUP_REMOTE_MODE"] = "required"
    old = _old_dump(env)
    result = run("backup_postgres.sh", "full", env=env)
    assert result.returncode == 0, result.stderr
    assert 'sahool_backup_success{type="full"} 1' in _metrics(env)
    assert not old.exists()


def test_local_mode_keeps_the_declared_best_effort_upload(environment):
    env = _with_aws(environment, "exit 9\n")
    old = _old_dump(env)
    result = run("backup_postgres.sh", "full", env=env)
    assert result.returncode == 0, result.stderr
    metrics = _metrics(env)
    assert 'sahool_backup_s3_upload_success{type="full"} 0' in metrics
    assert 'sahool_backup_success{type="full"} 1' in metrics
    assert not old.exists()


def test_an_unknown_remote_mode_is_refused_before_any_work(environment):
    environment["BACKUP_REMOTE_MODE"] = "remote"
    result = run("backup_postgres.sh", "full", env=environment)
    assert result.returncode == 2
    assert not (Path(environment["BACKUP_DIR"]) / "full").exists()
