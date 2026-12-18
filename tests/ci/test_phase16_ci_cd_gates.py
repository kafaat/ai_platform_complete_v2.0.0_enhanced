from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_ci_gate_assets_are_present_and_wired() -> None:
    result = subprocess.run(
        ["python3", "scripts/ci/validate_ci_gates.py", "--root", str(ROOT)],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_local_quality_gate_invokes_blocking_gates() -> None:
    script = (ROOT / "scripts/ci/local_quality_gate.sh").read_text(encoding="utf-8")
    required = [
        "scripts/production_validation_gate.sh",
        "scripts/security_audit.sh",
        "scripts/observability/validate_observability_assets.py",
        "scripts/deploy/validate_helm_readiness.py",
        "scripts/release/validate_release_package.py",
        "scripts/migrations/validate_migration_manifest.py",
        "pytest",
        "py_compile",
    ]
    for token in required:
        assert token in script


def test_production_workflow_has_no_soft_failures() -> None:
    workflow = (ROOT / ".github/workflows/sahool-production-gates.yml").read_text(encoding="utf-8")
    assert "continue-on-error: true" not in workflow, "بوّابةٌ لا تحجب تُقرأ حراسةً وهي تقرير"
    assert "pull_request_target" not in workflow, (
        "يشتغل بأسرار المستودع على شيفرة الفرع الوارد — تصعيد صلاحيّة"
    )
    assert "permissions:" in workflow
    assert "contents: read" in workflow


def test_release_builder_tracks_ci_assets() -> None:
    builder = (ROOT / "scripts/release/build_release_bundle.py").read_text(encoding="utf-8")
    for token in [
        "scripts/ci/validate_ci_gates.py",
        "scripts/ci/local_quality_gate.sh",
        ".github/workflows/sahool-production-gates.yml",
        "scripts/migrations/validate_migration_manifest.py",
    ]:
        assert token in builder


def test_workflow_shell_blocks_are_bash_syntax_checked() -> None:
    from scripts.ci.validate_ci_gates import validate_workflow_shell_blocks

    broken = """
name: Broken
jobs:
  scan:
    steps:
      - name: bad shell
        run: |
          if bad_event="pull_request""_target"
          if grep -R bad .github/workflows; then
            exit 1
          fi
"""
    errors = validate_workflow_shell_blocks(broken)
    assert errors, "broken GitHub Actions shell blocks must fail static CI validation"


def test_chaos_harness_does_not_hide_e2e_or_outbox_failures() -> None:
    script = (ROOT / "scripts/chaos/run_chaos_tests.sh").read_text(encoding="utf-8")
    assert "e2e_field_imagery_ai.sh || true" not in script
    assert "outbox_reliability_check.sh || true" not in script
    assert "bash scripts/recovery/recovery_smoke.sh" in script


def test_live_runtime_job_stays_isolated_and_cleans_only_attempted_stacks():
    import yaml

    workflow = ROOT / ".github/workflows/sahool-production-gates.yml"
    jobs = yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"]
    job = jobs["runtime-stack-e2e-chaos"]
    assert "github.event_name == 'workflow_dispatch'" in job["if"]
    assert "vars.RUN_LIVE_RUNTIME_TESTS == 'true'" in job["if"]
    assert job["env"]["SAHOOL_ENV"] == "test"
    assert job["env"]["BASE_URL"] == "https://localhost"
    assert "github.run_attempt" in job["env"]["COMPOSE_PROJECT_NAME"]
    steps = {step.get("name"): step for step in job["steps"]}
    start = steps["Start Docker Compose runtime"]["run"]
    assert start.index("config --quiet") < start.index("attempted=true") < start.index("up -d")
    remaining = steps["Start remaining Compose services"]["run"]
    assert remaining.index("up -d") < remaining.index("nginx/ssl/fullchain.pem")
    assert "CURL_CA_BUNDLE=%s\\nSSL_CERT_FILE=%s\\n" in remaining
    assert "steps.runtime.outputs.attempted == 'true'" in steps["Stop runtime"]["if"]
    names = list(steps)
    field = names.index("Create isolated field and owner")
    legacy = names.index("Verify legacy RAG parity in the isolated stack")
    profile = names.index("Start admitted retrieval profile in the isolated stack")
    assert field < names.index("Runtime smoke")
    assert (
        names.index("Restore reviewed test collections")
        < names.index("Start remaining Compose services")
        < legacy
        < profile
    )
    assert profile < names.index("Field imagery AI E2E") < names.index("Chaos and recovery")
    assert "rag_live_parity_receipt_guard.py" in steps[names[legacy]]["run"]
    assert "sahool_agri_kb" in steps[names[legacy]]["run"]
    assert "docker-compose.rag-profile.yml" in steps[names[profile]]["run"]
    assert "rag_operational_ready(status)" in steps[names[profile]]["run"]


def test_chaos_requires_each_outage_and_recovers_on_failure(tmp_path):
    import os
    import shutil

    for directory in ("scripts", "scripts/recovery", "bin"):
        (tmp_path / directory).mkdir(exist_ok=True)
    shutil.copy(ROOT / "scripts/chaos/run_chaos_tests.sh", tmp_path / "chaos.sh")
    for name in ("scripts/runtime_smoke.sh", "scripts/recovery/recovery_smoke.sh"):
        (tmp_path / name).write_text("exit 0\n", encoding="utf-8")
    services = [
        "sahool-redis",
        "sahool-nats",
        "sahool-raster-service",
        "sahool-rag-retrieval",
        "sahool-knowledge-graph",
        "sahool-ai-agronomist",
    ]
    (tmp_path / "services").write_text("\n".join(services) + "\n", encoding="utf-8")
    docker = tmp_path / "bin/docker"
    docker.write_text(
        """#!/bin/bash
shift
case "$1" in
  ps) if [[ "$*" == *--services* ]]; then
        if [[ "$CASE" == missing ]]; then tail -n +2 services
        elif [[ -e stopped && "$CASE" != still_running ]]; then grep -vxF "$(cat stopped)" services
        else cat services; fi
      fi ;;
  stop) echo stop >> calls
        echo "$2" > stopped
        if [[ "$CASE" == stop_failed ]]; then exit 9; fi ;;
  up) echo restore >> calls
      if [[ "$CASE" != not_restored ]]; then rm -f stopped; fi ;;
esac
exit 0
""",
        encoding="utf-8",
    )
    docker.chmod(0o700)
    curl = tmp_path / "bin/curl"
    curl.write_text(
        """#!/bin/bash
case "${!#}" in
  */ai-agronomist/*) owner=sahool-ai-agronomist ;;
  */raster/*) owner=sahool-raster-service ;;
  */rag/*) owner=sahool-rag-retrieval ;;
  */knowledge-graph/*) owner=sahool-knowledge-graph ;;
  *) exit 2 ;;
esac
if [[ "$CASE" == outage_timeout ]]; then exit 28; fi
if [[ -e stopped && "$(cat stopped)" == "$owner" && "$CASE" != false_outage ]]; then
  printf 503
else
  printf 200
fi
""",
        encoding="utf-8",
    )
    curl.chmod(0o700)
    for case in (
        "missing",
        "still_running",
        "stop_failed",
        "not_restored",
        "outage_timeout",
        "false_outage",
        "ok",
    ):
        (tmp_path / "calls").write_text("", encoding="utf-8")
        (tmp_path / "stopped").unlink(missing_ok=True)
        result = subprocess.run(
            ["bash", "chaos.sh"],
            cwd=tmp_path,
            env={"PATH": f"{tmp_path}/bin:{os.defpath}", "CASE": case, "CHAOS_WAIT_SECONDS": "0"},
            capture_output=True,
            timeout=10,
        )
        calls = (tmp_path / "calls").read_text(encoding="utf-8").splitlines()
        assert (result.returncode == 0) == (case == "ok"), case
        if case == "ok":
            assert calls == ["stop", "restore"] * len(services)
        elif case != "missing":
            assert "restore" in calls
