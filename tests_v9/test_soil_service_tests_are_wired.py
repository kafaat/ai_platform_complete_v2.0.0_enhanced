"""Every soil-service test file is run by a workflow.

pytest.ini limits testpaths to tests_v9, so a test file under services/soil-service runs
only when a workflow names it. On #1827 at ffe15822, 20 of its 51 test files were named by
none (245 tests, all passing without a database), among them
test_soil_canonical_duplicate_identity.py, the witness for the depth-rounding fix: the fix
was tested locally and never in CI. The lab found it (#1827, lab note at ffe15822).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
SOIL = ROOT / "services" / "soil-service"
WORKFLOWS = ROOT / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"
PATH = re.compile(r"services/soil-service/[\w./-]+\.py")


def _named(text: str) -> set[str]:
    return set(PATH.findall(text))


def _test_files() -> set[str]:
    return {p.relative_to(ROOT).as_posix() for p in SOIL.rglob("test_*.py")}


def test_every_soil_service_test_file_is_named_by_a_workflow() -> None:
    named = set().union(*(_named(p.read_text(encoding="utf-8")) for p in WORKFLOWS.glob("*.yml")))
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
