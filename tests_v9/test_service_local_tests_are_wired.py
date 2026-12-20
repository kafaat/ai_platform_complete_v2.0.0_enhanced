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
out again with ``--ignore``, ``--ignore=``, ``--ignore-glob`` (whatever the pattern starts
with, matching the file or a directory above it) or a whole-file ``--deselect``. pytest 9
runs a path named outright even when an ignore matches that same path; here such a line does
not count, so it has to be rewritten rather than trusted.

A command with ``--collect-only``/``--collectonly``/``--co`` runs nothing, and one with
``-k`` may deselect anything, so neither counts; ``-k`` is recognised however pytest accepts
it (``-k X``, ``-k=X``, ``-kX``, ``-qk X``). One test runs real pytest on each of these
forms, so the reading here cannot drift from what pytest does (counter-review of PR 1963,
CR-01). A ``-m`` marker filter is not evaluated: not measured.

Only workflows that run on ``pull_request`` count. A file named only in a workflow that runs
by hand or on a schedule does not gate a change (lab receipt 1963-v1, mutant W5).

A job or a step with an ``if:`` counts only when the condition is one that holds on every
pull_request run that reaches it (``always()``, ``success()``, ``!cancelled()``, ``true``).
Any other condition is not evaluated, so its commands do not count: ``if: false`` leaves the
path in the text and runs nothing (CR-02). In shell text, a branch under a literal ``if
false`` / ``if ! true`` (alone or ``&&``-ed with anything), or the ``else`` of ``if true``,
does not count either (lab mutant W11). Other shell conditions are not evaluated and count as reachable; a command after an
early ``exit`` is not detected, and ``continue-on-error`` is not read. No job runs here:
this reads what the workflows say, and the proof that a file ran is its job's own log.

This covers the services whose service-local files are all named today. soil-service has its
own guard (test_soil_service_tests_are_wired.py). Services left out run their tests by glob
in their own jobs (decision-service, raster-service) or were not traced here, which this
file does not claim to have measured.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from fnmatch import fnmatch
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
EXCLUDING = frozenset({"--ignore", "--ignore-glob", "--deselect"})
NOT_RUNNING = frozenset({"--collect-only", "--collectonly", "--co"})
# -k in every spelling pytest accepts, alone or after short flags that take no value.
KEYWORD = re.compile(r"^-[qvxsl]*k")
ALWAYS = frozenset({"always()", "success()", "!cancelled()", "true"})
IF = re.compile(r"^\s*if\s+(.*?)\s*(?:;\s*then\s*)?$")
FALSE = re.compile(r"^(?:false|!\s*true)$")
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


def _never(condition: str) -> bool:
    """A literal false, alone or as one operand of an ``&&`` chain with no ``||``."""
    if "||" in condition:
        return False
    return any(FALSE.match(operand.strip()) for operand in condition.split("&&"))


def _reachable_lines(text: str) -> list[str]:
    """Lines outside a shell branch that can never run (a literal false ``if``)."""
    lines: list[str] = []
    # One frame per open ``if``: [this branch is dead, an earlier branch always runs].
    frames: list[list[bool]] = []
    for line in text.replace("\\\n", " ").splitlines():
        code = line.split("#", 1)[0]
        word = code.strip().rstrip(";")
        opened = IF.match(code)
        if opened and not re.search(r";\s*fi$", word):
            condition = opened.group(1).strip()
            frames.append([_never(condition), condition == "true"])
        elif re.match(r"elif\b", word) and frames:
            condition = word[4:].split(";")[0].strip()
            taken = frames[-1][1]
            frames[-1] = [taken or _never(condition), taken or condition == "true"]
        elif word == "else" and frames:
            frames[-1][0] = frames[-1][1]
        elif word == "fi" and frames:
            frames.pop()
        elif not any(dead for dead, _ in frames):
            lines.append(line)
    return lines


def _commands(text: str) -> list[Command]:
    """(named, excluded) operands of each supported command that can run and runs tests."""
    commands: list[Command] = []
    for line in _reachable_lines(text):
        if not COMMAND.match(line):
            continue
        args = shlex.split(line, comments=True)
        if any(arg in NOT_RUNNING or KEYWORD.match(arg) for arg in args):
            continue
        named: set[str] = set()
        excluded: set[str] = set()
        for previous, arg in zip(args, args[1:], strict=False):
            option, _, value = arg.partition("=")
            if option in EXCLUDING and value:
                excluded.add(value.rstrip("/"))
            elif previous in EXCLUDING:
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


def _always_runs(item: dict) -> bool:
    """No ``if:``, or one that holds on every pull_request run that reaches the item."""
    if "if" not in item:
        return True
    condition = item["if"]
    if isinstance(condition, bool):
        return condition
    text = str(condition).strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    return text in ALWAYS


def _workflow_texts(workflows: Path = WORKFLOWS, root: Path = ROOT) -> list[str]:
    """Run texts of the steps that always run on pull_request, and the scripts they call."""
    texts: list[str] = []
    for path in sorted(workflows.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not _runs_on_pull_request(workflow):
            continue
        for job in (workflow.get("jobs") or {}).values():
            if not _always_runs(job):
                continue
            for step in job.get("steps", []):
                if not _always_runs(step):
                    continue
                run = step.get("run") or ""
                texts.append(run)
                for script in SCRIPT.findall("\n".join(_reachable_lines(run))):
                    if (root / script).is_file():
                        texts.append((root / script).read_text(encoding="utf-8"))
    return texts


def _under(path: str, operand: str) -> bool:
    return path == operand or path.startswith(operand + "/") or fnmatch(path, operand)


def _excluded(path: str, operand: str) -> bool:
    """The operand matches the file or a directory above it."""
    parts = path.split("/")
    return any(_under("/".join(parts[:end]), operand) for end in range(1, len(parts) + 1))


def _covered(path: str, commands: list[Command]) -> bool:
    return any(
        any(_under(path, arg) for arg in named) and not any(_excluded(path, e) for e in excluded)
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
        'pytest -k="not onnx" services/x/tests/test_a.py',
        'pytest "-knot onnx" services/x/tests/test_a.py',
        'pytest -qk "not onnx" services/x/tests/test_a.py',
        "pytest services/x/tests/test_a.py --collectonly",
        "pytest services/x/tests --ignore-glob=*test_a*",
        "pytest services/x/tests --ignore-glob '*/tests/test_a.py'",
        "pytest services/x --ignore-glob '*/x/tests'",
        "pytest services/x/tests --ignore-glob=services/*",
    ],
)
def test_a_command_that_drops_or_does_not_run_the_file_does_not_cover_it(line) -> None:
    assert not _covered("services/x/tests/test_a.py", _commands(line))


_PYTEST = (
    sys.executable,
    "-m",
    "pytest",
    "-p",
    "no:cacheprovider",
    "-o",
    "addopts=",
    "--no-header",
)


@pytest.mark.parametrize(
    "options",
    [
        ["-k", "not test_a"],
        ["-k=not test_a"],
        ["-knot test_a"],
        ["-qk", "not test_a"],
        ["--collect-only"],
        ["--collectonly"],
        ["--co"],
        ["--ignore-glob=*test_a*"],
        ["--ignore-glob", "*/tests/test_a.py"],
        ["--ignore-glob", "*/x/tests"],
        ["--ignore-glob=services/*"],
        ["--ignore=services/x/tests/test_a.py"],
        ["--deselect", "services/x/tests/test_a.py"],
    ],
)
def test_pytest_itself_does_not_run_the_file_under_each_form_the_guard_rejects(
    options, tmp_path
) -> None:
    """Ties the guard's reading of an option to what pytest does with it (counter-review CR-01)."""
    tests = tmp_path / "services" / "x" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text("def test_target():\n    assert True\n", encoding="utf-8")
    (tests / "test_b.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    environment = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"

    def run(*extra: str) -> str:
        done = subprocess.run(  # noqa: S603
            [*_PYTEST, "-rA", "--rootdir", str(tmp_path), *extra, "services"],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        # 5 is pytest's "nothing collected": a whole directory taken out.
        assert done.returncode in (0, 5), done.stdout + done.stderr
        return done.stdout

    assert "PASSED services/x/tests/test_a.py::test_target" in run()
    assert "PASSED services/x/tests/test_a.py::test_target" not in run(*options)
    line = shlex.join(["pytest", *options, "services"])
    assert not _covered("services/x/tests/test_a.py", _commands(line)), line
    assert _covered("services/x/tests/test_a.py", _commands("pytest services/x/tests"))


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


def _tree(tmp_path: Path, workflow: dict, script: str | None = None) -> list[Command]:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "w.yml").write_text(yaml.safe_dump(workflow), encoding="utf-8")
    if script is not None:
        (tmp_path / "scripts" / "ci").mkdir(parents=True)
        (tmp_path / "scripts" / "ci" / "smoke.sh").write_text(script, encoding="utf-8")
    return [c for text in _workflow_texts(workflows, tmp_path) for c in _commands(text)]


def _workflow(job: dict | None = None, step: dict | None = None, run: str = "") -> dict:
    return {
        "on": {"pull_request": None},
        "jobs": {
            "smoke": {
                "runs-on": "ubuntu-latest",
                **(job or {}),
                "steps": [{"run": run or "pytest -q services/x/tests", **(step or {})}],
            }
        },
    }


_FILE = "services/x/tests/test_a.py"
_SCRIPT = 'set -e\nif "$PY" -m pytest --version; then\n  "$PY" -m pytest -q services/x/tests\nfi\n'


def test_a_step_that_always_runs_covers_its_files(tmp_path) -> None:
    assert _covered(_FILE, _tree(tmp_path, _workflow()))


@pytest.mark.parametrize("condition", ["always()", "${{ always() }}", "success()", True])
def test_a_condition_that_holds_on_every_pull_request_run_still_counts(condition, tmp_path) -> None:
    assert _covered(_FILE, _tree(tmp_path / "job", _workflow(job={"if": condition})))
    assert _covered(_FILE, _tree(tmp_path / "step", _workflow(step={"if": condition})))


@pytest.mark.parametrize(
    "condition",
    [
        False,
        "false",
        "${{ false }}",
        "github.event_name == 'workflow_dispatch'",
        "github.event_name != 'pull_request'",
        "always() && false",
    ],
)
def test_a_job_or_step_under_any_other_condition_does_not_count(condition, tmp_path) -> None:
    """``if: false`` on the job or the step leaves the path in the text but runs nothing."""
    assert not _covered(_FILE, _tree(tmp_path / "job", _workflow(job={"if": condition})))
    assert not _covered(_FILE, _tree(tmp_path / "step", _workflow(step={"if": condition})))


def test_a_conditional_step_that_calls_a_script_does_not_count_the_script(tmp_path) -> None:
    run = "bash scripts/ci/smoke.sh"
    assert _covered(_FILE, _tree(tmp_path / "live", _workflow(run=run), _SCRIPT))
    dead = _workflow(step={"if": False}, run=run)
    assert not _covered(_FILE, _tree(tmp_path / "dead", dead, _SCRIPT))


@pytest.mark.parametrize(
    "script",
    [
        _SCRIPT.replace('if "$PY" -m pytest --version; then', "if false; then"),
        _SCRIPT.replace('if "$PY" -m pytest --version; then', "if false\nthen"),
        _SCRIPT.replace('if "$PY" -m pytest --version; then', "if ! true; then"),
        # The lab's own W11: a literal false in front of the real condition.
        _SCRIPT.replace('if "$PY" -m pytest', 'if false && "$PY" -m pytest'),
        _SCRIPT.replace("--version; then", "--version && false; then"),
        'if true; then\n  echo skip\nelse\n  "$PY" -m pytest -q services/x/tests\nfi\n',
        'if "$PY" -m pytest --version; then\n  if false; then\n    pytest services/x/tests\n  fi\nfi\n',
    ],
)
def test_a_shell_branch_that_can_never_run_does_not_count(script, tmp_path) -> None:
    """Lab mutant W11: the smoke script's pytest block put under ``if false``."""
    commands = _tree(tmp_path, _workflow(run="bash scripts/ci/smoke.sh"), script)
    assert not _covered(_FILE, commands)


def test_the_other_branch_of_a_dead_condition_still_counts(tmp_path) -> None:
    script = (
        "if false; then\n  echo skip\nelse\n  pytest -q services/x/tests\nfi\npytest services/y\n"
    )
    commands = _tree(tmp_path, _workflow(run="bash scripts/ci/smoke.sh"), script)
    assert _covered(_FILE, commands)
    assert _covered("services/y/test_b.py", commands)


def test_a_false_operand_beside_an_or_is_not_read_as_dead(tmp_path) -> None:
    script = _SCRIPT.replace('if "$PY" -m pytest', 'if false || "$PY" -m pytest')
    commands = _tree(tmp_path, _workflow(run="bash scripts/ci/smoke.sh"), script)
    assert _covered(_FILE, commands)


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
