"""Every soil-service test file is named in an executable workflow step.

pytest.ini limits testpaths to tests_v9, so a test file under services/soil-service runs
only when a workflow names it. On #1827 at ffe15822, 20 of its 51 test files were named by
none (245 tests, all passing without a database), among them
test_soil_canonical_duplicate_identity.py, the witness for the depth-rounding fix: the fix
was tested locally and never in CI. The lab found it (#1827, lab note at ffe15822).
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SOIL = ROOT / "services" / "soil-service"
WORKFLOWS = ROOT / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"
PATH = re.compile(r"services/soil-service/[\w./-]+\.py")
# pytest options whose operand names a file to leave out, not one to run.
EXCLUDING = frozenset({"--ignore", "--ignore-glob", "--deselect"})


def _named(text: str) -> set[str]:
    """Collect explicit file arguments of the two supported test commands."""
    named: set[str] = set()
    for line in text.replace("\\\n", " ").splitlines():
        if not re.match(r"^\s*(?:run_group|pytest)(?:\s|$)", line):
            continue
        args = shlex.split(line, comments=True)
        named.update(
            arg
            for previous, arg in zip(args, args[1:], strict=False)
            if PATH.fullmatch(arg) and previous not in EXCLUDING
        )
    return named


def _workflow_named(text: str) -> set[str]:
    if not PATH.search(text):
        return set()
    workflow = yaml.safe_load(text) or {}
    return {
        path
        for job in workflow.get("jobs", {}).values()
        for step in job.get("steps", [])
        for path in _named(step.get("run") or "")
    }


def _test_files() -> set[str]:
    return {p.relative_to(ROOT).as_posix() for p in SOIL.rglob("test_*.py")}


def test_every_soil_service_test_file_is_named_by_a_workflow() -> None:
    named = set().union(
        *(_workflow_named(p.read_text(encoding="utf-8")) for p in WORKFLOWS.glob("*.yml"))
    )
    files = _test_files()
    assert len(files) >= 51
    assert sorted(files - named) == []


def test_the_depth_rounding_witness_runs_in_the_unit_group() -> None:
    groups = [
        line
        for line in CI.read_text(encoding="utf-8").splitlines()
        if line.lstrip().startswith("run_group services/soil-service/")
    ]
    assert len(groups) == 1
    assert "services/soil-service/test_soil_canonical_duplicate_identity.py" in _named(groups[0])


def test_path_matching_is_exact_not_a_prefix() -> None:
    text = "run_group services/soil-service/test_soil_p1_products.py"
    assert "services/soil-service/test_soil_p1.py" not in _named(text)


def test_workflow_comment_or_non_command_cannot_certify_a_file() -> None:
    text = """
    jobs:
      soil:
        steps:
          - name: services/soil-service/test_label_only.py
            run: |
              # pytest services/soil-service/test_comment_only.py
              echo services/soil-service/test_echo_only.py
              pytest services/soil-service/test_live.py # services/soil-service/test_inline_comment.py
              run_group services/soil-service/test_unit.py
          # - run: pytest services/soil-service/test_yaml_comment.py
    """
    assert _workflow_named(text) == {
        "services/soil-service/test_live.py",
        "services/soil-service/test_unit.py",
    }


def test_pytest_continuation_and_exact_file_arguments() -> None:
    text = r"""
        pytest -v \
          services/soil-service/test_live.py \
          services/soil-service/test_other.py.bak
    """
    assert _named(text) == {"services/soil-service/test_live.py"}


@pytest.mark.parametrize("option", ["--deselect", "--ignore", "--ignore-glob"])
def test_an_excluded_file_is_not_counted_as_run(option: str) -> None:
    left_out = "services/soil-service/tests/test_left_out.py"
    kept = "services/soil-service/tests/test_kept.py"
    assert _named(f"pytest -q {option} {left_out} {kept}") == {kept}
    assert _named(f"pytest -q {option}={left_out} {kept}") == {kept}
    assert _named(f"run_group {kept} {option} {left_out}") == {kept}


def test_a_folded_run_block_is_read_as_the_single_command_the_shell_runs() -> None:
    text = """
    jobs:
      soil:
        steps:
          - run: >
              pytest -q
              services/soil-service/test_folded.py
          - run: >
              echo
              pytest services/soil-service/test_only_echoed.py
    """
    assert _workflow_named(text) == {"services/soil-service/test_folded.py"}


def test_pytest_text_outside_a_run_value_cannot_certify_a_file() -> None:
    text = """
    jobs:
      soil:
        steps:
          - uses: example/script-action@0000000000000000000000000000000000000000
            with:
              script: |
                pytest services/soil-service/test_action_input.py
            env:
              NOTE: |
                run_group services/soil-service/test_env_value.py
    """
    assert _workflow_named(text) == set()
    # the raw text does start those lines with a test command; only the step's `run` counts
    assert _named(text) == {
        "services/soil-service/test_action_input.py",
        "services/soil-service/test_env_value.py",
    }
