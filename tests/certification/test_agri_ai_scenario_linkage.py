"""Run the standalone advisor contract suite in the repository's offline CI lane."""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.unit
def test_agri_ai_scenario_linkage_offline_contract():
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "unittest",
            "discover",
            "-s",
            "certification/scenarios/agri_ai/ai_linkage",
            "-p",
            "test_ai_scenario_linker.py",
        ],
        cwd=ROOT,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Ran 0 tests" not in result.stderr, result.stderr
