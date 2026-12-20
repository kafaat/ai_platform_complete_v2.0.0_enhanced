"""Test files that run only when CI names them: keep every one named.

pytest.ini limits testpaths to tests_v9, so ``services/<name>/test_*.py`` runs only when a
workflow step, or a script a step calls, passes its path or its directory to pytest. On
main at 9accb437 two passing files were named by neither and so ran nowhere: supervisor-agent
``test_remote_sensing_skill_observation.py`` (12 tests) and qdrant-seed
``test_seed_claim_provenance.py`` (2). The lab also showed that removing a supervisor file
from its group went unnoticed (receipt c10-1961-v1, mutants Z04 and B4).

A directory argument covers every test file under it: Runtime Real Smoke runs
``services/edge-inference/tests`` through ``scripts/ci/runtime_real_smoke.sh``, the one job
that installs onnxruntime, which ``test_onnx_batch_contract.py`` needs.

This covers the services whose service-local files are all named today. soil-service has its
own guard (test_soil_service_tests_are_wired.py). Services left out run their tests by glob
in their own jobs (decision-service, raster-service) or were not traced here, which this
file does not claim to have measured.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
EXCLUDING = frozenset({"--ignore", "--ignore-glob", "--deselect"})
# run_group, pytest, python -m pytest, and "$PYTHON_BIN" -m pytest in scripts.
COMMAND = re.compile(r'^\s*(?:run_group|pytest|(?:python3?|"?\$\{?\w+\}?"?) -m pytest)(?:\s|$)')
SCRIPT = re.compile(r"scripts/ci/[\w.-]+\.sh")
SERVICES = (
    "ai_agronomist",
    "auth",
    "edge-inference",
    "field-segmentation",
    "guardrails-engine",
    "indicators-service",
    "knowledge-graph",
    "mcp_servers",
    "odoo-bridge",
    "qdrant-seed",
    "rag-retrieval",
    "supervisor-agent",
    "tts-service",
    "video-processor",
)


def _named(text: str) -> set[str]:
    """File and directory arguments under services/ of the supported test commands."""
    named: set[str] = set()
    for line in text.replace("\\\n", " ").splitlines():
        if not COMMAND.match(line):
            continue
        args = shlex.split(line, comments=True)
        named.update(
            arg.rstrip("/")
            for previous, arg in zip(args, args[1:], strict=False)
            if arg.startswith("services/") and previous not in EXCLUDING
        )
    return named


def _workflow_texts() -> list[str]:
    """Every step's run text, and the text of each scripts/ci/*.sh a step calls."""
    texts: list[str] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job in (workflow.get("jobs") or {}).values():
            for step in job.get("steps", []):
                run = step.get("run") or ""
                texts.append(run)
                for script in SCRIPT.findall(run):
                    if (ROOT / script).is_file():
                        texts.append((ROOT / script).read_text(encoding="utf-8"))
    return texts


def _covered(path: str, named: set[str]) -> bool:
    return any(path == arg or path.startswith(arg + "/") for arg in named)


def _workflow_named() -> set[str]:
    return set().union(*(_named(text) for text in _workflow_texts()))


@pytest.mark.parametrize("service", SERVICES)
def test_every_service_local_test_file_is_named_by_a_workflow(service: str) -> None:
    base = ROOT / "services" / service
    files = {p.relative_to(ROOT).as_posix() for p in base.rglob("test_*.py")}
    assert files, f"{service} has no test files; drop it from SERVICES"
    named = _workflow_named()
    assert sorted(f for f in files if not _covered(f, named)) == []


def test_excluded_paths_are_not_counted_as_named() -> None:
    text = (
        "pytest services/x/test_a.py --ignore services/x/test_b.py --deselect services/x/test_c.py"
    )
    assert _named(text) == {"services/x/test_a.py"}


def test_every_file_that_says_it_runs_in_live_pg_proofs_is_run_there() -> None:
    """A live proof that the job stops naming would skip silently everywhere else."""
    claims = sorted(
        p.relative_to(ROOT).as_posix()
        for p in (ROOT / "tests_v9").glob("test_*.py")
        if p.resolve() != Path(__file__).resolve()
        and 'Runs in "Live PG Proofs"' in p.read_text(encoding="utf-8")
    )
    assert "tests_v9/test_crop_sample_query_live_pg.py" in claims
    workflow = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    runs = " ".join(
        step.get("run") or ""
        for step in workflow["jobs"]["live-pg-fake-connection-proofs"]["steps"]
    ).split()
    assert [path for path in claims if path not in runs] == []
