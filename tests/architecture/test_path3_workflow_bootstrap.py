"""Guard bootstrap command contracts across the producer/signer boundary."""

import shlex
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def jobs():
    return yaml.safe_load(
        (ROOT / ".github/workflows/path3-runtime-verification.yml").read_text(encoding="utf-8")
    )["jobs"]


def test_explicit_digest_pull_overrides_the_never_policy_used_at_startup():
    producer = jobs()["runtime-producer"]
    script = next(
        step["run"]
        for step in producer["steps"]
        if step.get("name") == "Pull attested images by digest"
    )
    command = shlex.split(script.replace("\\\n", " ").splitlines()[-1])
    index = command.index("pull")
    assert command[index + 1 : index + 3] == ["--policy", "always"]
    assert set(command[index + 3 :]) == {
        "sahool-weather-service",
        "sahool-soil-service",
        "sahool-platform",
        "raster-tiler-service",
        "sahool-field-segmentation",
    }


def test_guard_and_scope_preflight_precede_registry_authentication_and_pull():
    steps = jobs()["runtime-producer"]["steps"]
    names = [s.get("name", "") for s in steps]
    guard = names.index("Fail closed on the complete PATH-3 environment contract")
    scope = names.index("Assert protected runner and immutable image policy")
    login = names.index("Authenticate registry using a run-scoped Docker configuration")
    pull = names.index("Pull attested images by digest")
    assert guard < scope < login < pull
    assert "--preflight-only" in steps[scope]["run"]
    for service in ("weather-service", "soil-service", "sahool-platform"):
        assert "--service " + service in steps[scope]["run"]


def test_signer_and_evaluator_never_extract_untrusted_tar_with_shell():
    for name in ("trusted-signer", "verify-and-evaluate"):
        steps = jobs()[name]["steps"]
        commands = "\n".join(step.get("run", "") for step in steps)
        assert "path3_evidence_bundle.py" in commands
        assert "tar -x" not in commands
        assert "sha256sum --check" not in commands
        assert "scripts/ci/install_pinned_gh_attestation_cli.sh" in commands
    signer = "\n".join(step.get("run", "") for step in jobs()["trusted-signer"]["steps"])
    assert "--predicate-type https://slsa.dev/provenance/v1" in signer
    assert "--predicate-type https://cyclonedx.org/bom" in signer


def test_run_scoped_docker_config_is_set_after_runner_assignment(tmp_path):
    producer = jobs()["runtime-producer"]
    # The runner context is unavailable in jobs.<job_id>.env (actionlint enforces it).
    assert "DOCKER_CONFIG" not in producer["env"]
    steps = producer["steps"]
    names = [step.get("name", "") for step in steps]
    index = names.index("Initialize run-scoped registry configuration")
    assert index < names.index("Authenticate registry using a run-scoped Docker configuration")
    output = tmp_path / "github-env"
    runner_temp = tmp_path / "runner temporary files"
    result = subprocess.run(
        ["bash", "-eu", "-c", steps[index]["run"]],
        env={
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_RUN_ID": "123456789",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_ENV": str(output),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert output.read_text(encoding="utf-8") == (
        f"DOCKER_CONFIG={runner_temp}/path3-docker-123456789-2\n"
    )


def test_producer_disables_implicit_compose_env_file():
    """Lab 1787-v1 found removing this key left every check green.

    `--env-file /dev/null` covers the commands that pass it; the job-level key
    also covers any later Compose call that forgets the flag.
    """
    producer = jobs()["runtime-producer"]
    assert str(producer["env"].get("COMPOSE_DISABLE_ENV_FILE")).lower() == "true"


def test_producer_registry_login_logs_out_at_job_end():
    """Lab 1787-v1: removing `logout: true` was not caught by any test.

    The run-scoped DOCKER_CONFIG lives on a self-hosted host; without logout the
    registry credential outlives the job there.
    """
    producer = jobs()["runtime-producer"]
    logins = [
        step
        for step in producer["steps"]
        if str(step.get("uses", "")).startswith("docker/login-action@")
    ]
    assert logins, "runtime-producer must authenticate to the registry explicitly"
    for step in logins:
        assert step.get("with", {}).get("logout") is True
