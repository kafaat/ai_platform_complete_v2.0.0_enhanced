"""W07/W08: prove both structural steps would invoke the gate and propagate its failure."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

CI = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
GATES = {
    "service-feature-ui-contract-gate": "python scripts/ci/service_feature_ui_contract_gate.py --check",
    "endpoint-ui-coverage-gate": "python scripts/ci/endpoint_ui_coverage_gate.py",
}

pytestmark = pytest.mark.unit


def _workflow():
    # BaseLoader preserves the Actions key 'on' instead of converting it to True.
    return yaml.load(CI.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _commands(workflow):
    assert "pull_request" in workflow["on"]
    assert not workflow["on"]["pull_request"], "the gates must run on every PR"
    job = workflow["jobs"]["structural-lint"]
    assert "if" not in job and job.get("continue-on-error", "false") == "false"
    commands = []
    for step in job["steps"]:
        if step.get("name") not in GATES:
            continue
        assert "if" not in step and step.get("continue-on-error", "false") == "false"
        assert step.get("shell", "bash") == "bash"
        assert step.get("run", "").strip() == GATES[step["name"]]
        commands.append(step["run"].strip())
    assert commands == list(GATES.values())
    return commands


@pytest.mark.parametrize("name", GATES)
def test_c04_gate_is_invoked_and_failure_is_blocking(name, tmp_path):
    commands = _commands(_workflow())
    # Only execute the exact allowlisted command in an empty directory with a
    # recording interpreter. Never execute arbitrary PR shell code or re-run scans.
    interpreter = tmp_path / "python"
    interpreter.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > called\nexit 37\n', encoding="utf-8")
    interpreter.chmod(0o700)
    result = subprocess.run(
        [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-eo",
            "pipefail",
            "-c",
            commands[list(GATES).index(name)],
        ],
        cwd=tmp_path,
        env={"PATH": os.fspath(tmp_path)},
        check=False,
    )
    assert (tmp_path / "called").read_text(encoding="utf-8").splitlines() == GATES[name].split()[1:]
    assert result.returncode == 37


@pytest.mark.parametrize("name", GATES)
@pytest.mark.parametrize(
    "mutation", ["comment", "echo", "skip", "allow-failure", "masked", "delete"]
)
def test_c04_noop_with_gate_name_is_detected(name, mutation):
    workflow = _workflow()
    steps = workflow["jobs"]["structural-lint"]["steps"]
    step = next(s for s in steps if s.get("name") == name)
    if mutation == "delete":
        steps.remove(step)
    elif mutation == "comment":
        step["run"] = "true # " + GATES[name]
    elif mutation == "echo":
        step["run"] = "echo " + GATES[name]
    elif mutation == "masked":
        step["run"] = GATES[name] + " || true"
    elif mutation == "skip":
        step["if"] = "false"
    else:
        step["continue-on-error"] = "true"
    with pytest.raises(AssertionError):
        _commands(workflow)
