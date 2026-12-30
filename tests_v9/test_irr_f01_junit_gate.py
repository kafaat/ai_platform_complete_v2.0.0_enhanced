"""The irrigation CI suite cannot certify a missing or skipped PostgreSQL case."""

import json
import os
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from scripts.irr_f01.required_cases import COMPENSATION, FRESH, LIVE, UPGRADE, validate

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("suite", "extras"),
    [
        (
            "fresh",
            [
                ("test_irr_f01_compensation_live_pg", COMPENSATION),
                ("test_v195_postgres", FRESH),
            ],
        ),
        (
            "upgrade",
            [
                ("test_irr_f01_compensation_live_pg", COMPENSATION),
                ("test_irr_f01_upgrade_gate_u1_pg", UPGRADE),
            ],
        ),
        ("upgrade-head", [("test_irr_f01_compensation_live_pg", COMPENSATION)]),
    ],
)
def test_required_evidence(tmp_path, suite, extras):
    report = tmp_path / "report.xml"
    root = ET.Element("testsuite")
    for name in LIVE:
        ET.SubElement(
            root, "testcase", classname="tests_v9.test_irr_f01_reservation_live_pg", name=name
        )
    for module, names in extras:
        for name in sorted(names):
            case = ET.SubElement(root, "testcase", classname=module, name=name)
    tree = ET.ElementTree(root)
    tree.write(report)
    validate(report, suite)
    compensation_cases = root.findall("./testcase[@classname='test_irr_f01_compensation_live_pg']")
    for required_case in [case, *compensation_cases]:
        skipped = ET.SubElement(required_case, "skipped")
        tree.write(report)
        with pytest.raises(ValueError, match="unsuccessful case"):
            validate(report, suite)
        required_case.remove(skipped)
        root.remove(required_case)
        tree.write(report)
        with pytest.raises(ValueError, match="missing JUnit cases"):
            validate(report, suite)
        root.append(required_case)


@pytest.mark.parametrize(("status", "filename"), [("passed", "SUCCESS"), ("failed", "FAILURE")])
def test_certification_report_writes_utf8_under_c_locale(tmp_path, status, filename):
    script = Path(__file__).resolve().parents[1] / "scripts/irr_f01/build_report.py"
    if status == "passed":
        _complete_reports(tmp_path)
    subprocess.run(
        [
            sys.executable,
            str(script),
            "--report-dir",
            str(tmp_path),
            "--status",
            status,
            "--stage",
            "complete",
        ],
        env={**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0"},
        check=True,
    )
    report = (tmp_path / f"IRR_F01_{filename}_REPORT.md").read_text(encoding="utf-8")
    assert f"IRR-F01 LOCAL GATE — {status.upper()}" in report
    assert json.loads((tmp_path / "evidence.json").read_text(encoding="utf-8"))["status"] == status


def test_compensation_cases_are_required_in_both_suites_and_listed_in_run_suite():
    """A compensation case that skips or goes missing must fail the certifying run."""
    import inspect
    import re

    import tests_v9.test_irr_f01_compensation_live_pg as compensation

    defined = {
        name
        for name, fn in inspect.getmembers(compensation, inspect.isfunction)
        if name.startswith("test_")
    }
    required = {name.split("[", 1)[0] for name in COMPENSATION}
    assert required == defined
    run_suite = (Path(__file__).resolve().parents[1] / "scripts/irr_f01/run_suite.sh").read_text(
        encoding="utf-8"
    )
    shared_files = re.search(r"files=\((.*?)\)", run_suite, re.S).group(1)
    assert "tests_v9/test_irr_f01_compensation_live_pg.py" in shared_files
    # Gate U1 phase 2 runs the shared list on the same legacy DB after it reaches head.
    assert re.search(r"upgrade-head\)", run_suite), "the head phase must be a selectable suite"


def _complete_reports(directory):
    for phase in ("fresh", "upgrade", "upgrade-head"):
        modules = {
            "test_irr_f01_reservation_live_pg": LIVE,
            "test_irr_f01_compensation_live_pg": COMPENSATION,
        }
        if phase == "fresh":
            modules["test_v195_postgres"] = FRESH
        if phase == "upgrade":
            modules["test_irr_f01_upgrade_gate_u1_pg"] = UPGRADE
        suite = ET.Element("testsuite", tests=str(sum(map(len, modules.values()))))
        for module, names in modules.items():
            for name in sorted(names):
                ET.SubElement(suite, "testcase", classname=module, name=name)
        ET.ElementTree(suite).write(directory / f"{phase}.xml")


@pytest.mark.parametrize("phase", ["fresh", "upgrade", "upgrade-head"])
def test_success_report_requires_each_live_suite(tmp_path, phase):
    script = Path(__file__).resolve().parents[1] / "scripts/irr_f01/build_report.py"
    _complete_reports(tmp_path)
    (tmp_path / f"{phase}.xml").unlink()
    result = subprocess.run(
        [
            sys.executable,
            str(script),
            "--report-dir",
            str(tmp_path),
            "--status",
            "passed",
            "--stage",
            "complete",
        ],
        capture_output=True,
        encoding="utf-8",
    )
    assert result.returncode != 0
    assert f"invalid {phase} evidence" in result.stderr
    assert not (tmp_path / "IRR_F01_SUCCESS_REPORT.md").exists()
    assert not (tmp_path / "evidence.json").exists()
