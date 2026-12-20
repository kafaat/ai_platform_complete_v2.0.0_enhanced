"""Test files that run only when CI names them: keep every one named.

pytest.ini limits testpaths to tests_v9, so ``services/<name>/test_*.py`` runs only when a
workflow step, or a script a step calls, passes its path or its directory to pytest. On
main at 9accb437 two passing files were named by neither and so ran nowhere: supervisor-agent
``test_remote_sensing_skill_observation.py`` (12 tests) and qdrant-seed
``test_seed_claim_provenance.py`` (2). The lab also showed that removing a supervisor file
from its group went unnoticed (receipt c10-1961-v1, mutants Z04 and B4).

A directory argument covers every test file under it: Runtime Real Smoke runs
``services/edge-inference/tests`` through ``scripts/ci/runtime_real_smoke.sh``, the one
pull_request job that installs onnxruntime, which ``test_onnx_batch_contract.py`` needs. A
script counts only where a step executes it (``bash scripts/ci/x.sh`` or ``scripts/ci/x.sh``
at the start of a line), not where a step merely mentions it.

A command covers a file when it names the file or a directory above it, and does not take it
out again with ``--ignore``, ``--ignore=``, ``--ignore-glob`` or a whole-file ``--deselect``.
A command with ``--collect-only``/``--co`` runs nothing, and one with ``-k`` may deselect
anything, so neither counts. A ``-m`` marker filter is not evaluated: not measured here.

Only workflows that run on ``pull_request`` count. A file named only in a workflow that runs
by hand or on a schedule does not gate a change (lab receipt 1963-v1, mutant W5).

This covers the services whose service-local files are all named today. soil-service has its
own guard (test_soil_service_tests_are_wired.py). Services left out run their tests by glob
in their own jobs (decision-service, raster-service) or were not traced here, which this
file does not claim to have measured.
"""

from __future__ import annotations

import re
import shlex
from fnmatch import fnmatch
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
EXCLUDING = frozenset({"--ignore", "--ignore-glob", "--deselect"})
NOT_RUNNING = frozenset({"--collect-only", "--co", "-k"})
# run_group, pytest, python -m pytest, and "$PYTHON_BIN" -m pytest in scripts.
COMMAND = re.compile(r'^\s*(?:run_group|pytest|(?:python3?|"?\$\{?\w+\}?"?) -m pytest)(?:\s|$)')
SCRIPT = re.compile(r"^\s*(?:bash\s+)?(scripts/ci/[\w.-]+\.sh)(?=\s|$)", re.MULTILINE)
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


Command = tuple[frozenset[str], frozenset[str]]


def _commands(text: str) -> list[Command]:
    """(named, excluded) ``services/`` operands of each supported command that runs tests."""
    commands: list[Command] = []
    for line in text.replace("\\\n", " ").splitlines():
        if not COMMAND.match(line):
            continue
        args = shlex.split(line, comments=True)
        if any(arg in NOT_RUNNING for arg in args):
            continue
        named: set[str] = set()
        excluded: set[str] = set()
        for previous, arg in zip(args, args[1:], strict=False):
            option, _, value = arg.partition("=")
            if option in EXCLUDING and value.startswith("services/"):
                excluded.add(value.rstrip("/"))
            elif previous in EXCLUDING and arg.startswith("services/"):
                # Deselecting one test id leaves the rest of its file running.
                if not (previous == "--deselect" and "::" in arg):
                    excluded.add(arg.rstrip("/"))
            elif arg.startswith("services/"):
                named.add(arg.rstrip("/"))
        commands.append((frozenset(named), frozenset(excluded)))
    return commands


def _named(text: str) -> set[str]:
    return set().union(*(named for named, _ in _commands(text)))


def _runs_on_pull_request(workflow: dict) -> bool:
    # PyYAML reads the bare key ``on`` as True.
    triggers = workflow.get("on", workflow.get(True))
    if isinstance(triggers, str):
        triggers = [triggers]
    return "pull_request" in (triggers or ())


def _workflow_texts() -> list[str]:
    """Each pull_request workflow's step run texts, and the scripts/ci/*.sh they call."""
    texts: list[str] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not _runs_on_pull_request(workflow):
            continue
        for job in (workflow.get("jobs") or {}).values():
            for step in job.get("steps", []):
                run = step.get("run") or ""
                texts.append(run)
                for script in SCRIPT.findall(run.replace("\\\n", " ")):
                    if (ROOT / script).is_file():
                        texts.append((ROOT / script).read_text(encoding="utf-8"))
    return texts


def _under(path: str, operand: str) -> bool:
    return path == operand or path.startswith(operand + "/") or fnmatch(path, operand)


def _covered(path: str, commands: list[Command]) -> bool:
    return any(
        any(_under(path, arg) for arg in named) and not any(_under(path, e) for e in excluded)
        for named, excluded in commands
    )


def _workflow_commands() -> list[Command]:
    return [command for text in _workflow_texts() for command in _commands(text)]


@pytest.mark.parametrize("service", SERVICES)
def test_every_service_local_test_file_is_named_by_a_workflow(service: str) -> None:
    base = ROOT / "services" / service
    files = {p.relative_to(ROOT).as_posix() for p in base.rglob("test_*.py")}
    assert files, f"{service} has no test files; drop it from SERVICES"
    commands = _workflow_commands()
    assert sorted(f for f in files if not _covered(f, commands)) == []


def test_excluded_paths_are_not_counted_as_named() -> None:
    text = (
        "pytest services/x/test_a.py --ignore services/x/test_b.py --deselect services/x/test_c.py"
    )
    assert _named(text) == {"services/x/test_a.py"}


def test_a_directory_covers_its_files_but_not_a_sibling_prefix() -> None:
    commands = _commands("pytest -q services/x/tests/")
    assert _named("pytest -q services/x/tests/") == {"services/x/tests"}
    assert _covered("services/x/tests/test_a.py", commands)
    assert not _covered("services/x/tests_other/test_a.py", commands)


@pytest.mark.parametrize(
    "line",
    [
        "pytest services/x/tests --ignore services/x/tests/test_a.py",
        "pytest services/x/tests --ignore=services/x/tests/test_a.py",
        "pytest services/x/tests --ignore-glob=services/x/tests/test_a*.py",
        "pytest services/x/tests --deselect services/x/tests/test_a.py",
        "pytest services/x/tests/test_a.py --collect-only",
        "pytest --co services/x/tests/test_a.py",
        'pytest -k "not onnx" services/x/tests/test_a.py',
    ],
)
def test_a_command_that_drops_or_does_not_run_the_file_does_not_cover_it(line) -> None:
    assert not _covered("services/x/tests/test_a.py", _commands(line))


def test_deselecting_one_test_leaves_its_file_covered() -> None:
    line = "pytest services/x/tests --deselect services/x/tests/test_a.py::test_one"
    assert _covered("services/x/tests/test_a.py", _commands(line))


def test_a_script_counts_only_where_a_step_executes_it() -> None:
    assert SCRIPT.findall("bash scripts/ci/a.sh\nscripts/ci/b.sh --x\n") == [
        "scripts/ci/a.sh",
        "scripts/ci/b.sh",
    ]
    assert SCRIPT.findall("shellcheck scripts/ci/a.sh\nbash -n scripts/ci/b.sh\n") == []


@pytest.mark.parametrize(
    ("triggers", "counts"),
    [
        ({"pull_request": None, "push": {"branches": ["main"]}}, True),
        (["pull_request"], True),
        ("pull_request", True),
        ({"workflow_dispatch": None}, False),
        ({"schedule": [{"cron": "0 3 * * *"}], "workflow_dispatch": None}, False),
        ({"push": {"branches": ["main"]}}, False),
    ],
)
def test_only_pull_request_workflows_count(triggers, counts) -> None:
    assert _runs_on_pull_request({True: triggers, "jobs": {}}) is counts
    assert _runs_on_pull_request({"on": triggers, "jobs": {}}) is counts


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
