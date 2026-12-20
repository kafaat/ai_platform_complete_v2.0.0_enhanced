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

A command counts only when every word it gives pytest is understood (hospital verdict on
carrier C11). Understood are: paths; the exclusions above, with an operand written relative
to the repository root (``./`` is dropped; an empty, absolute, ``..`` or expanded operand
cannot be matched to a file, so the command is out); the options in FLAG and VALUED, which
change neither what is collected nor whether it runs; and ``-p no:cacheprovider`` and
``-o addopts=`` with exactly those values. Anything else puts the command out instead of
being guessed at: ``-k`` and ``-m`` in every spelling, ``--collect-only``, ``--setup-plan``,
``--fixtures``, ``--version``, ``-o`` rewriting the ini, ``-p`` switching a plugin on or
off, a bare ``--cov`` (which takes the next word as its source), any word the shell or the
runner expands (``$VAR``, ``"$@"``, ``${{ }}`` outside the value of a listed option), and a
``|``, ``||`` or ``&`` after the command, which hides its result. Redirections are dropped
and ``&&`` or ``;`` ends the command. Adding an option to a command that covers a listed
service means adding it to FLAG or VALUED here, deliberately. One test runs real pytest on
the rejected forms, so the reading here cannot drift from what pytest does (counter-review
of PR 1963, CR-01; lab mutant W13). Only what follows ``pytest`` or ``run_group`` is read
as pytest's, so the interpreter's own ``python -m`` is not a filter.

``run_group`` is a shell function, so its calls carry paths only and the options sit on the
one pytest line of its body, the line that takes ``"$@"``. Those options are read in front
of every call; a text with no such function, more than one, or more than one such line is
not read at all.

PYTEST_ADDOPTS from the workflow, job or step ``env`` (the nearest wins) is read as options
in front of every pytest command under it, scripts included (lab mutant W17); a value that
is an expression is a word nobody can read. A step whose text, or a script it runs, mentions
PYTEST_ADDOPTS outside a comment may set it for itself or, through ``GITHUB_ENV``, for every
later step of the job: that step and the steps after it do not count.

``addopts`` in the root pytest.ini is read the same way, in front of the environment's
options, unless the command or the environment empties it with ``-o addopts=`` (lab receipt
c11-1973-v1, probe P16). Only the root pytest.ini is read: a configuration file nearer to a
listed service, or a ``conftest.py`` that drops files from collection, is not looked for.

Only workflows that run on every ``pull_request`` to main count. A file named only in a
workflow that runs by hand or on a schedule does not gate a change (lab receipt 1963-v1,
mutant W5), and neither does one whose trigger has a ``paths`` or ``paths-ignore`` filter, a
branch filter that leaves main out, or ``types`` without ``opened`` and ``synchronize`` (lab
mutants W15 and W16).

A job or a step with an ``if:`` counts only when the condition is one that holds on every
pull_request run that reaches it (``always()``, ``success()``, ``!cancelled()``, ``true``).
Any other condition is not evaluated, so its commands do not count: ``if: false`` leaves the
path in the text and runs nothing (CR-02). A job that ``needs`` another counts only when
every job it needs, however far back, always runs too, because a skipped job skips the jobs
that need it; ``always()`` and ``!cancelled()`` on the job itself run it regardless (probe
P11). A job or step with ``continue-on-error`` set to
anything but false does not count either: its failure is waved through. In shell text, a
branch under a literal ``if false`` / ``if ! true`` (alone or ``&&``-ed with anything), or
the ``else`` of ``if true``, does not count (lab mutant W11), and a script is read only
where a line that can run executes it. Other shell conditions are not evaluated and count
as reachable, a command after an early ``exit`` is not detected, and a script that goes on
after a failed command (no ``set -e``) is not detected. An action (``uses:``) that sets the
environment is not seen. No job runs here: this reads what the workflows say, and the proof
that a file ran is its job's own log.

This covers the services whose service-local files are all named today. soil-service has its
own guard (test_soil_service_tests_are_wired.py). Services left out run their tests by glob
in their own jobs (decision-service, raster-service) or were not traced here, which this
file does not claim to have measured.
"""

from __future__ import annotations

import configparser
import os
import posixpath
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
# Everything a command gives pytest has to be understood before the command counts. These
# leave what is collected and run alone; anything else is not read, so the command is out.
FLAG = re.compile(r"^(?:-[qvsxl]+|-r[A-Za-z]+|--cov-append)$")
VALUED = frozenset(
    {
        "--cov-config",
        "--cov-report",
        "--cov-fail-under",
        "--junitxml",
        "--tb",
        "-n",
        "--maxprocesses",
    }
)
# -p can switch collection off and -o can rewrite the ini: only the one value the tree uses.
PINNED = {"-p": "no:cacheprovider", "-o": "addopts="}
RUNNER = frozenset({"pytest", "run_group"})
EXPRESSION = re.compile(r"\$\{\{.*?\}\}")
REDIRECT = re.compile(r"\s\d*[<>]+(?:&\d+|\s*[^\s;|&()<>]+)")
WRAPPER = re.compile(r"^\s*run_group\s*\(\)\s*\{\n(.*?)^\s*\}\s*$", re.MULTILINE | re.DOTALL)
ALWAYS = frozenset({"always()", "success()", "!cancelled()", "true"})
# Of those, the ones that also hold when a job this one needs was skipped.
WHATEVER_NEEDS_DID = frozenset({"always()", "!cancelled()"})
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


def _tokens(text: str) -> list[str]:
    """Shell words, with ``;``, ``&&``, ``||``, ``|`` and brackets as words of their own."""
    lexer = shlex.shlex(REDIRECT.sub(" ", " " + text), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = "#"
    return list(lexer)


def _read(tokens: list[str]) -> Command | None:
    """(named, excluded) operands of one pytest invocation; None when a word is not understood.

    A word the shell or the runner expands (``$``), a pipe or ``||`` after the command, an
    option outside the short list above: any of these can change what runs, so none is guessed.
    """
    named: set[str] = set()
    excluded: set[str] = set()
    rest = iter(tokens)
    for arg in rest:
        option, joined, value = arg.partition("=")
        if arg == "&&" or arg[:1] in (";", ")"):
            break
        if arg[:1] in ("", "$", "|", "&", "(", "<", ">"):
            return None
        if option in EXCLUDING:
            operand = value if joined else next(rest, "")
            # A deselected test id matches no file below, so the rest of its file still counts.
            operand = posixpath.normpath(operand) if operand else ""
            # pytest resolves the operand against its working directory; one that is empty,
            # absolute, above it or expanded cannot be matched to a path here.
            if not operand or "$" in operand or operand.startswith(("/", "..")):
                return None
            excluded.add(operand)
        elif FLAG.match(arg) or (joined and option in VALUED | {"--cov"}):
            continue
        elif arg in VALUED:
            next(rest, None)
        elif arg == "--cov":
            # Without ``=`` the next word is its source, not a path to run.
            return None
        elif arg in PINNED:
            if next(rest, None) != PINNED[arg]:
                return None
        elif arg.startswith("-") or "$" in arg:
            return None
        else:
            name = posixpath.normpath(arg)
            if name == "services" or name.startswith("services/"):
                named.add(name)
    return frozenset(named), frozenset(excluded)


def _wrapper(text: str) -> list[str] | None:
    """Options ``run_group`` gives pytest in front of its own arguments; None when not read.

    The calls pass paths only; the options sit on the one pytest line of the function body,
    the line that takes ``"$@"``. Without exactly one such body and line nothing is assumed.
    """
    bodies = WRAPPER.findall(text)
    lines = [line for body in bodies for line in body.splitlines() if '"$@"' in line]
    if len(bodies) != 1 or len(lines) != 1:
        return None
    found = re.search(r"(?:^|[\s(])(?:\S+ -m )?pytest\s(.*)$", lines[0])
    if not found:
        return None
    tokens: list[str] = []
    for token in _tokens(found.group(1)):
        if token == "&&" or token[:1] in (";", ")"):
            break
        tokens.append(token)
    if tokens.count("$@") != 1:
        return None
    return [token for token in tokens if token != "$@"]


def _sets_addopts(text: str) -> bool:
    """The text mentions PYTEST_ADDOPTS outside a comment; what it does with it is not read."""
    return any("PYTEST_ADDOPTS" in line.split("#", 1)[0] for line in text.splitlines())


def _ini_addopts(root: Path) -> list[str]:
    """``addopts`` of the root pytest.ini: pytest reads them in front of every command line."""
    ini = root / "pytest.ini"
    if not ini.is_file():
        return []
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(ini.read_text(encoding="utf-8"))
    return shlex.split(parser.get("pytest", "addopts", fallback=""))


def _commands(text: str, addopts: str = "", ini: tuple[str, ...] = ()) -> list[Command]:
    """(named, excluded) operands of each supported command that can run and runs tests.

    ``addopts`` is the PYTEST_ADDOPTS the step's environment gives every pytest under it and
    ``ini`` the ``addopts`` of the root pytest.ini, which ``-o addopts=`` empties.
    """
    # The runner substitutes ${{ }} before the shell reads the text; its value is not known.
    text = EXPRESSION.sub("$EXPR", text)
    wrapper = _wrapper(text)
    environment = shlex.split(EXPRESSION.sub("$EXPR", addopts))
    commands: list[Command] = []
    for line in _reachable_lines(text):
        if not COMMAND.match(line):
            continue
        tokens = _tokens(line)
        # What follows the runner is pytest's; ``python -m`` before it is the interpreter's.
        runner = next(index for index, token in enumerate(tokens) if token in RUNNER)
        own = tokens[runner + 1 :]
        if tokens[runner] == "run_group":
            if wrapper is None:
                continue
            own = [*wrapper, *own]
        given = [*environment, *own]
        emptied = ("-o", "addopts=") in zip(given, given[1:], strict=False)
        command = _read([*(() if emptied else ini), *given])
        if command is not None:
            commands.append(command)
    return commands


def _named(text: str) -> set[str]:
    return set().union(*(named for named, _ in _commands(text)))


def _patterns(value: object) -> list[str]:
    return [value] if isinstance(value, str) else [str(item) for item in value or ()]


def _runs_on_pull_request(workflow: dict) -> bool:
    """Triggered by every pull request to main: no path filter, main and its pushes not left out."""
    # PyYAML reads the bare key ``on`` as True.
    triggers = workflow.get("on", workflow.get(True))
    if isinstance(triggers, str):
        triggers = [triggers]
    if "pull_request" not in (triggers or ()):
        return False
    config = (triggers.get("pull_request") if isinstance(triggers, dict) else None) or {}
    if "paths" in config or "paths-ignore" in config:
        return False
    branches = _patterns(config.get("branches"))
    kept = [b for b in branches if not b.startswith("!")]
    dropped = [b[1:] for b in branches if b.startswith("!")]
    dropped += _patterns(config.get("branches-ignore"))
    if (kept and not any(fnmatch("main", b) for b in kept)) or any(
        fnmatch("main", b) for b in dropped
    ):
        return False
    return "types" not in config or {"opened", "synchronize"} <= set(_patterns(config["types"]))


def _condition(item: dict) -> str:
    """The item's ``if:`` without its ``${{ }}``; a YAML boolean reads as ``true`` or ``false``."""
    condition = item["if"]
    text = str(condition).lower() if isinstance(condition, bool) else str(condition).strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    return text


def _always_runs(item: dict) -> bool:
    """No ``if:``, or one that holds on every pull_request run that reaches the item."""
    return "if" not in item or _condition(item) in ALWAYS


def _reached(name: str, jobs: dict, seen: frozenset[str] = frozenset()) -> bool:
    """The job runs on every pull_request run: nothing it needs, however far back, is skipped.

    A skipped job skips every job that needs it, unless that job's own condition is one
    that holds whatever its needs did.
    """
    job = jobs.get(name)
    if not isinstance(job, dict) or name in seen or not _always_runs(job):
        return False
    if "if" in job and _condition(job) in WHATEVER_NEEDS_DID:
        return True
    return all(_reached(needed, jobs, seen | {name}) for needed in _patterns(job.get("needs")))


def _gates(item: dict) -> bool:
    """Always runs, and a failure in it is not waved through."""
    return _always_runs(item) and not item.get("continue-on-error")


def _workflow_commands(workflows: Path = WORKFLOWS, root: Path = ROOT) -> list[Command]:
    """Commands of the steps that always run on pull_request, and of the scripts they call."""
    commands: list[Command] = []
    ini = tuple(_ini_addopts(root))
    for path in sorted(workflows.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not _runs_on_pull_request(workflow):
            continue
        jobs = workflow.get("jobs") or {}
        for name, job in jobs.items():
            if not (_gates(job) and _reached(name, jobs)):
                continue
            # A step can hand PYTEST_ADDOPTS to every step after it through GITHUB_ENV.
            handed_on = False
            for step in job.get("steps", []):
                run = step.get("run") or ""
                scripts = [
                    (root / script).read_text(encoding="utf-8")
                    for script in SCRIPT.findall("\n".join(_reachable_lines(run)))
                    if (root / script).is_file()
                ]
                handed_on = handed_on or any(_sets_addopts(text) for text in (run, *scripts))
                if handed_on or not _gates(step):
                    continue
                # The nearest env wins, as on the runner.
                env = {**(workflow.get("env") or {}), **(job.get("env") or {})}
                addopts = str({**env, **(step.get("env") or {})}.get("PYTEST_ADDOPTS") or "")
                for text in (run, *scripts):
                    commands += _commands(text, addopts, ini)
    return commands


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


@pytest.mark.parametrize("service", SERVICES)
def test_every_service_local_test_file_is_named_by_a_workflow(service: str) -> None:
    base = ROOT / "services" / service
    files = {p.relative_to(ROOT).as_posix() for p in base.rglob("test_*.py")}
    assert files, f"{service} has no test files; drop it from SERVICES"
    commands = _workflow_commands()
    unnamed = sorted(f for f in files if not _covered(f, commands))
    assert unnamed == [], (
        "no pull_request command that this guard can read in full names these files; "
        "a command with an option, expansion or operator outside the module's short list "
        "does not count (see the module docstring)"
    )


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
        'pytest -m "not onnx" services/x/tests/test_a.py',
        "pytest services/x/tests -m=slow",
        "pytest -mslow services/x/tests",
        "pytest -qm slow services/x/tests",
        '"$PY" -m pytest -q services/x/tests -m slow',
        "run_group services/x/tests -m slow",
        'pytest services/x/tests --ignore="$LEFT_OUT"',
        # Hospital verdict on carrier C11: forms that run nothing or hide the result.
        "pytest --setup-plan services/x/tests",
        "pytest --setup-only services/x/tests",
        "pytest --fixtures services/x/tests",
        "pytest --fixtures-per-test services/x/tests",
        "pytest --markers services/x/tests",
        "pytest --version services/x/tests",
        "pytest -V services/x/tests",
        "pytest --help services/x/tests",
        "pytest -o 'addopts=-k nothing' services/x/tests",
        "pytest -o python_files=nothing_*.py services/x/tests",
        "pytest --override-ini=python_files=nothing_*.py services/x/tests",
        "pytest -p no:python services/x/tests",
        "pytest -p some.plugin services/x/tests",
        "pytest -c other.ini services/x/tests",
        "pytest --rootdir=elsewhere services/x/tests",
        "pytest --cov services/x/tests",
        "pytest services/x/tests --ignore=./services/x/tests/test_a.py",
        "pytest services/x/tests --ignore ./services/x/tests/",
        "pytest services/x/tests --ignore-glob=./services/*",
        "pytest services/x/tests --ignore=/home/runner/work/r/r/services/x/tests/test_a.py",
        "pytest services/x/tests --ignore=../r/services/x/tests/test_a.py",
        "pytest services/x/tests --ignore=",
        "pytest services/x/tests --ignore",
        "pytest services/x/tests || true",
        "pytest services/x/tests||true",
        "pytest services/x/tests || rc=$?",
        "pytest services/x/tests | tee log.txt",
        "pytest services/x/tests 2>&1 | tee log.txt",
        "pytest services/x/tests &",
        "pytest $EXTRA services/x/tests",
        'pytest "$@" services/x/tests',
        "pytest ${{ vars.EXTRA }} services/x/tests",
        "pytest $(cat options.txt) services/x/tests",
        "pytest services/x/tests --some-option-nobody-listed",
        "pytest tests_v9/test_$NAME.py services/x/tests",
    ],
)
def test_a_command_that_drops_or_does_not_run_the_file_does_not_cover_it(line) -> None:
    assert not _covered("services/x/tests/test_a.py", _commands(line))


@pytest.mark.parametrize(
    "line",
    [
        "pytest services/x/tests",
        "pytest -q -rs -p no:cacheprovider --cov=services --cov-append --cov-report= services/x/tests",
        "python -m pytest -v --tb=short services/x/tests 2>&1",
        "pytest -vv -x -s -l -ra services/x/tests",
        "pytest ./services/x/tests/",
        "pytest services",
        "pytest -o addopts= services/x/tests",
        "pytest -n auto --maxprocesses=4 services/x/tests",
        "pytest services/x/tests --junitxml=$RUNNER_TEMP/a.xml --cov-fail-under 43",
        "pytest services/x/tests --cov=${{ github.workspace }}/services/x --cov-config .coveragerc",
        "pytest services/x/tests > log.txt 2>&1",
        "pytest services/x/tests && echo done",
        "pytest services/x/tests; echo done",
        "pytest services/x/tests --ignore=./services/x/tests/test_b.py",
        "pytest tests_v9/test_other.py services/x/tests  # trailing note",
        "pytest services/x/tests --junitxml $RUNNER_TEMP/a.xml",
        "pytest --cov=${{ github.workspace && 'services' }} services/x/tests",
    ],
)
def test_a_command_made_only_of_words_the_guard_understands_covers_the_file(line) -> None:
    assert _covered("services/x/tests/test_a.py", _commands(line))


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
        ["-m", "slow"],
        ["-m=slow"],
        ["-mslow"],
        ["-qm", "slow"],
        ["--setup-plan"],
        ["--setup-only"],
        ["--fixtures"],
        ["--fixtures-per-test"],
        ["--markers"],
        ["--version"],
        ["-V"],
        ["--help"],
        ["-o", "addopts=-k nothing"],
        ["-o", "python_files=nothing_*.py"],
        ["--override-ini=python_files=nothing_*.py"],
        ["-p", "no:python"],
        ["--ignore=./services/x/tests/test_a.py"],
        ["--ignore", "./services/x/tests/"],
        ["--ignore-glob=./services/*"],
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
    # The same words without the options do cover it, so the line above is not out by default.
    assert _covered("services/x/tests/test_a.py", _commands("pytest services"))


def test_pytest_itself_obeys_an_absolute_ignore(tmp_path) -> None:
    """An absolute operand takes the file out for pytest; the guard cannot map it, so it is out."""
    tests = tmp_path / "services" / "x" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text("def test_target():\n    assert True\n", encoding="utf-8")
    (tests / "test_b.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    environment = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    ignore = f"--ignore={tests / 'test_a.py'}"
    done = subprocess.run(  # noqa: S603
        [*_PYTEST, "-rA", "--rootdir", str(tmp_path), ignore, "services"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "PASSED services/x/tests/test_b.py::test_other" in done.stdout
    assert "PASSED services/x/tests/test_a.py::test_target" not in done.stdout
    assert not _covered("services/x/tests/test_a.py", _commands(f"pytest {ignore} services"))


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


def _tree(
    tmp_path: Path, workflow: dict, script: str | None = None, ini: str | None = None
) -> list[Command]:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "w.yml").write_text(yaml.safe_dump(workflow), encoding="utf-8")
    if ini is not None:
        (tmp_path / "pytest.ini").write_text(ini, encoding="utf-8")
    if script is not None:
        (tmp_path / "scripts" / "ci").mkdir(parents=True)
        (tmp_path / "scripts" / "ci" / "smoke.sh").write_text(script, encoding="utf-8")
    return _workflow_commands(workflows, tmp_path)


def _workflow(
    job: dict | None = None,
    step: dict | None = None,
    run: str = "",
    pull_request: dict | None = None,
    env: dict | None = None,
    steps: list[dict] | None = None,
) -> dict:
    return {
        "on": {"pull_request": pull_request},
        "env": env or {},
        "jobs": {
            "smoke": {
                "runs-on": "ubuntu-latest",
                **(job or {}),
                "steps": steps or [{"run": run or "pytest -q services/x/tests", **(step or {})}],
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


def test_the_interpreters_own_dash_m_is_not_a_marker_filter() -> None:
    assert _covered(_FILE, _commands("python -m pytest -q services/x/tests"))
    assert _covered(_FILE, _commands('"$PY" -m pytest -q services/x/tests'))


@pytest.mark.parametrize(
    "pull_request",
    [
        {"paths": ["docs/**"]},
        {"paths": ["services/x/**"]},
        {"paths-ignore": ["docs/**"]},
        {"branches": ["release"]},
        {"branches": ["release/**", "develop"]},
        {"branches-ignore": ["main"]},
        {"branches-ignore": ["ma*"]},
        {"branches": ["**", "!main"]},
        {"types": ["labeled"]},
        {"types": ["opened"]},
    ],
)
def test_a_pull_request_trigger_that_leaves_some_pull_requests_out_does_not_count(
    pull_request, tmp_path
) -> None:
    """Lab mutants W15 and W16: a path or branch filter on the trigger."""
    assert not _covered(_FILE, _tree(tmp_path, _workflow(pull_request=pull_request)))


@pytest.mark.parametrize(
    "pull_request",
    [
        None,
        {},
        {"branches": ["main", "develop"]},
        {"branches": "main"},
        {"branches": ["**"]},
        {"branches-ignore": ["release/**"]},
        {"types": ["opened", "synchronize", "reopened", "edited"]},
    ],
)
def test_a_pull_request_trigger_that_takes_every_pull_request_to_main_counts(
    pull_request, tmp_path
) -> None:
    assert _covered(_FILE, _tree(tmp_path, _workflow(pull_request=pull_request)))


_ADDOPTS = {"PYTEST_ADDOPTS": '-k "not onnx_batch"'}


@pytest.mark.parametrize("level", ["workflow", "job", "step"])
def test_a_filter_in_the_environment_reaches_every_command_under_it(level, tmp_path) -> None:
    """Lab mutant W17: PYTEST_ADDOPTS deselects without touching the command line."""
    workflow = _workflow(
        env=_ADDOPTS if level == "workflow" else None,
        job={"env": _ADDOPTS} if level == "job" else None,
        step={"env": _ADDOPTS} if level == "step" else None,
        run="bash scripts/ci/smoke.sh\npytest -q services/x/tests",
    )
    assert not _covered(_FILE, _tree(tmp_path, workflow, _SCRIPT))


def test_environment_options_are_read_like_the_command_line(tmp_path) -> None:
    harmless = {"env": {"PYTEST_ADDOPTS": "--cov=${{ github.workspace }}/services/x --cov-append"}}
    assert _covered(_FILE, _tree(tmp_path / "cov", _workflow(job=harmless)))
    spaced = {"env": {"PYTEST_ADDOPTS": "--cov=${{ github.workspace && 'services' }} -q"}}
    assert _covered(_FILE, _tree(tmp_path / "expression", _workflow(job=spaced)))
    ignoring = {"env": {"PYTEST_ADDOPTS": "--ignore=services/x/tests/test_a.py"}}
    commands = _tree(tmp_path / "ignore", _workflow(step=ignoring))
    assert not _covered(_FILE, commands)
    assert _covered("services/x/tests/test_b.py", commands)


def test_the_nearest_environment_wins(tmp_path) -> None:
    workflow = _workflow(job={"env": _ADDOPTS}, step={"env": {"PYTEST_ADDOPTS": "-q"}})
    assert _covered(_FILE, _tree(tmp_path, workflow))


@pytest.mark.parametrize(
    "run",
    [
        'export PYTEST_ADDOPTS="-k not_onnx"\npytest -q services/x/tests',
        "PYTEST_ADDOPTS=-kx\npytest -q services/x/tests",
        "PYTEST_ADDOPTS=-kx pytest -q services/x/tests",
    ],
)
def test_options_set_in_shell_text_are_not_read_so_the_text_does_not_count(run, tmp_path) -> None:
    assert not _covered(_FILE, _tree(tmp_path / "run", _workflow(run=run)))
    step = _workflow(run="bash scripts/ci/smoke.sh")
    assert not _covered(_FILE, _tree(tmp_path / "script", step, run + "\n"))


def test_pytest_itself_obeys_the_environment_filter(tmp_path) -> None:
    """Ties the reading of PYTEST_ADDOPTS to what pytest does with it."""
    tests = tmp_path / "services" / "x" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text("def test_target():\n    assert True\n", encoding="utf-8")
    (tests / "test_b.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    environment = dict(os.environ) | {
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": '-k "not test_a"',
    }
    done = subprocess.run(  # noqa: S603
        [*_PYTEST, "-rA", "--rootdir", str(tmp_path), "services"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "PASSED services/x/tests/test_b.py::test_other" in done.stdout
    assert "PASSED services/x/tests/test_a.py::test_target" not in done.stdout


_PYTEST_STEP = {"run": "pytest -q services/x/tests"}


@pytest.mark.parametrize(
    "writer",
    [
        {"run": 'echo "PYTEST_ADDOPTS=-k not_onnx" >> "$GITHUB_ENV"'},
        {"run": "printf 'PYTEST_ADDOPTS=%s\\n' '-k not_onnx' >> \"$GITHUB_ENV\""},
        {"run": 'echo "PYTEST_ADDOPTS=-k x" >> "$GITHUB_ENV"', "if": "failure()"},
        {"run": "bash scripts/ci/smoke.sh"},
    ],
)
def test_options_a_step_hands_to_later_steps_take_those_steps_out(writer, tmp_path) -> None:
    """Hospital verdict on C11: PYTEST_ADDOPTS written to GITHUB_ENV filters every later step."""
    script = 'echo "PYTEST_ADDOPTS=-k not_onnx" >> "$GITHUB_ENV"\n'
    before = _tree(tmp_path / "before", _workflow(steps=[writer, _PYTEST_STEP]), script)
    assert not _covered(_FILE, before)
    # A step that ran before the writer is not reached by it.
    after = _tree(tmp_path / "after", _workflow(steps=[_PYTEST_STEP, writer]), script)
    assert _covered(_FILE, after)


def test_a_comment_that_mentions_the_variable_takes_nothing_out(tmp_path) -> None:
    note = {"run": "# PYTEST_ADDOPTS is left alone here\necho ready"}
    assert _covered(_FILE, _tree(tmp_path, _workflow(steps=[note, _PYTEST_STEP])))


@pytest.mark.parametrize(
    "value",
    ["${{ vars.EXTRA }}", "-q ${{ vars.EXTRA }}", "${{ inputs.filter }} -q", "$EXTRA"],
)
def test_environment_options_nobody_can_read_take_the_commands_out(value, tmp_path) -> None:
    """Hospital verdict on C11: an expression-valued PYTEST_ADDOPTS may hold any filter."""
    for level in ("env", "job", "step"):
        workflow = _workflow(
            env={"PYTEST_ADDOPTS": value} if level == "env" else None,
            job={"env": {"PYTEST_ADDOPTS": value}} if level == "job" else None,
            step={"env": {"PYTEST_ADDOPTS": value}} if level == "step" else None,
        )
        assert not _covered(_FILE, _tree(tmp_path / level, workflow)), level


@pytest.mark.parametrize("level", ["job", "step"])
@pytest.mark.parametrize("value", [True, "true", "${{ matrix.experimental }}"])
def test_a_job_or_step_whose_failure_is_waved_through_does_not_count(
    level, value, tmp_path
) -> None:
    item = {"continue-on-error": value}
    workflow = _workflow(job=item) if level == "job" else _workflow(step=item)
    assert not _covered(_FILE, _tree(tmp_path, workflow))


def test_continue_on_error_false_still_counts(tmp_path) -> None:
    workflow = _workflow(job={"continue-on-error": False}, step={"continue-on-error": False})
    assert _covered(_FILE, _tree(tmp_path, workflow))


_GROUP = (
    "run_group() {\n"
    "  if out=$(python -m pytest -q -rs -p no:cacheprovider --cov=services --cov-append"
    ' --cov-report= "$@" 2>&1); then\n'
    "    rc=0\n"
    "  else\n"
    "    rc=$?\n"
    "  fi\n"
    "  printf '%s\\n' \"$out\"\n"
    '  [ "$rc" -eq 0 ] || exit "$rc"\n'
    "}\n"
    "  run_group services/x/tests services/y/test_b.py\n"
)


def test_a_group_call_counts_with_the_options_its_function_gives_pytest() -> None:
    commands = _commands(_GROUP)
    assert _covered(_FILE, commands)
    assert _covered("services/y/test_b.py", commands)


@pytest.mark.parametrize(
    "body_options",
    [
        '-k "not onnx" "$@"',
        '-m slow "$@"',
        '"$@" -k x',
        '--collect-only "$@"',
        '--setup-plan "$@"',
        '-o addopts=-kx "$@"',
        '--ignore=services/x/tests "$@"',
        '--ignore-glob="*test_a*" "$@"',
        '$EXTRA "$@"',
        '"$@" || true',
        "services/x/tests",
        'services/y; echo "$@"',
    ],
)
def test_options_inside_the_group_function_reach_every_call(body_options) -> None:
    """Hospital verdict on C11: the guard read the call lines and not the function body."""
    text = _GROUP.replace('--cov-report= "$@"', "--cov-report= " + body_options)
    assert text != _GROUP
    assert not _covered(_FILE, _commands(text))


def test_an_ignore_inside_the_group_function_leaves_the_other_files_covered() -> None:
    text = _GROUP.replace('"$@"', '--ignore=services/x/tests/test_a.py "$@"')
    commands = _commands(text)
    assert not _covered(_FILE, commands)
    assert _covered("services/x/tests/test_b.py", commands)


@pytest.mark.parametrize(
    "text",
    [
        "run_group services/x/tests\n",
        _GROUP + _GROUP,
        _GROUP.replace("run_group() {", 'run_group() {\n  pytest -k x "$@"'),
        _GROUP.replace("    rc=0\n", '    rc=0\n    pytest -k x "$@"\n'),
    ],
)
def test_a_group_call_without_one_readable_function_does_not_count(text) -> None:
    assert not _covered(_FILE, _commands(text))


def test_a_script_named_only_in_a_dead_branch_is_not_read(tmp_path) -> None:
    """Hospital verdict on C11 (G12): scripts are taken from the lines that can run."""
    dead = "if false; then\n  bash scripts/ci/smoke.sh\nfi\n"
    assert not _covered(_FILE, _tree(tmp_path / "dead", _workflow(run=dead), _SCRIPT))
    live = "if false; then\n  echo skip\nelse\n  bash scripts/ci/smoke.sh\nfi\n"
    assert _covered(_FILE, _tree(tmp_path / "live", _workflow(run=live), _SCRIPT))


@pytest.mark.parametrize(
    ("script", "counts"),
    [
        ('if true; then\n  echo a\nelif "$A"; then\n  pytest services/x/tests\nfi\n', False),
        ("if false; then\n  echo a\nelif false; then\n  pytest services/x/tests\nfi\n", False),
        ('if false; then\n  echo a\nelif "$A"; then\n  pytest services/x/tests\nfi\n', True),
        (
            'if "$A"; then\n  echo a\nelif true; then\n  echo b\nelse\n'
            "  pytest services/x/tests\nfi\n",
            False,
        ),
        (
            'if "$A"; then\n  echo a\nelif false; then\n  echo b\nelse\n'
            "  pytest services/x/tests\nfi\n",
            True,
        ),
        ("if false; then\n  echo a\nelif true; then\n  pytest services/x/tests\nfi\n", True),
    ],
)
def test_elif_and_else_branches_follow_the_branches_before_them(script, counts, tmp_path) -> None:
    commands = _tree(tmp_path, _workflow(run="bash scripts/ci/smoke.sh"), script)
    assert _covered(_FILE, commands) is counts


def _needing(gate: dict, job: dict | None = None, middle: dict | None = None) -> dict:
    """A workflow whose ``smoke`` job needs ``gate``, directly or through ``middle``."""
    waiting = {"runs-on": "ubuntu-latest", "steps": [{"run": "echo ready"}]}
    jobs = {"gate": {**waiting, **gate}}
    if middle is not None:
        jobs["middle"] = {**waiting, "needs": "gate", **middle}
    needs = "middle" if middle is not None else ["gate"]
    jobs["smoke"] = {**waiting, "needs": needs, **(job or {}), "steps": [_PYTEST_STEP]}
    return {"on": {"pull_request": None}, "jobs": jobs}


@pytest.mark.parametrize("own", [None, "success()", True, "true"])
def test_a_job_that_needs_a_job_that_may_not_run_does_not_count(own, tmp_path) -> None:
    """Lab receipt c11-1973-v1, P11: a skipped job skips every job that needs it."""
    job = {} if own is None else {"if": own}
    skipped = {"if": "github.event_name == 'workflow_dispatch'"}
    assert not _covered(_FILE, _tree(tmp_path / "direct", _needing(skipped, job)))
    assert not _covered(_FILE, _tree(tmp_path / "chain", _needing(skipped, job, middle={})))
    assert _covered(_FILE, _tree(tmp_path / "control", _needing({}, job)))
    assert _covered(_FILE, _tree(tmp_path / "long", _needing({}, job, middle={})))


@pytest.mark.parametrize("own", ["always()", "${{ always() }}", "!cancelled()"])
def test_a_job_that_runs_whatever_its_needs_did_still_counts(own, tmp_path) -> None:
    skipped = {"if": False}
    assert _covered(_FILE, _tree(tmp_path / "direct", _needing(skipped, {"if": own})))
    assert _covered(_FILE, _tree(tmp_path / "chain", _needing(skipped, {"if": own}, middle={})))


def test_a_needed_job_that_runs_whatever_its_own_needs_did_restores_the_chain(tmp_path) -> None:
    workflow = _needing({"if": False}, middle={"if": "always()"})
    assert _covered(_FILE, _tree(tmp_path, workflow))


def test_a_job_that_needs_a_job_the_workflow_does_not_define_does_not_count(tmp_path) -> None:
    workflow = _needing({})
    workflow["jobs"]["smoke"]["needs"] = ["gate", "absent"]
    assert not _covered(_FILE, _tree(tmp_path, workflow))


def test_jobs_that_need_each_other_do_not_count(tmp_path) -> None:
    workflow = _needing({"needs": "smoke"})
    assert not _covered(_FILE, _tree(tmp_path, workflow))


def test_a_needed_job_whose_failure_is_waved_through_does_not_take_the_job_out(tmp_path) -> None:
    """Only whether the needed job runs matters here; its own tests are judged separately."""
    assert _covered(_FILE, _tree(tmp_path, _needing({"continue-on-error": True})))


@pytest.mark.parametrize(
    "addopts",
    [
        '-k "not test_a"',
        "-m unit",
        "--collect-only",
        "-v --ignore=services/x/tests",
        "\n    -v\n    -k not_a",
        "--strict-markers",
    ],
)
def test_options_in_the_root_ini_reach_every_command(addopts, tmp_path) -> None:
    """Lab receipt c11-1973-v1, P16: ``addopts`` in pytest.ini is read like the command line."""
    ini = f"[pytest]\naddopts = {addopts}\n"
    assert not _covered(_FILE, _tree(tmp_path / "ini", _workflow(), ini=ini))
    script = _tree(tmp_path / "script", _workflow(run="bash scripts/ci/smoke.sh"), _SCRIPT, ini)
    assert not _covered(_FILE, script)
    # ``-o addopts=`` empties the ini's addopts, on the command line or from the environment.
    cleared = _workflow(run="pytest -q -o addopts= services/x/tests")
    assert _covered(_FILE, _tree(tmp_path / "cleared", cleared, ini=ini))
    environment = _workflow(env={"PYTEST_ADDOPTS": "-o addopts="})
    assert _covered(_FILE, _tree(tmp_path / "environment", environment, ini=ini))


@pytest.mark.parametrize(
    "ini",
    [
        "[pytest]\naddopts =\n    -v\n    --tb=short\n",
        "[pytest]\ntestpaths = tests_v9\n",
        "[pytest]\naddopts =\n",
        "[other]\naddopts = -k nothing\n",
    ],
)
def test_an_ini_whose_options_are_understood_leaves_the_commands_in(ini, tmp_path) -> None:
    assert _covered(_FILE, _tree(tmp_path, _workflow(), ini=ini))


def test_an_ignore_in_the_root_ini_leaves_the_other_files_covered(tmp_path) -> None:
    ini = "[pytest]\naddopts = --ignore=services/x/tests/test_b.py\n"
    commands = _tree(tmp_path, _workflow(run="pytest -q services/x"), ini=ini)
    assert _covered(_FILE, commands)
    assert not _covered("services/x/tests/test_b.py", commands)


def test_the_root_ini_of_this_repository_is_read() -> None:
    """The real file has an ``addopts``; an empty reading would mean the parser missed it."""
    assert _ini_addopts(ROOT)


@pytest.mark.parametrize(
    ("extra", "addopts", "ran"),
    [((), None, False), (("-o", "addopts="), None, True), ((), "-o addopts=", True)],
    ids=["ini", "emptied-on-the-command-line", "emptied-from-the-environment"],
)
def test_pytest_itself_obeys_the_ini_options_until_they_are_emptied(
    extra, addopts, ran, tmp_path
) -> None:
    """Ties the reading of the ini's ``addopts`` to what pytest does with it."""
    tests = tmp_path / "services" / "x" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text("def test_target():\n    assert True\n", encoding="utf-8")
    (tests / "test_b.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text('[pytest]\naddopts = -k "not test_a"\n', encoding="utf-8")
    environment = dict(os.environ) | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    environment.pop("PYTEST_ADDOPTS", None)
    if addopts is not None:
        environment["PYTEST_ADDOPTS"] = addopts
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rA", *extra, "services"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "PASSED services/x/tests/test_b.py::test_other" in done.stdout
    assert ("PASSED services/x/tests/test_a.py::test_target" in done.stdout) == ran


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
