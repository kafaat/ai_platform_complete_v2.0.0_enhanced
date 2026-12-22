"""Every pip-audit ``--ignore-vuln`` is backed by an unexpired waiver, and every waiver is used.

The waiver file is the single place an exception is decided (owner, reason, expiry), and
``scripts/ci/waiver_expiry_guard.py`` fails CI once it expires. An ``--ignore-vuln`` typed into a
workflow or script without a waiver would outlive any expiry; a waiver no command uses would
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
_IGNORE = re.compile(r"--ignore-vuln[ =]([A-Za-z0-9._-]+)")


def _ignored_ids() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    paths = list((ROOT / ".github" / "workflows").glob("*.yml")) + list(
        (ROOT / "scripts").rglob("*.sh")
    )
    for path in paths:
        # Comment lines describe ignores; only commands apply them.
        code = "\n".join(
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
        )
        for match in _IGNORE.finditer(code):
            found.setdefault(match.group(1), set()).add(str(path.relative_to(ROOT)))
    return found


def _waivers() -> dict[str, dict]:
    data = json.loads((ROOT / "config" / "security_exceptions.json").read_text(encoding="utf-8"))
    return {w["id"]: w for w in data["waivers"]}


def test_the_ignore_detector_is_not_vacuous():
    assert _IGNORE.findall("pip-audit -r x --ignore-vuln CVE-1 --ignore-vuln=PYSEC-2") == [
        "CVE-1",
        "PYSEC-2",
    ]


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
