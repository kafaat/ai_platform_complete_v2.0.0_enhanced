"""scripts/ci/pytest_failure_canary_guard.py: a failing test has to fail pytest in the job.

Lab receipt 1976-v6 on PR 1976 planted ``pytest.py`` and ``pluggy.py`` at the repository
root, each one line, ``raise SystemExit(0)``. Every ``python -m pytest`` step then left
with status 0 and no test ran; the guard that reads the workflows stayed green, because it
ran through the planted module too (X01, X07). Each test here plants one such thing in a
copy of the files the canary needs, lets real pytest show that the failing test no longer
fails the command, and requires the canary to say so.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from fnmatch import fnmatch
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
GUARD = "scripts/ci/pytest_failure_canary_guard.py"
CASE = "tests_v9/fixtures/known_failure_canary.py"
STEP = f"python {GUARD}"
# What pytest reads on its way to the failing test, and the canary itself.
NEEDED = (GUARD, CASE, "pytest.ini", "conftest.py", "tests_v9/conftest.py")
# The jobs that carry the step, and the pytest steps of each it has to come after.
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


def _environment(first_on_path: Path | None = None) -> dict[str, str]:
    """This interpreter's ``python`` and ``pytest`` first on PATH, as a job has them."""
    environment = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_"))}
    folders = [str(Path(sys.executable).parent), environment.get("PATH", "")]
    if first_on_path is not None:
        folders.insert(0, str(first_on_path))
    return environment | {"PATH": os.pathsep.join(folders), "PYTHONDONTWRITEBYTECODE": "1"}


def _run(line: list[str], root: Path, first_on_path: Path | None = None):
    return subprocess.run(  # noqa: S603
        line,
        cwd=root,
        env=_environment(first_on_path),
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


def test_the_canary_passes_on_this_repository() -> None:
    done = _canary(ROOT)
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.count("reported the failing test (status 1)") == len(canary.COMMANDS)


def test_the_canary_passes_on_a_clean_copy(tmp_path) -> None:
    done = _canary(_copy(tmp_path))
    assert done.returncode == 0, done.stdout + done.stderr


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


@pytest.mark.parametrize(("workflow", "job"), JOBS)
def test_the_job_runs_the_canary_after_its_last_pytest_step(workflow, job) -> None:
    """After, because the canary speaks for the tree and the interpreter as they are when
    it runs; and unconditionally, with nothing that waves its failure through."""
    steps = _steps(workflow, job)
    runs = [str(step.get("run") or "") for step in steps]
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
