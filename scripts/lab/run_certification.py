"""Run the restricted-role certification steps of the CI Integration Tests job.

The steps are read from .github/workflows/ci.yml at run time, not copied: every step
of the jobs in ``JOBS`` from ``FIRST_STEP`` on is
executed as CI executes it (``bash -eo pipefail`` on the step's own ``run`` text, with
exactly the step's ``env``), so the lab cannot drift from CI. Only three things differ:

* ``pytest`` on PATH is a shim that runs the lab venv's pytest and adds a per-call
  ``--junitxml`` and log, so each pytest call in a step is its own suite in the evidence;
* the environment run.sh exported for the shared suite (TEST_*, *_CERTIFICATION_REQUIRED,
  PG*, JWT_SECRET) is removed first, because in CI a step sees only its own env;
* a step's relative ``COVERAGE_FILE`` is written into the evidence directory, not the
  checkout, so the appended coverage data does not leave the worktree dirty.

Each job ends with Codecov reporting (the first also with a narrowly validated raster
evidence upload), starting at ``COVERAGE_EXPORT_STEP``. The lab retains JUnit and evidence locally, so it
does not replay these remote uploads. It refuses any other step after the boundary:
a certification command cannot hide behind the reports.

A step is refused, not approximated, when the lab cannot run it as written: it uses an
action (``uses``), a GitHub expression (``${{``), a ``shell``/``working-directory``/``if``
override, or has no ``run``. After the steps, the flags of every restricted role the
steps connect as are read from pg_roles; rolsuper or rolbypassrls true is a failure.

Usage: python scripts/lab/run_certification.py <evidence dir> <venv python>
Writes <evidence dir>/certification_steps.json, consumed by write_evidence.py.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import yaml

CI_WORKFLOW = Path(".github/workflows/ci.yml")
# In CI each job has its own database. The lab runs them one after the other on one database,
# so the role step, which every job starts with, is run once.
JOBS = ("integration-tests", "integration-certifications-late")
GENERAL_JOB = "integration-general"
SHARED_RUN = "pytest -v -m integration --tb=short"
FIRST_STEP = "Create restricted application role for RLS certification"
UNSUPPORTED_KEYS = ("uses", "shell", "working-directory", "if", "with")
COVERAGE_EXPORT_STEP = "Export live auth coverage with Git-relative paths"
RASTER_EVIDENCE_UPLOAD_STEP = "Preserve raster PostgreSQL certification evidence"
_REPORTING_ARGV = (
    ["python", "-m", "coverage", "xml"],
    ["python", "scripts/ci/codecov_coverage_guard.py"],
)
_STRIP_PREFIXES = ("TEST_", "PG", "IRR_F01_")

SHIM = """#!/usr/bin/env bash
# Lab pytest shim: the CI command line unchanged, plus a JUnit report and log per call.
set -uo pipefail
n=$(( $(cat "$LAB_CERT_COUNTER") + 1 ))
echo "$n" >"$LAB_CERT_COUNTER"
stem=call
for a in "$@"; do case "$a" in *.py) stem="$(basename "$a" .py)" ;; esac; done
name="${LAB_CERT_PREFIX}_${n}_${stem}"
printf '%s\\t%s\\n' "$name" "pytest $*" >>"$LAB_CERT_CALLS"
"$LAB_VENV_PYTHON" -m pytest -p no:cacheprovider "$@" \\
  --junitxml="$LAB_CERT_OUT/$name.junit.xml" 2>&1 | tee "$LAB_CERT_OUT/$name.log"
exit "${PIPESTATUS[0]}"
"""


def certification_steps(workflow: Path = CI_WORKFLOW) -> list[dict]:
    """Return the CI certification steps, from FIRST_STEP on, validated as runnable.

    The shared run belongs to GENERAL_JOB and run.sh executes it. A second copy, or none, means
    the workflow is not the one this file was written for.
    """
    doc = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    shared = [
        job
        for job, body in doc["jobs"].items()
        for s in body.get("steps") or []
        if (s.get("run") or "").strip() == SHARED_RUN
    ]
    if shared != [GENERAL_JOB]:
        raise SystemExit(f"LAB_CI_STEPS_UNREADABLE: shared '{SHARED_RUN}' step in jobs {shared}")
    selected: list[dict] = []
    for job in JOBS:
        steps = _job_steps(doc, job)
        if selected and steps[0] != selected[0]:
            raise SystemExit(f"LAB_CI_STEPS_UNREADABLE: {job}: another '{FIRST_STEP}' step")
        selected += steps[1:] if selected else steps
    return selected


def _job_steps(doc: dict, job: str) -> list[dict]:
    """The certification steps of one job, up to its reports, each runnable as written."""
    if job not in doc["jobs"]:
        raise SystemExit(f"LAB_CI_STEPS_UNREADABLE: no job {job}")
    steps = doc["jobs"][job]["steps"]
    first = [i for i, s in enumerate(steps) if s.get("name") == FIRST_STEP]
    if len(first) != 1:
        raise SystemExit(f"LAB_CI_STEPS_UNREADABLE: {job}: {len(first)} '{FIRST_STEP}' steps")
    selected = steps[first[0] :]
    boundary = [i for i, s in enumerate(selected) if s.get("name") == COVERAGE_EXPORT_STEP]
    if boundary:
        for step in selected[boundary[0] :]:
            supported = (
                _is_raster_evidence_upload(step)
                if step.get("name") == RASTER_EVIDENCE_UPLOAD_STEP
                else _is_coverage_reporting(step)
            )
            if not supported:
                name = step.get("name", step.get("uses", "<unnamed>"))
                raise SystemExit(f"LAB_CI_STEP_UNSUPPORTED: {name}: not a supported report step")
        selected = selected[: boundary[0]]
    if len(selected) < 2:
        raise SystemExit(f"LAB_CI_STEPS_UNREADABLE: {job}: no certification steps")
    for step in selected:
        name = step.get("name", "<unnamed>")
        bad = [k for k in UNSUPPORTED_KEYS if k in step]
        if bad or not step.get("run") or not step.get("name"):
            raise SystemExit(f"LAB_CI_STEP_UNSUPPORTED: {name}: keys {bad or 'missing run/name'}")
        if "${{" in json.dumps(step):
            raise SystemExit(f"LAB_CI_STEP_UNSUPPORTED: {name}: GitHub expression")
    return selected


def _is_raster_evidence_upload(step: dict) -> bool:
    """Allow only a pinned upload of the raster receipt directory after execution."""
    return (
        set(step) == {"name", "if", "uses", "with"}
        and step.get("name") == RASTER_EVIDENCE_UPLOAD_STEP
        and step.get("if") == "always()"
        and re.fullmatch(r"actions/upload-artifact@[0-9a-f]{40}", str(step.get("uses", "")))
        is not None
        and step.get("with")
        == {
            "name": "raster-live-pg-${{ github.run_id }}-${{ github.run_attempt }}",
            "path": "${{ runner.temp }}/raster-live-pg/",
            "if-no-files-found": "error",
            "retention-days": 14,
        }
    )


def _is_coverage_reporting(step: dict) -> bool:
    """An export, path-guard or pinned Codecov upload step that runs no pytest."""
    run = step.get("run") or ""
    if not isinstance(run, str):
        return False
    if pytest_calls(run):
        return False
    if "uses" in step:
        return set(step) <= {"uses", "with"} and str(step["uses"]).startswith(
            "codecov/codecov-action@"
        )
    # A report is one command, not a shell program whose first command reports.
    # Refuse shell composition and expansions before parsing its exact argv prefix.
    if set(step) - {"name", "run"} or re.search(r"[;&|<>()`$\r\n]", run.strip()):
        return False
    try:
        argv = shlex.split(run)
    except ValueError:
        return False
    return any(argv[: len(prefix)] == prefix for prefix in _REPORTING_ARGV)


def pytest_calls(run: str) -> list[str]:
    """The pytest command lines of a step's run text (continuations joined)."""
    joined = re.sub(r"\\\n\s*", " ", run)
    return [m.group(0).strip() for m in re.finditer(r"(?<![\w-])pytest\b[^\n]*", joined)]


def restricted_roles(steps: list[dict]) -> list[str]:
    roles = set()
    for step in steps:
        env = {str(k): str(v) for k, v in (step.get("env") or {}).items()}
        if env.get("APP_ROLE"):
            roles.add(env["APP_ROLE"])
        url = env.get("TEST_DATABASE_URL", "")
        if url.startswith("postgresql://") and urlsplit(url).username:
            roles.add(urlsplit(url).username)
    return sorted(roles)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:48].rstrip("_")


def _base_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(_STRIP_PREFIXES)
        and not k.endswith("_CERTIFICATION_REQUIRED")
        and k != "JWT_SECRET"
    }


def _role_flags(role: str) -> dict:
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", role):
        return {"role": role, "exists": False, "raw": "unsafe role name", "ok": False}
    env = {**_base_env(), "PGPASSWORD": os.environ["LAB_PG_PASSWORD"]}
    sql = (
        "SELECT rolsuper::text || ':' || rolbypassrls::text || ':' || rolinherit::text"
        f" || ':' || rolcanlogin::text FROM pg_roles WHERE rolname = '{role}'"
    )
    cmd = ["psql", "-X", "-h", "127.0.0.1", "-p", os.environ["LAB_PG_PORT"]]
    cmd += ["-U", os.environ["LAB_PG_USER"], "-d", os.environ["LAB_PG_DB"], "-Atc", sql]
    raw = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", env=env, check=False
    ).stdout.strip()
    parts = raw.split(":") if raw else []
    if len(parts) != 4:
        return {"role": role, "exists": False, "raw": raw, "ok": False}
    sup, bypass, inherit, login = (p == "true" for p in parts)
    return {
        "role": role,
        "exists": True,
        "rolsuper": sup,
        "rolbypassrls": bypass,
        "rolinherit": inherit,
        "rolcanlogin": login,
        "ok": not sup and not bypass,
    }


def main(out_dir: str, venv_python: str) -> int:
    out = Path(out_dir).resolve()
    steps = certification_steps()
    bin_dir = out / "cert_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "pytest"
    shim.write_text(SHIM, encoding="utf-8")
    shim.chmod(0o755)
    counter = out / ".cert_counter"
    results = []
    for index, step in enumerate(steps, start=1):
        prefix = f"cert{index:02d}"
        calls_file = out / f"{prefix}.calls.tsv"
        calls_file.write_text("", encoding="utf-8")
        counter.write_text("0", encoding="utf-8")
        step_env = {str(k): str(v) for k, v in (step.get("env") or {}).items()}
        coverage_env = {}
        if step_env.get("COVERAGE_FILE") and not Path(step_env["COVERAGE_FILE"]).is_absolute():
            coverage_env["COVERAGE_FILE"] = str(out / step_env["COVERAGE_FILE"])
        env = {
            **_base_env(),
            **step_env,
            **coverage_env,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "LAB_VENV_PYTHON": venv_python,
            "LAB_CERT_OUT": str(out),
            "LAB_CERT_PREFIX": prefix,
            "LAB_CERT_COUNTER": str(counter),
            "LAB_CERT_CALLS": str(calls_file),
        }
        log = out / f"{prefix}_{_slug(step['name'])}.step.log"
        start = time.monotonic()
        with log.open("w", encoding="utf-8") as fh:
            rc = subprocess.run(
                ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
                env=env,
                stdout=fh,
                stderr=subprocess.STDOUT,
                check=False,
            ).returncode
        seconds = round(time.monotonic() - start, 1)
        calls = [
            dict(zip(("suite", "command"), line.split("\t", 1), strict=True))
            for line in calls_file.read_text(encoding="utf-8").splitlines()
            if line
        ]
        calls_file.unlink()
        results.append(
            {
                "index": index,
                "ci_step": step["name"],
                "env_keys": sorted(step_env),
                "certification_switches": {
                    k: v for k, v in step_env.items() if k.endswith("_CERTIFICATION_REQUIRED")
                },
                "ci_pytest_calls": pytest_calls(step["run"]),
                "pytest_suites": calls,
                "rc": rc,
                "seconds": seconds,
                "log": log.name,
            }
        )
        print(f"{prefix} rc={rc} seconds={seconds} {step['name']}", flush=True)
    counter.unlink(missing_ok=True)
    roles = [_role_flags(role) for role in restricted_roles(steps)]
    doc = {
        "source": f"{CI_WORKFLOW} jobs {' + '.join(JOBS)}: steps from '{FIRST_STEP}', read at run time",
        "steps": results,
        "restricted_roles": roles,
        "ok": bool(results)
        and all(r["rc"] == 0 for r in results)
        and bool(roles)
        and all(r["ok"] for r in roles),
    }
    (out / "certification_steps.json").write_text(
        json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for role in roles:
        print(f"role {role['role']}: {role}", flush=True)
    return 0 if doc["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
