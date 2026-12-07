#!/usr/bin/env python3
"""Fail closed when the S0-S12 baseline overstates completion or loses evidence.

Checks are explicit (no ``assert``): under ``python -O`` asserts are stripped and the gate
printed PASS without checking anything (route-trace audit PIPE-02, 2026-12-05).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIVE_ONLY = {"S1", "S4", "S6", "S7", "S9", "S12"}


def violations(contract: dict, root: Path = ROOT) -> list[str]:
    errors: list[str] = []
    milestones = contract["milestones"]
    expected = {f"S{i}" for i in range(13)}
    if set(milestones) != expected:
        errors.append("baseline must enumerate S0 through S12 exactly")
    allowed = set(contract["status_vocabulary"])
    for milestone, item in milestones.items():
        if item["status"] not in allowed:
            errors.append(f"{milestone}: unknown status")
        if not item["evidence"]:
            errors.append(f"{milestone}: evidence is required")
        for relative in item["evidence"]:
            if not (root / relative).exists():
                errors.append(f"{milestone}: missing evidence {relative}")
        if milestone in LIVE_ONLY and item["status"] != "live_certification_required":
            errors.append(f"{milestone}: cannot be declared ready by static code")
    return errors


def main() -> int:
    contract = json.loads(
        (ROOT / "docs/architecture/s0_s12_execution_baseline.json").read_text(encoding="utf-8")
    )
    errors = violations(contract)
    if errors:
        for error in errors:
            print(f"S0-S12 execution baseline gate: FAIL — {error}", file=sys.stderr)
        return 1
    print("S0-S12 execution baseline gate: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
