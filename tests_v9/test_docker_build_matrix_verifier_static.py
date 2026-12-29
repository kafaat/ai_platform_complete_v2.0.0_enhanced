from __future__ import annotations

import os
import py_compile
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci import docker_build_matrix_verifier as matrix

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci" / "docker_build_matrix_verifier.py"
CHECKLIST = (
    ROOT / "docs" / "runbooks" / "DOCKER_BUILD_CHECKLIST_CRITICAL_AND_EXTENDED_SERVICES_20260710.md"
)


def test_docker_build_matrix_verifier_compiles() -> None:
    py_compile.compile(str(SCRIPT), doraise=True)


def test_verifier_uses_real_repository_dockerfile_paths() -> None:
    src = SCRIPT.read_text(encoding="utf-8")
    assert '"edge-inference": "services/edge-inference/Dockerfile.arm64"' in src
    assert '"sam2-inference/Dockerfile"' in src or "services/sam2-inference/Dockerfile" in src
    assert "discover_services" in src
    assert 'production_certified": False' in src


def test_verifier_does_not_mark_model_provisioning_verified_from_healthz_only() -> None:
    src = SCRIPT.read_text(encoding="utf-8")
    assert "artifact-present strict readiness must be run separately" in src
    assert "cannot be inferred from /healthz" in src


def test_checklist_mentions_extended_services_and_pcert_boundaries() -> None:
    text = CHECKLIST.read_text(encoding="utf-8")
    for service in [
        "raster-service",
        "weather-service",
        "edge-inference",
        "sam2-inference",
        "auth",
        "sahool-platform",
        "odoo-bridge",
    ]:
        assert service in text
    assert "P-CERT-3" in text
    assert "P-CERT-4" in text
    assert "Dockerfile.arm64" in text
    assert "production-certified" in text


@pytest.mark.parametrize(
    ("flags", "expected_exit"),
    [
        (["--skip-compose"], 1),  # Requested Trivy is missing.
        (["--skip-security"], 1),  # Requested Compose file is missing.
        (["--skip-security", "--skip-compose"], 0),
        (["--skip-security", "--skip-compose", "--skip-build"], 1),
    ],
)
def test_requested_matrix_phases_fail_closed(monkeypatch, tmp_path, flags, expected_exit):
    service = "edge-inference"
    monkeypatch.setattr(
        sys,
        "argv",
        ["verifier", "--services", service, "--compose-file", str(tmp_path / "absent.yml"), *flags],
    )
    monkeypatch.setattr(
        matrix,
        "build_service",
        lambda svc: matrix.BuildResult(svc, "Dockerfile", "pass", 1, None, None, None),
    )
    monkeypatch.setattr(
        matrix, "check_required_files", lambda svc: matrix.FileCheckResult(svc, "pass", [])
    )
    monkeypatch.setattr(
        matrix,
        "healthcheck_service",
        lambda svc, port: matrix.HealthResult(svc, "pass", 200, None, 1),
    )

    def missing_trivy(command, **kwargs):
        assert command == ["which", "trivy"]
        return 1, "", ""

    monkeypatch.setattr(matrix, "run_command", missing_trivy)
    assert matrix.main() == expected_exit


@pytest.fixture
def recording_build(tmp_path, monkeypatch):
    """Run the verifier against a real Git checkout and a recording Docker CLI."""
    for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(variable, raising=False)
    checkout = tmp_path / "source"
    checkout.mkdir()
    for service in matrix.CRITICAL_SERVICES:
        path = matrix.SERVICE_CONFIG[service]["dockerfile"]
        (checkout / path).parent.mkdir(parents=True)
        (checkout / path).write_bytes((ROOT / path).read_bytes())
    git = ["git", "-c", "user.name=Matrix", "-c", "user.email=matrix@example.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=checkout, check=True)
    subprocess.run([*git, "add", "services"], cwd=checkout, check=True)
    subprocess.run([*git, "commit", "-qm", "images", "--no-gpg-sign"], cwd=checkout, check=True)
    head = subprocess.check_output(
        [*git, "rev-parse", "HEAD"], cwd=checkout, text=True, encoding="utf-8"
    ).strip()

    log = tmp_path / "args"
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\nif [ "$1" = build ]; then printf "%s\\n" "$@" > "$BUILD_LOG"; fi\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)
    monkeypatch.setattr(matrix, "ROOT", checkout)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("BUILD_LOG", str(log))
    monkeypatch.setenv("TESTED_SHA", "compose-probe")
    monkeypatch.setenv("SAHOOL_GIT_SHA", "0" * 40)
    monkeypatch.delenv("SAHOOL_BUILD_ID", raising=False)
    return head, log


@pytest.mark.parametrize("service", matrix.CRITICAL_SERVICES)
def test_matrix_passes_checked_out_identity_to_docker(recording_build, monkeypatch, service):
    head, log = recording_build
    # Re-running the verifier after --write must still work.
    reports = matrix.ROOT / "certification/evidence"
    reports.mkdir(parents=True)
    (reports / "ci_summary.json").write_text("{}", encoding="utf-8")
    build_id = f"local-{head[:12]}"
    if service == "sam2-inference":
        build_id = "operator-123"
        monkeypatch.setenv("SAHOOL_BUILD_ID", build_id)

    assert matrix.build_service(service).build_status == "pass"
    assert log.read_text(encoding="utf-8").splitlines() == [
        "build",
        "-f",
        matrix.SERVICE_CONFIG[service]["dockerfile"],
        "-t",
        matrix.image_ref(service),
        "--build-arg",
        f"SAHOOL_GIT_SHA={head}",
        "--build-arg",
        f"SAHOOL_BUILD_ID={build_id}",
        ".",
    ]


@pytest.mark.parametrize("fault", ["dirty", "invalid-build-id"])
def test_matrix_refuses_invalid_identity_before_docker(recording_build, monkeypatch, fault):
    _, log = recording_build
    if fault == "dirty":
        (matrix.ROOT / "services/edge-inference/main.py").write_text("pass", encoding="utf-8")
    else:
        monkeypatch.setenv("SAHOOL_BUILD_ID", "bad id")
    assert matrix.build_service("edge-inference").build_status == "fail"
    assert not log.exists()
