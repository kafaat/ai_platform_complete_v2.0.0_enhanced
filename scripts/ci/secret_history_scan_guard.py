#!/usr/bin/env python3
"""Protect the fail-closed, full-history secret scanning workflow."""

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/secret-history-scan.yml"
SCANNER_ACTION = "gitleaks/gitleaks-action@e0c47f4f8be36e29cdc102c57e68cb5cbf0e8d1e"


def fixture_control_errors(text: str) -> list[str]:
    """Check the executed step; comments or swallowed exits cannot satisfy it."""
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return ["invalid secret history workflow YAML"]
    if not isinstance(document, dict):
        return ["secret history workflow must be a mapping"]
    jobs = document.get("jobs", {})
    job = jobs.get("gitleaks-full-history", {}) if isinstance(jobs, dict) else {}
    if isinstance(job, dict) and ("if" in job or job.get("continue-on-error", False) is not False):
        return ["secret scan job must run unconditionally and block failures"]
    steps = job.get("steps", []) if isinstance(job, dict) else []
    if not isinstance(steps, list):
        return ["secret history workflow steps must be a list"]
    controls = [
        (index, step)
        for index, step in enumerate(steps)
        if isinstance(step, dict) and step.get("id") == "historical-fixture-controls"
    ]
    if len(controls) != 1:
        return ["exactly one historical-fixture-controls step is required"]
    index, control = controls[0]
    errors = []
    if "if" in control or control.get("continue-on-error", False) is not False:
        errors.append("fixture controls must run unconditionally and block failures")
    command = control.get("run")
    if not isinstance(command, str) or command.strip() != (
        "python scripts/ci/gitleaks_fixture_guard.py"
    ):
        errors.append("fixture controls must execute the real guard without swallowing its exit")
    if not any(
        isinstance(step, dict) and step.get("uses") == SCANNER_ACTION for step in steps[:index]
    ):
        errors.append("fixture controls must run after the pinned scanner action installs Gitleaks")
    return errors


def main() -> int:
    errors: list[str] = []
    text = WORKFLOW.read_text(encoding="utf-8") if WORKFLOW.is_file() else ""
    required = {
        "permissions:\n  contents: read": "least-privilege permissions",
        "actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803": "immutable Node 24 checkout action",
        "fetch-depth: 0": "complete Git history",
        "gitleaks/gitleaks-action@e0c47f4f8be36e29cdc102c57e68cb5cbf0e8d1e": "immutable Gitleaks action",
        'GITLEAKS_VERSION: "8.30.1"': "pinned scanner engine",
        'GITLEAKS_ENABLE_COMMENTS: "false"': "no pull-request write requirement",
        "schedule:": "periodic rescan",
        "id: historical-fixture-controls": "real-scanner fixture exception controls",
        "python scripts/ci/gitleaks_fixture_guard.py": "gating exact-value/path negative controls",
        "id: pr-merge-history": "supplemental PR merge-history scan",
        "if: github.event_name == 'pull_request'": "PR event scope",
        "PR_BASE_SHA: ${{ github.event.pull_request.base.sha }}": "event base commit",
        "PR_HEAD_SHA: ${{ github.event.pull_request.head.sha }}": "event head commit",
        "gitleaks git --redact --exit-code=2": "redacted, gating supplemental scanner",
        '--log-opts="--full-history --diff-merges=first-parent ${PR_BASE_SHA}..${PR_HEAD_SHA}"': "all PR parents and merge-resolution diffs",
    }
    if not text:
        errors.append(f"missing workflow: {WORKFLOW.relative_to(ROOT)}")
    for token, purpose in required.items():
        if token not in text:
            errors.append(f"missing {purpose}: {token}")
    for token in ("continue-on-error: true", "permissions: write-all", "pull_request_target:"):
        if token in text:
            errors.append(f"unsafe secret-scan workflow token: {token}")
    errors.extend(fixture_control_errors(text))
    if errors:
        print("secret history scan guard: FAILED", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    print("secret history scan guard: PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
