"""The real-scanner fixture controls must remain a blocking workflow step."""

from __future__ import annotations

import copy
import importlib.util
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]


def _guard():
    spec = importlib.util.spec_from_file_location(
        "_secret_history_guard", ROOT / "scripts/ci/secret_history_scan_guard.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_current_secret_history_workflow_keeps_real_fixture_controls_blocking():
    assert _guard().main() == 0


@pytest.mark.parametrize(
    "weakening",
    [
        "conditional",
        "continue_on_error",
        "echo_only",
        "swallow_exit",
        "before_scanner",
        "job_conditional",
        "job_continue_on_error",
    ],
)
def test_secret_history_guard_rejects_weakened_fixture_control_execution(
    tmp_path, monkeypatch, weakening
):
    guard = _guard()
    original = guard.WORKFLOW.read_text(encoding="utf-8")
    document = copy.deepcopy(yaml.safe_load(original))
    job = document["jobs"]["gitleaks-full-history"]
    steps = job["steps"]
    control = next(step for step in steps if step.get("id") == "historical-fixture-controls")
    if weakening == "conditional":
        control["if"] = "github.event_name == 'workflow_dispatch'"
    elif weakening == "continue_on_error":
        control["continue-on-error"] = True
    elif weakening == "echo_only":
        control["run"] = "echo python scripts/ci/gitleaks_fixture_guard.py"
    elif weakening == "swallow_exit":
        control["run"] += " || true"
    elif weakening == "before_scanner":
        steps.remove(control)
        steps.insert(0, control)
    elif weakening == "job_conditional":
        job["if"] = False
    elif weakening == "job_continue_on_error":
        job["continue-on-error"] = "${{ true }}"
    # Keep the original text's compatibility tokens in comments: the guard must
    # inspect execution semantics, not accept a token merely mentioned in a comment.
    mutated = yaml.safe_dump(document, sort_keys=False)
    compatibility_comments = "\n".join("# " + line for line in original.splitlines())
    path = tmp_path / "secret-history-scan.yml"
    path.write_text(mutated + "\n" + compatibility_comments + "\n", encoding="utf-8")
    monkeypatch.setattr(guard, "WORKFLOW", path)
    assert guard.main() != 0, f"workflow weakening was accepted: {weakening}"
