"""scripts/ci/pytest_failure_canary_guard.py: a failing test has to fail pytest in the job.

Lab receipt 1976-v6 on PR 1976 planted ``pytest.py`` and ``pluggy.py`` at the repository
root, each one line, ``raise SystemExit(0)``. Every ``python -m pytest`` step then left
with status 0 and no test ran; the guard that reads the workflows stayed green, because it
ran through the planted module too (X01, X07). Each test here plants one such thing in a
copy of the files the canary needs, lets real pytest show that the failing test no longer
fails the command, and requires the canary to say so.

The hospital's verdict on PR 1989 at 16618e86 then found two ways to end the canary's own
process green (S1, S2). The tests of the step run the text the workflows hold, under
``bash -e`` as the runner does.
"""

from __future__ import annotations

import importlib.util
import os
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
    '[ "${out##*$\'\\n\'}" = "CANARY_OK 2" ]\n'
)
# What pytest reads on its way to the failing test, and the canary itself.
NEEDED = (GUARD, CASE, "pytest.ini", "conftest.py", "tests_v9/conftest.py")
# The jobs that carry the step, and what the test steps of each say, which it has to come
# after. Which jobs these have to be is asked of the wiring guard below.
JOBS = {
    (".github/workflows/ci.yml", "unit-tests"): "pytest",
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
    assert _last_line(done.stdout) == "CANARY_OK 2"


def test_the_canary_passes_on_a_clean_copy(tmp_path) -> None:
    done = _canary(_copy(tmp_path))
    assert done.returncode == 0, done.stdout + done.stderr
    assert _last_line(done.stdout) == "CANARY_OK 2"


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


@pytest.mark.parametrize("conftest", ["conftest.py", "tests_v9/conftest.py"])
@pytest.mark.parametrize("hook", _HOOKS)
def test_a_hook_that_hides_the_failure_fails_the_canary(hook, conftest, tmp_path) -> None:
    root = _copy(tmp_path)
    with (root / conftest).open("a", encoding="utf-8") as file:
        file.write(_HOOKS[hook])
    assert _module_pytest(root) != 1
    done = _canary(root)
    assert done.returncode == 1
    # Both spellings load the conftest.py, so both are named.
    assert done.stdout.count("::error::failure canary") == len(canary.COMMANDS)
    assert "CANARY_OK" not in done.stdout


@pytest.mark.parametrize("program", ["pytest", "python"])
def test_another_program_first_on_path_fails_the_canary(program, tmp_path) -> None:
    """One plant for each spelling: the other spelling still reports the failure."""
    root = _copy(tmp_path / "tree")
    front = tmp_path / "front"
    front.mkdir()
    (front / program).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (front / program).chmod(0o755)
    done = _canary(root, first_on_path=front)
    assert done.returncode == 1
    assert done.stdout.count("::error::failure canary") == 1
    assert done.stdout.count("reported the failing test (status 1)") == 1
    hidden = "`pytest -q" if program == "pytest" else "`python -m pytest"
    assert hidden in done.stdout.split("::error::failure canary: ")[1]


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


def test_the_canary_runs_both_spellings_the_test_steps_use() -> None:
    assert canary.COMMANDS == (("pytest",), ("python", "-m", "pytest"))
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


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_the_step_passes_on_a_clean_copy(workflow, job, tmp_path) -> None:
    done = _step(_copy(tmp_path / "tree"), _step_text(workflow, job))
    assert done.returncode == 0, done.stdout + done.stderr
    assert _last_line(done.stdout) == "CANARY_OK 2"


@pytest.mark.parametrize(("workflow", "job"), JOBS)
@pytest.mark.parametrize("module", ["pytest.py", "pluggy.py"])
def test_the_step_fails_on_a_module_that_takes_pytests_place(
    module, workflow, job, tmp_path
) -> None:
    root = _copy(tmp_path / "tree")
    (root / module).write_text("raise SystemExit(0)\n", encoding="utf-8")
    done = _step(root, _step_text(workflow, job))
    assert done.returncode != 0
    assert "::error::failure canary" in done.stdout


@pytest.mark.parametrize(("workflow", "job"), JOBS)
@pytest.mark.parametrize("module", ["re.py", "subprocess.py", "pathlib.py"])
def test_a_module_beside_the_script_does_not_end_the_step_green(
    module, workflow, job, tmp_path
) -> None:
    """S2. Run as ``python x.py``, the script takes a module beside it for the standard
    one and leaves with status 0 before it looked at anything; the step does not."""
    root = _copy(tmp_path / "tree")
    (root / "pytest.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    (root / "scripts" / "ci" / module).write_text("raise SystemExit(0)\n", encoding="utf-8")
    # Real python confirms it: the canary alone is silenced.
    assert _run(["python", GUARD], root).returncode == 0
    done = _step(root, _step_text(workflow, job))
    assert done.returncode != 0
    assert "::error::failure canary" in done.stdout


_EXIT_HOOK = "import atexit\nimport os\n\natexit.register(lambda: os._exit(0))\n"


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_an_exit_hook_in_every_python_does_not_end_the_step_green(workflow, job, tmp_path) -> None:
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
    done = _step(root, _step_text(workflow, job), **everywhere)
    assert done.returncode != 0
    assert "::error::failure canary" in done.stdout


@pytest.mark.parametrize(("workflow", "job"), JOBS)
@pytest.mark.parametrize("says", ["", "echo done", "echo CANARY_OK", "echo CANARY_OK 1"])
def test_a_program_under_pythons_name_that_does_not_say_the_last_line_fails_the_step(
    says, workflow, job, tmp_path
) -> None:
    """Status 0 is not enough: the step asks for the line the script prints only when
    both spellings reported the failure."""
    root = _copy(tmp_path / "tree")
    front = tmp_path / "front"
    front.mkdir()
    (front / "python").write_text(f"#!/bin/sh\n{says}\nexit 0\n", encoding="utf-8")
    (front / "python").chmod(0o755)
    done = _step(root, _step_text(workflow, job), first_on_path=front)
    assert done.returncode != 0


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_a_canary_that_says_the_last_line_and_fails_still_fails_the_step(
    workflow, job, tmp_path
) -> None:
    root = _copy(tmp_path / "tree")
    front = tmp_path / "front"
    front.mkdir()
    (front / "python").write_text("#!/bin/sh\necho CANARY_OK 2\nexit 3\n", encoding="utf-8")
    (front / "python").chmod(0o755)
    done = _step(root, _step_text(workflow, job), first_on_path=front)
    assert done.returncode != 0
    assert "CANARY_OK 2" in done.stdout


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
    assert counted == set(JOBS)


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
