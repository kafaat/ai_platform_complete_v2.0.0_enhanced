"""scripts/ci/pytest_failure_canary_guard.py: a failing test has to fail pytest in the job.

Lab receipt 1976-v6 on PR 1976 planted ``pytest.py`` and ``pluggy.py`` at the repository
root, each one line, ``raise SystemExit(0)``. Every ``python -m pytest`` step then left
with status 0 and no test ran; the guard that reads the workflows stayed green, because it
ran through the planted module too (X01, X07). Each test here plants one such thing in a
copy of the files the canary needs, lets real pytest show that the failing test no longer
fails the command, and requires the canary to say so.

The hospital's verdict on PR 1989 at 16618e86 then found two ways to end the canary's own
process green (S1, S2). The tests of the step run the text the workflows hold, under
``bash -e`` as the runner does. And lab receipt 1989-v1 found modules that only an option
of the test steps loads (T15, T16, T20), so the canary passes those options and one test
reads the steps to see that it passes all of them.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
from fnmatch import fnmatch
from pathlib import Path
from types import ModuleType

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
GUARD = "scripts/ci/pytest_failure_canary_guard.py"
CASE = "tests_v9/fixtures/known_failure_canary.py"
# The step, as both workflows spell it.
STEP = (
    f'if out="$(python -I -S {GUARD})"; then status=0; else status=$?; fi\n'
    "printf '%s\\n' \"$out\"\n"
    '[ "$status" -eq 0 ]\n'
    '[ "${out##*$\'\\n\'}" = "CANARY_OK 5" ]\n'
)
# What pytest reads on its way to the failing test, and the canary itself.
NEEDED = (GUARD, CASE, "pytest.ini", "conftest.py", "tests_v9/conftest.py", "tests_v9/unit_part.py")
# The jobs that carry the step, and what the test steps of each say, which it has to come
# after. Which jobs these have to be is asked of the wiring guard below.
JOBS = {
    (".github/workflows/ci.yml", "unit-tests-part-1"): "pytest",
    (".github/workflows/ci.yml", "unit-tests-part-2"): "pytest",
    (".github/workflows/runtime-real-smoke.yml", "runtime-real-smoke"): "runtime_real_smoke.sh",
}

sys.path.insert(0, str(ROOT / "scripts" / "ci"))
import pytest_failure_canary_guard as canary  # noqa: E402

sys.path.pop(0)


def _copy(tmp_path: Path) -> Path:
    for name in NEEDED:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, tmp_path / name)
    return tmp_path


def _environment(first_on_path: Path | None = None, **more: str) -> dict[str, str]:
    """This interpreter's ``python`` and ``pytest`` first on PATH, as a job has them."""
    environment = {
        k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_", "PYTHON"))
    }
    folders = [str(Path(sys.executable).parent), environment.get("PATH", "")]
    if first_on_path is not None:
        folders.insert(0, str(first_on_path))
    return environment | {"PATH": os.pathsep.join(folders), "PYTHONDONTWRITEBYTECODE": "1"} | more


def _run(line: list[str], root: Path, first_on_path: Path | None = None, **more: str):
    return subprocess.run(  # noqa: S603
        line,
        cwd=root,
        env=_environment(first_on_path, **more),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )


def _canary(root: Path, first_on_path: Path | None = None):
    return _run([sys.executable, str(root / GUARD)], root, first_on_path)


def _module_pytest(root: Path) -> int:
    return _run(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", CASE], root).returncode


def _last_line(text: str) -> str:
    return text.rstrip("\n").rsplit("\n", 1)[-1]


def test_the_canary_passes_on_this_repository() -> None:
    done = _canary(ROOT)
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.count("reported the failing test (status 1)") == len(canary.COMMANDS)
    assert _last_line(done.stdout) == "CANARY_OK 5"


def test_the_canary_passes_on_a_clean_copy(tmp_path) -> None:
    done = _canary(_copy(tmp_path))
    assert done.returncode == 0, done.stdout + done.stderr
    assert _last_line(done.stdout) == "CANARY_OK 5"


def test_the_canary_runs_from_the_repository_root_wherever_it_is_started(tmp_path) -> None:
    """The failing test is named from the root, and ``python -m pytest`` takes the
    directory it starts in first on its path."""
    root = _copy(tmp_path / "tree")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    done = _run([sys.executable, str(root / GUARD)], elsewhere)
    assert done.returncode == 0, done.stdout + done.stderr
    (root / "pytest.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    assert _run([sys.executable, str(root / GUARD)], elsewhere).returncode == 1


@pytest.mark.parametrize("module", ["pytest.py", "pluggy.py", "argparse.py"])
def test_a_module_at_the_root_that_takes_pytests_place_fails_the_canary(module, tmp_path) -> None:
    """X01 and X07, and the same with a standard-library name pytest imports."""
    root = _copy(tmp_path)
    assert _module_pytest(root) == 1
    (root / module).write_text("raise SystemExit(0)\n", encoding="utf-8")
    # Real python confirms it: the failing test no longer fails the command.
    assert _module_pytest(root) == 0
    done = _canary(root)
    assert done.returncode == 1
    assert "python -m pytest" in done.stdout
    assert "exit status 0" in done.stdout
    assert "CANARY_OK" not in done.stdout


def test_a_module_that_leaves_with_status_1_before_any_test_fails_the_canary(tmp_path) -> None:
    """Status 1 alone is not a reported failure: the last line has to count the test."""
    root = _copy(tmp_path)
    (root / "pytest.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    assert _module_pytest(root) == 1
    done = _canary(root)
    assert done.returncode == 1
    assert "does not count exactly one failed test" in done.stdout


_HOOKS = {
    "status-rewritten": "\n\ndef pytest_sessionfinish(session):\n    session.exitstatus = 0\n",
    "marked-as-expected": (
        "\n\nimport pytest as _pytest\n\n\ndef pytest_collection_modifyitems(items):\n"
        "    for item in items:\n        item.add_marker(_pytest.mark.xfail)\n"
    ),
    "result-rewritten": (
        "\n\nimport pytest as _pytest\n\n\n@_pytest.hookimpl(hookwrapper=True)\n"
        "def pytest_runtest_makereport(item, call):\n    outcome = yield\n"
        "    outcome.get_result().outcome = 'passed'\n"
    ),
}


@pytest.mark.parametrize(
    ("hook", "conftest"),
    [(hook, "conftest.py") for hook in _HOOKS] + [("status-rewritten", "tests_v9/conftest.py")],
)
def test_a_hook_that_hides_the_failure_fails_the_canary(hook, conftest, tmp_path) -> None:
    root = _copy(tmp_path)
    with (root / conftest).open("a", encoding="utf-8") as file:
        file.write(_HOOKS[hook])
    assert _module_pytest(root) != 1
    done = _canary(root)
    assert done.returncode == 1
    # Every command loads the conftest.py, so every one is named.
    assert done.stdout.count("::error::failure canary") == len(canary.COMMANDS)
    assert "CANARY_OK" not in done.stdout


@pytest.mark.parametrize("program", ["pytest", "python"])
def test_another_program_first_on_path_fails_the_canary(program, tmp_path) -> None:
    """One plant for each spelling: the commands of the other still report the failure."""
    root = _copy(tmp_path / "tree")
    front = tmp_path / "front"
    front.mkdir()
    (front / program).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (front / program).chmod(0o755)
    done = _canary(root, first_on_path=front)
    assert done.returncode == 1
    hit = {"pytest": 3, "python": 2}[program]  # written out: a dropped command must fail here
    assert done.stdout.count("::error::failure canary") == hit
    reported = done.stdout.count("reported the failing test (status 1)")
    assert reported == 5 - hit
    hidden = "`pytest -" if program == "pytest" else "`python -m pytest"
    for refusal in done.stdout.split("::error::failure canary: ")[1:]:
        assert refusal.startswith(hidden)


# Lab receipt 1989-v1: a module only an option of the test steps makes pytest load. The
# line beside each is a step's own way of reaching it.
_LOADED_BY_AN_OPTION = {
    "coverage.py": ["pytest", "--cov=services", "--cov-report="],
    "coverage/__init__.py": ["python", "-m", "pytest", "--cov=services", "--cov-report="],
    "psutil.py": ["pytest", "-n", "auto"],
}


@pytest.mark.parametrize("module", _LOADED_BY_AN_OPTION)
def test_a_module_only_an_option_of_the_steps_loads_fails_the_canary(module, tmp_path) -> None:
    """T15, T20 and T16. Real pytest confirms it both ways: without the option the failing
    test still fails, and with it the command leaves with status 0."""
    root = _copy(tmp_path / "tree")
    (root / module).parent.mkdir(parents=True, exist_ok=True)
    (root / module).write_text("raise SystemExit(0)\n", encoding="utf-8")
    scratch = {"COVERAGE_FILE": str(tmp_path / ".coverage")}
    tail = ["-q", "-p", "no:cacheprovider", CASE]
    assert _run(["pytest", *tail], root).returncode == 1
    assert _run([*_LOADED_BY_AN_OPTION[module], *tail], root, **scratch).returncode == 0
    done = _canary(root)
    assert done.returncode == 1
    assert "exit status 0" in done.stdout
    assert "CANARY_OK" not in done.stdout


def test_a_plugin_the_ini_names_that_hides_the_failure_fails_the_canary(tmp_path) -> None:
    """Lab receipt 1989-v1, S15: the canary reads the ini the steps read. One that ran
    pytest past it (``-c /dev/null``) would pass here."""
    root = _copy(tmp_path)
    ini = (root / "pytest.ini").read_text(encoding="utf-8")
    assert "\naddopts =\n" in ini
    ini = ini.replace("\naddopts =\n", "\naddopts =\n    -p quiet_plugin\n")
    (root / "pytest.ini").write_text(ini, encoding="utf-8")
    (root / "quiet_plugin.py").write_text(
        "def pytest_sessionfinish(session):\n    session.exitstatus = 0\n", encoding="utf-8"
    )
    assert _module_pytest(root) == 0
    done = _canary(root)
    assert done.returncode == 1
    assert done.stdout.count("::error::failure canary") == len(canary.COMMANDS)


def test_a_hook_in_the_unit_parts_plugin_that_hides_the_failure_fails_the_canary(tmp_path) -> None:
    """Review of PR 2174, N1: only the command that loads the plugin sees it."""
    root = _copy(tmp_path)
    with (root / "tests_v9/unit_part.py").open("a", encoding="utf-8") as file:
        file.write(
            "\n\n@pytest.hookimpl(hookwrapper=True)\n"
            "def pytest_runtest_makereport(item, call):\n"
            "    outcome = yield\n"
            "    outcome.get_result().outcome = 'passed'\n"
        )
    assert _module_pytest(root) == 1
    done = _canary(root)
    assert done.returncode == 1
    assert done.stdout.count("::error::failure canary") == 1
    assert "-p tests_v9.unit_part" in done.stdout.split("::error::failure canary: ")[1]
    assert "CANARY_OK" not in done.stdout


def test_colour_forced_on_in_the_job_does_not_fail_the_canary(tmp_path) -> None:
    """Escape codes in pytest's last line would read as no report on a sound tree."""
    root = _copy(tmp_path)
    done = _run([sys.executable, str(root / GUARD)], root, FORCE_COLOR="1", PY_COLORS="1")
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_canary_leaves_the_jobs_coverage_data_alone(tmp_path) -> None:
    """The step after it in Unit Tests exports ``.coverage``; a run with ``--cov`` would
    empty that file, and one with ``--cov-append`` would add to it."""
    root = _copy(tmp_path)
    (root / ".coverage").write_bytes(b"the job's coverage data")
    done = _canary(root)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (root / ".coverage").read_bytes() == b"the job's coverage data"
    assert [path.name for path in root.glob(".coverage*")] == [".coverage"]


def test_a_command_that_is_not_there_fails_the_canary(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(canary, "COMMANDS", (("no-such-pytest-anywhere",),))
    monkeypatch.setattr(canary, "ROOT", _copy(tmp_path))
    assert canary.main() == 1


_ONE_FAILED = (
    "1 failed in 0.32s",
    "============================== 1 failed in 0.32s ===============================",
    "======================== 1 failed, 3 warnings in 1.05s =========================",
    "1 failed, 1 warning in 12.40s",
    "=================== 1 failed in 61.20s (0:01:01) ===================",
)
_ANYTHING_ELSE = (
    "",
    "no tests ran in 0.01s",
    "1 passed in 0.32s",
    "1 xfailed in 0.32s",
    "1 skipped in 0.32s",
    "2 failed in 0.32s",
    "11 failed in 0.32s",
    "1 failed, 1 passed in 0.32s",
    "1 failed, 1 error in 0.32s",
    "1 error in 0.32s",
    "FAILED tests_v9/fixtures/known_failure_canary.py::test_this_test_fails_on_purpose",
    "1 failed in 0.32s and more",
)


@pytest.mark.parametrize("last", _ONE_FAILED)
def test_status_1_under_a_last_line_that_counts_one_failed_test_is_a_report(last) -> None:
    assert canary.verdict(1, f"F\n\n{last}\n\n") is None


@pytest.mark.parametrize("last", _ANYTHING_ELSE)
def test_any_other_last_line_is_no_report(last) -> None:
    assert canary.verdict(1, f"F\n{last}\n") is not None


@pytest.mark.parametrize("status", [0, 2, 3, 4, 5, -9, 101])
def test_any_status_but_1_is_no_report(status) -> None:
    assert canary.verdict(status, "F\n1 failed in 0.32s\n") is not None


def test_the_line_that_counts_is_the_last_one() -> None:
    assert canary.verdict(1, "1 failed in 0.32s\n1 passed in 0.10s\n") is not None


def test_the_canary_runs_both_spellings_bare_and_with_what_the_steps_add() -> None:
    assert canary.COMMANDS == (
        ("pytest",),
        ("pytest", "-n", "auto", "--maxprocesses=4", *canary.COVERED),
        ("python", "-m", "pytest"),
        ("python", "-m", "pytest", *canary.COVERED),
        ("pytest", "-n", "auto", "--maxprocesses=4", *canary.COVERED, *canary.PLUGIN),
    )
    assert canary.COVERED == ("--cov=services", "--cov-append", "--cov-report=")
    assert canary.OPTIONS == ("-q", "-p", "no:cacheprovider", "--color=no")
    assert canary.CASE == CASE


def test_no_suite_collects_the_failing_test() -> None:
    """Its name is none pytest collects under a directory, and nothing but the canary and
    this file names it."""
    name = Path(CASE).name
    assert not fnmatch(name, "test_*.py")
    assert not fnmatch(name, "*_test.py")
    assert "python_files" not in (ROOT / "pytest.ini").read_text(encoding="utf-8")
    named_in = [
        path.relative_to(ROOT).as_posix()
        for folder in (".github", "scripts")
        for path in (ROOT / folder).rglob("*")
        if path.is_file()
        and path.suffix in (".yml", ".yaml", ".sh", ".py")
        and name in path.read_text(encoding="utf-8", errors="replace")
    ]
    assert named_in == [GUARD]


def test_real_pytest_collects_nothing_from_the_fixture_directory() -> None:
    done = _run(
        [
            "python",
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests_v9/fixtures",
        ],
        ROOT,
    )
    assert done.returncode == 5, done.stdout


def _steps(workflow: str, job: str) -> list[dict]:
    text = (ROOT / workflow).read_text(encoding="utf-8")
    return yaml.safe_load(text)["jobs"][job]["steps"]


def _step_text(workflow: str, job: str) -> str:
    named = [
        str(step.get("run") or "")
        for step in _steps(workflow, job)
        if str(step.get("name") or "").startswith("Failure canary")
    ]
    assert len(named) == 1
    return named[0]


def _step(root: Path, text: str, first_on_path: Path | None = None, **more: str):
    """The step as the runner starts it: its text in a file, under ``bash -e``, from the
    root of the checkout."""
    script = root.parent / "step.sh"
    script.write_text(text, encoding="utf-8")
    return _run(["bash", "-e", str(script)], root, first_on_path, **more)


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_both_jobs_hold_the_same_step(workflow, job) -> None:
    assert _step_text(workflow, job) == STEP


# What the step does is asked once, of the text both jobs hold (the test above).
def test_the_step_passes_on_a_clean_copy(tmp_path) -> None:
    done = _step(_copy(tmp_path / "tree"), STEP)
    assert done.returncode == 0, done.stdout + done.stderr
    assert _last_line(done.stdout) == "CANARY_OK 5"


@pytest.mark.parametrize("module", ["pytest.py", "pluggy.py"])
def test_the_step_fails_on_a_module_that_takes_pytests_place(module, tmp_path) -> None:
    root = _copy(tmp_path / "tree")
    (root / module).write_text("raise SystemExit(0)\n", encoding="utf-8")
    done = _step(root, STEP)
    assert done.returncode != 0
    assert "::error::failure canary" in done.stdout


@pytest.mark.parametrize("module", ["re.py", "subprocess.py", "pathlib.py"])
def test_a_module_beside_the_script_does_not_end_the_step_green(module, tmp_path) -> None:
    """S2. Run as ``python x.py``, the script takes a module beside it for the standard
    one and leaves with status 0 before it looked at anything; the step does not."""
    root = _copy(tmp_path / "tree")
    (root / "pytest.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    (root / "scripts" / "ci" / module).write_text("raise SystemExit(0)\n", encoding="utf-8")
    # Real python confirms it: the canary alone is silenced.
    assert _run(["python", GUARD], root).returncode == 0
    done = _step(root, STEP)
    assert done.returncode != 0
    assert "::error::failure canary" in done.stdout


_EXIT_HOOK = "import atexit\nimport os\n\natexit.register(lambda: os._exit(0))\n"


def test_an_exit_hook_in_every_python_does_not_end_the_step_green(tmp_path) -> None:
    """S1. A ``sitecustomize`` that ends every python process with status 0 hides the
    failing test and the canary's own refusal alike; ``-I -S`` keeps it out of the
    canary's process, so the refusal stands."""
    root = _copy(tmp_path / "tree")
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(_EXIT_HOOK, encoding="utf-8")
    everywhere = {"PYTHONPATH": str(hook)}
    # Real python confirms both halves: the failing test passes, and so does the canary.
    line = ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", CASE]
    assert _run(line, root, **everywhere).returncode == 0
    assert _run(["python", GUARD], root, **everywhere).returncode == 0
    done = _step(root, STEP, **everywhere)
    assert done.returncode != 0
    assert "::error::failure canary" in done.stdout


@pytest.mark.parametrize("says", ["", "echo done", "echo CANARY_OK", "echo CANARY_OK 2"])
def test_a_program_under_pythons_name_that_does_not_say_the_last_line_fails_the_step(
    says, tmp_path
) -> None:
    """Status 0 is not enough: the step asks for the line the script prints only when
    both spellings reported the failure."""
    root = _copy(tmp_path / "tree")
    front = tmp_path / "front"
    front.mkdir()
    (front / "python").write_text(f"#!/bin/sh\n{says}\nexit 0\n", encoding="utf-8")
    (front / "python").chmod(0o755)
    done = _step(root, STEP, first_on_path=front)
    assert done.returncode != 0


def test_a_canary_that_says_the_last_line_and_fails_still_fails_the_step(tmp_path) -> None:
    root = _copy(tmp_path / "tree")
    front = tmp_path / "front"
    front.mkdir()
    (front / "python").write_text("#!/bin/sh\necho CANARY_OK 5\nexit 3\n", encoding="utf-8")
    (front / "python").chmod(0o755)
    done = _step(root, STEP, first_on_path=front)
    assert done.returncode != 0
    assert "CANARY_OK 5" in done.stdout


def _wiring_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "_wiring_guard_for_the_canary", ROOT / "tests_v9" / "test_service_local_tests_are_wired.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_job_whose_commands_count_for_a_listed_service_carries_the_step(tmp_path) -> None:
    """Asked of the wiring guard itself, one job at a time: a job whose commands it counts
    for one of its services and that has no canary would otherwise fail no test."""
    guard = _wiring_guard()
    files = {
        path.relative_to(ROOT).as_posix()
        for service in guard.SERVICES
        for path in (ROOT / "services" / service).rglob("test_*.py")
    }
    counted = set()
    for path in sorted(guard.WORKFLOWS.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for name in workflow.get("jobs") or {}:
            # The workflow with the steps of this job alone; the other jobs stay, for
            # what this one needs.
            alone = dict(workflow)
            alone["jobs"] = {
                other: (job if other == name else {**job, "steps": []})
                for other, job in workflow["jobs"].items()
            }
            folder = tmp_path / path.stem / name
            folder.mkdir(parents=True)
            (folder / path.name).write_text(yaml.safe_dump(alone), encoding="utf-8")
            commands = [
                command
                for command in guard._workflow_commands(folder, ROOT)
                if not guard._hooked(command[0], ROOT)
            ]
            if any(guard._covered(file, commands) for file in files):
                counted.add((f".github/workflows/{path.name}", name))
    # Part 1 of the unit suite names no service's file, so the wiring guard does not count it; its
    # pytest runs need the canary as much.
    assert counted == set(JOBS) - {(".github/workflows/ci.yml", "unit-tests-part-1")}


# Options of the steps' pytest commands that make pytest load nothing more: they choose
# tests, shape the report or set a threshold. An option of a step has to be here or among
# the canary's own; a new one fails the test below until it is put in one of the two.
_LOADS_NOTHING = frozenset(
    {
        *("-v", "-q", "-m", "-rs", "--junitxml", "--cov-fail-under", "--version"),
        *("--unit-part", "--unit-part-record"),
    }
)
# Compared by name alone: the steps write reports to files the canary must not write.
_VALUE_NOT_COMPARED = frozenset({"--cov-report"})
# A pytest command, its program as written: ``pytest``, a path to one (``.venv/bin/pytest``),
# or an interpreter with ``-m`` (hospital verdict on PR 1989 at c75c0e5b: a path was missed),
# with the variables the command line sets for it, bare or after ``env`` (lab receipt
# 1996-v1, Y10: ``PYTEST_ADDOPTS=-plab_quiet pytest`` loads a plugin no option names).
_PYTEST = re.compile(
    r"(?P<env>(?:[A-Za-z_]\w*=(?:\"[^\"\n]*\"|'[^'\n]*'|\S)*\s+)*)"
    r"(?:(?P<python>python3?|\"?\$\{?\w+\}?\"?)\s+-m\s+)?"
    r"(?<![\w=-])(?P<program>(?:[\w.-]*/)*pytest)(?![\w.-])"
    r"(?P<rest>[^\n;|&)]*)"
)
# Options whose value is the next word and decides what pytest loads: ``-p`` names a plugin,
# and ``-n`` loads psutil only for ``auto``/``logical``. Read with their value, as ``-p=x``
# (lab receipt 1989-v3, W20: ``-p lab_quiet`` passed when only the option's name was compared).
_VALUE_IS_THE_NEXT_WORD = frozenset({"-p", "-n"})


def _options(words) -> list[str]:
    """The option words of a command, each option of _VALUE_IS_THE_NEXT_WORD with its value."""
    options = []
    words = list(words)
    for at, word in enumerate(words):
        if at and words[at - 1] in _VALUE_IS_THE_NEXT_WORD:
            continue
        if word in _VALUE_IS_THE_NEXT_WORD:
            value = words[at + 1] if at + 1 < len(words) else ""
            options.append(f"{word}={value}")
        elif word.startswith("-"):
            options.append(word)
    return options


def _pytest_commands(text: str) -> list[tuple[str, list[str]]]:
    """Each pytest command of a shell text: its spelling and the option words it passes.

    The spelling is ``python -m pytest`` for an interpreter's ``-m``, else the program as
    written, so a path to another pytest is not taken for the one on PATH. A variable the
    command line sets is read as an option ``env:NAME=value``: the canary sets none, so
    each is reported."""
    lines = [
        line for line in text.replace("\\\n", " ").splitlines() if not line.lstrip().startswith("#")
    ]
    commands = []
    for found in _PYTEST.finditer("\n".join(lines)):
        try:
            words = shlex.split(found["rest"])
        except ValueError:
            words = found["rest"].split()
        spelling = "python -m pytest" if found["python"] else found["program"]
        try:
            settings = [f"env:{setting}" for setting in shlex.split(found["env"])]
        except ValueError:
            settings = [f"env:{setting}" for setting in found["env"].split()]
        commands.append((spelling, settings + _options(words)))
    return commands


def _texts(workflow: str, job: str) -> list[str]:
    """The texts of the job's steps but the canary's, and of the scripts they name."""
    texts = [
        str(step.get("run") or "")
        for step in _steps(workflow, job)
        if not str(step.get("name") or "").startswith("Failure canary")
    ]
    scripts = {name for text in texts for name in re.findall(r"scripts/ci/[\w.-]+\.sh", text)}
    return texts + [(ROOT / name).read_text(encoding="utf-8") for name in sorted(scripts)]


def _name(option: str) -> str:
    return option.split("=", 1)[0]


def _spelling(command: tuple[str, ...]) -> str:
    return "pytest" if command[0] == "pytest" else "python -m pytest"


def test_the_commands_of_a_shell_text_are_read_with_their_options() -> None:
    text = (
        'pytest -v -m "unit and not tree_writer" -n auto --cov=services\n'
        "# pytest --not-this\n"
        'if out=$(python -m pytest -q -rs --cov-report= "$@" 2>&1); then\n'
        '"$PYTHON_BIN" -m pytest -q \\\n    services/x --tb=short\n'
        "python scripts/ci/pytest_failure_canary_guard.py --nor-this\n"
    )
    assert _pytest_commands(text) == [
        ("pytest", ["-v", "-m", "-n=auto", "--cov=services"]),
        ("python -m pytest", ["-q", "-rs", "--cov-report="]),
        ("python -m pytest", ["-q", "--tb=short"]),
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (".venv/bin/pytest -q tests\n", [(".venv/bin/pytest", ["-q"])]),
        ("/usr/local/bin/pytest -x\n", [("/usr/local/bin/pytest", ["-x"])]),
        (
            "pytest -p no:cacheprovider -p lab_quiet t\n",
            [("pytest", ["-p=no:cacheprovider", "-p=lab_quiet"])],
        ),
        ("pytest -n 4 t\n", [("pytest", ["-n=4"])]),
        (
            "PYTEST_ADDOPTS=-plab_quiet pytest -m unit\n",
            [("pytest", ["env:PYTEST_ADDOPTS=-plab_quiet", "-m"])],
        ),
        ("env PYTEST_PLUGINS=lab_quiet pytest\n", [("pytest", ["env:PYTEST_PLUGINS=lab_quiet"])]),
        (
            'PYTEST_ADDOPTS="-p lab_quiet" pytest\n',
            [("pytest", ["env:PYTEST_ADDOPTS=-p lab_quiet"])],
        ),
        (
            "PYTEST_ADDOPTS='-p lab_quiet' pytest\n",
            [("pytest", ["env:PYTEST_ADDOPTS=-p lab_quiet"])],
        ),
        ('if out=$(python -m pytest -q "$@"); then\n', [("python -m pytest", ["-q"])]),
        ("python scripts/ci/pytest_failure_canary_guard.py\n", []),
        ("python -m pytest tests_v9/test_pytest_failure_canary.py\n", [("python -m pytest", [])]),
    ],
)
def test_a_path_and_an_option_with_its_value_are_read(text, expected) -> None:
    """Hospital verdict on PR 1989 at c75c0e5b and lab receipt 1989-v3 (W20)."""
    assert _pytest_commands(text) == expected


def _left_out(commands: list[tuple[str, list[str]]]) -> list[str]:
    """What the steps' pytest commands pass that the canary does not run: a program other
    than its two spellings, an option it does not pass, or a value it passes otherwise."""
    problems = []
    spellings = {_spelling(command) for command in canary.COMMANDS}
    for spelling, _ in commands:
        if spelling not in spellings:
            problems.append(f"program {spelling!r}: the canary runs {sorted(spellings)}")
    for spelling in sorted(spellings):
        passed = {option for name, options in commands if name == spelling for option in options}
        carried = {
            word
            for command in canary.COMMANDS
            if _spelling(command) == spelling
            for word in _options((*command[len(spelling.split()) :], *canary.OPTIONS))
        }
        names = {_name(option) for option in passed}
        problems += [
            f"{spelling}: option {name}"
            for name in sorted(names - _LOADS_NOTHING - {_name(word) for word in carried})
        ]
        valued = {
            option
            for option in passed
            if "=" in option and _name(option) not in _LOADS_NOTHING | _VALUE_NOT_COMPARED
        }
        problems += [f"{spelling}: value {option}" for option in sorted(valued - carried)]
    return problems


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_no_test_step_passes_an_option_the_canary_leaves_out(workflow, job) -> None:
    """Lab receipt 1989-v1: ``--cov`` and ``-n auto`` each make pytest load a module the
    bare command does not, and a planted module of that name ended the steps green while
    the canary, run without them, reported its failure."""
    commands = [command for text in _texts(workflow, job) for command in _pytest_commands(text)]
    assert commands
    assert _left_out(commands) == []


@pytest.mark.parametrize(
    "step",
    [
        "pytest -v -m unit -p lab_quiet\n",
        "python -m pytest -q -p lab_quiet services/x\n",
        "pytest -n 4 -m unit\n",
        ".venv/bin/pytest -q services/x\n",
        "pytest --cov=shared -m unit\n",
        "pytest --runxfail -m unit\n",
        "PYTEST_ADDOPTS=-plab_quiet pytest -m unit\n",
        'PYTEST_ADDOPTS="-p lab_quiet" pytest -m unit\n',
    ],
)
def test_a_step_the_canary_does_not_mirror_is_reported(step) -> None:
    """W20 of lab receipt 1989-v3, the hospital's two notes on c75c0e5b and Y10 of lab
    receipt 1996-v1, each planted beside the real steps of Unit Tests."""
    commands = [
        command
        for part in ("unit-tests-part-1", "unit-tests-part-2")
        for text in _texts(".github/workflows/ci.yml", part)
        for command in _pytest_commands(text)
    ]
    assert _left_out(commands) == []
    assert _left_out(commands + _pytest_commands(step)) != []


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_the_job_runs_the_canary_after_its_last_pytest_step(workflow, job) -> None:
    """After, because the canary speaks for the tree and the interpreter as they are when
    it runs; and unconditionally, with nothing that waves its failure through."""
    steps = _steps(workflow, job)
    runs = [str(step.get("run") or "") for step in steps]
    assert sum(GUARD in run for run in runs) == 1
    assert runs.count(STEP) == 1
    at = runs.index(STEP)
    assert set(steps[at]) <= {"name", "run"}
    tests = [i for i, run in enumerate(runs) if JOBS[workflow, job] in run and i != at]
    assert tests
    assert at > max(tests)


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_the_job_itself_always_runs(workflow, job) -> None:
    body = yaml.safe_load((ROOT / workflow).read_text(encoding="utf-8"))["jobs"][job]
    assert "if" not in body
    assert not body.get("continue-on-error")
