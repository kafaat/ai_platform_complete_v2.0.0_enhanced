"""Every pip-audit ``--ignore-vuln`` is backed by an unexpired waiver, and every waiver is used.

The waiver file is the single place an exception is decided (owner, reason, expiry), and
``scripts/ci/waiver_expiry_guard.py`` fails CI once it expires. An ``--ignore-vuln`` typed into a
workflow, composite action or script (.sh, .bash, .py) without a waiver would outlive any
expiry; a waiver no command uses would
read as protection that is not applied. Added with the CVE-2026-137940 (pillow) exception.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
# Anything pip-audit accepts between the flag and the id: spaces, tabs, "=", a newline (a folded
# YAML scalar), a bash line continuation, or the quotes and comma of an argv list in Python.
_IGNORE = re.compile(r"--ignore-vuln(?:[\s=\"',\\])*([A-Za-z0-9][A-Za-z0-9._-]*)")
_FLAG = re.compile(r"--ignore-vuln\b")
# Every place a CI command or script can call pip-audit: workflow and composite-action YAML under
# .github/, and every .sh, .bash or .py file anywhere in the tree (lab receipts 1997-v1/v2/v3
# found the narrower lists incomplete each time). Excluded, and stated: installed packages and
# caches (_SKIP_DIRS), pytest modules (test_*.py hold planted examples, never CI commands),
# Makefile and Dockerfile commands, and a flag or id assembled at run time.
_SCRIPT_SUFFIXES = {".sh", ".bash", ".py"}
_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".ruff_cache"}


def _scanned_files() -> list[Path]:
    files: list[Path] = []
    for pattern in ("*.yml", "*.yaml"):
        files.extend((ROOT / ".github").rglob(pattern))
    for path in ROOT.rglob("*"):
        if path.suffix not in _SCRIPT_SUFFIXES or not path.is_file():
            continue
        parts = path.relative_to(ROOT).parts
        if _SKIP_DIRS.intersection(parts) or (
            path.suffix == ".py" and path.name.startswith("test_")
        ):
            continue
        files.append(path)
    return sorted(set(files))


def _code(path: Path) -> str:
    """The file without its comment lines: comments describe ignores, commands apply them."""
    return "\n".join(
        line
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
        if not line.lstrip().startswith("#")
    )


def _ignored_ids() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in _scanned_files():
        for match in _IGNORE.finditer(_code(path)):
            found.setdefault(match.group(1), set()).add(str(path.relative_to(ROOT)))
    return found


def _waivers() -> dict[str, dict]:
    data = json.loads((ROOT / "config" / "security_exceptions.json").read_text(encoding="utf-8"))
    return {w["id"]: w for w in data["waivers"]}


@pytest.mark.parametrize(
    "command",
    [
        "pip-audit -r x --ignore-vuln CVE-1",
        "pip-audit -r x --ignore-vuln=CVE-1",
        "pip-audit -r x --ignore-vuln  CVE-1",
        "pip-audit -r x --ignore-vuln\tCVE-1",
        "run: >-\n  pip-audit -r x --ignore-vuln\n  CVE-1",
        "pip-audit -r x --ignore-vuln \\\n    CVE-1",
        'subprocess.run(["pip-audit", "-r", "x", "--ignore-vuln", "CVE-1"])',
    ],
)
def test_the_ignore_detector_reads_every_form_pip_audit_accepts(command):
    assert _IGNORE.findall(command) == ["CVE-1"]


def test_every_ignore_flag_in_a_scanned_file_names_an_advisory():
    """No flag the detector cannot read: each --ignore-vuln yields an id."""
    for path in _scanned_files():
        code = _code(path)
        assert len(_FLAG.findall(code)) == len(_IGNORE.findall(code)), path


def test_the_scan_covers_every_kind_of_file_that_can_run_pip_audit():
    kinds = {p.suffix for p in _scanned_files()}
    assert {".yml", ".sh", ".py"} <= kinds


def test_every_ignored_advisory_has_an_unexpired_waiver():
    waivers = _waivers()
    for vuln, where in _ignored_ids().items():
        assert vuln in waivers, f"{vuln} is ignored in {sorted(where)} without a waiver"
        expiry = waivers[vuln].get("expiry")
        assert expiry and date.fromisoformat(expiry) >= date.today(), (
            f"{vuln}: waiver expired {expiry}"
        )


def test_every_waiver_is_applied_where_it_says():
    ignored = _ignored_ids()
    for vuln, waiver in _waivers().items():
        assert vuln in ignored, f"waiver {vuln} is not applied by any pip-audit command"
        for scope in waiver["scope"].split(","):
            path = scope.split(":", 1)[0]
            assert path in ignored[vuln], f"waiver {vuln} names {path}, which does not ignore it"
