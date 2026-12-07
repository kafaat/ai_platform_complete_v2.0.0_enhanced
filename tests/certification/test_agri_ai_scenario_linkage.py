"""Run the standalone advisor contract suite in the repository's offline CI lane."""

import os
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


@pytest.mark.unit
def test_live_cli_requires_explicit_synthetic_fixture_before_any_probe(tmp_path):
    """A generic execution flag/token cannot authorize projection writes on a real field."""
    output = tmp_path / "receipt.json"
    result = subprocess.run(
        [
            sys.executable,
            "certification/scenarios/agri_ai/ai_linkage/ai_scenario_linker.py",
            "--scenarios",
            "certification/scenarios/agri_ai/SAHOOL_Scenario_Pack_2026-11-30/scenarios.json",
            "--output",
            str(output),
            "--execute-sandbox",
            "--sandbox-url",
            "http://127.0.0.1:9",
            "--case-id",
            "J01-C01",
        ],
        cwd=ROOT,
        env={**os.environ, "SAHOOL_AGENT_TOKEN": "offline-fixture-not-a-credential"},
        capture_output=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "--sandbox-fixture" in result.stderr
    assert not output.exists()
