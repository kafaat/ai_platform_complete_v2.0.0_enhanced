"""The scanner guard must fail closed even before a real scanner can run.

The mandatory behavioral measurement lives in Secret History Scan and invokes
Gitleaks 8.30.1. These CLI contract tests exercise its setup/error handling only;
substitute executables here are never evidence of secret-detection behavior.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts/ci/gitleaks_fixture_guard.py"


def _run(binary: Path) -> tuple[subprocess.CompletedProcess, dict]:
    result = subprocess.run(
        [sys.executable, str(GUARD), "--gitleaks-bin", str(binary)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    return result, json.loads(result.stdout)


def _scanner_double(tmp_path: Path, version: str, scan_exit: int) -> Path:
    binary = tmp_path / "scanner-double"
    binary.write_text(
        "#!" + sys.executable + "\n"
        "import json, pathlib, sys\n"
        f"if sys.argv[1:] == ['version']:\n print({version!r})\n raise SystemExit(0)\n"
        "pathlib.Path(sys.argv[sys.argv.index('--report-path') + 1]).write_text('[]')\n"
        f"raise SystemExit({scan_exit})\n",
        encoding="utf-8",
    )
    binary.chmod(0o700)
    return binary


def test_missing_scanner_fails_instead_of_skipping(tmp_path):
    result, report = _run(tmp_path / "not-installed")
    assert result.returncode == 1
    assert report["status"] == "ERROR"
    assert report["error_type"] == "FileNotFoundError"


def test_different_scanner_version_is_refused(tmp_path):
    result, report = _run(_scanner_double(tmp_path, "0.0.0", 2))
    assert result.returncode == 1
    assert report["status"] == "ERROR"
    assert report["error_type"] == "ValueError"
    assert "8.30.1" in report["reason"]


def test_scanner_operational_error_is_not_a_passing_scan(tmp_path):
    result, report = _run(_scanner_double(tmp_path, "8.30.1", 3))
    assert result.returncode == 1
    assert report["status"] == "ERROR"
    assert report["error_type"] == "RuntimeError"


def test_empty_report_with_finding_code_still_fails_missing_controls(tmp_path):
    result, report = _run(_scanner_double(tmp_path, "8.30.1", 2))
    assert result.returncode == 1
    assert report["status"] == "FAIL"
    assert report["negative_controls_detected"] == 0
    assert len(report["missing_negative_controls"]) == report["negative_controls"] > 0
