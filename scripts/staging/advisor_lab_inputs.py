#!/usr/bin/env python3
"""Check advisor qualification inputs or exercise the owner fixtures in a disposable lab."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "services" / "qdrant-seed")]

from list_review_candidates import payload_excerpts  # noqa: E402

from shared.ai.reference_approvals import (  # noqa: E402
    MANIFEST_PATH,
    ApprovalManifestError,
    generation_hold_reason,
    index_approvals,
    load_manifest,
)
from shared.ai.seed_claims import seed_claim_details  # noqa: E402


def check_inputs(args: argparse.Namespace) -> tuple[int, dict]:
    scope = (args.tenant_id, args.crop, args.region, args.jurisdiction)
    report = {
        "scope": "qualification_input_preflight",
        "authority_promotion": False,
        "status": "BLOCKED",
        "approval_records": 0,
        "excerpt_count": 0,
        "matching_approved_excerpts": 0,
    }
    blockers = []
    try:
        approvals = index_approvals(load_manifest(args.approvals))
    except ApprovalManifestError:
        return 2, {**report, "blockers": ["invalid_or_unreadable_approval_manifest"]}
    report["approval_records"] = len(approvals)
    if not approvals:
        blockers.append("reviewed_approvals_missing")

    if args.payloads is None:
        blockers.append("corpus_export_missing")
    else:
        if not all(isinstance(item, str) and item.strip() for item in scope):
            return 2, {**report, "blockers": [*blockers, "explicit_field_scope_required"]}
        if args.tenant_id.strip() in {"__global__", "__seed_quarantine__"}:
            return 2, {**report, "blockers": [*blockers, "reserved_tenant"]}
        try:
            rows = payload_excerpts(args.payloads)
        except (OSError, ValueError):
            return 2, {**report, "blockers": [*blockers, "invalid_or_unreadable_corpus_export"]}
        report["excerpt_count"] = len(rows)
        held = Counter()
        for row in rows:
            if row.get("tenant_id") not in (args.tenant_id, "__global__"):
                reason = "outside_tenant_scope"
            elif seed_claim_details(row):
                reason = "seed_claim_not_verified_against_original"
            else:
                reason = generation_hold_reason(
                    row,
                    approvals,
                    crop=args.crop,
                    region=args.region,
                    jurisdiction=args.jurisdiction,
                )
            if reason is None:
                report["matching_approved_excerpts"] += 1
            else:
                held[reason] += 1
        report["held_reasons"] = dict(held)
        if not report["matching_approved_excerpts"]:
            blockers.append("no_approved_excerpt_matches_field_scope")
    if blockers:
        return 3, {**report, "blockers": blockers}
    return 0, {**report, "status": "INPUTS_MATCHED", "blockers": []}


def _isolated_db_target(key: str) -> tuple[str, int] | None:
    try:
        target = urlsplit(os.getenv(key, ""))
        port = target.port
    except ValueError:
        return None
    if (
        target.scheme in {"postgresql", "postgres"}
        and target.hostname in {"localhost", "127.0.0.1", "::1"}
        and port is not None
        and target.path == "/evidence_lab"
        and bool(target.username and target.password)
        and not (target.query or target.fragment)
    ):
        return target.hostname, port
    return None


def field_smoke() -> tuple[int, dict]:
    report = {"scope": "synthetic_field_smoke", "authority_promotion": False, "status": "BLOCKED"}
    app_db = _isolated_db_target("TEST_DATABASE_URL")
    admin_db = _isolated_db_target("TEST_DATABASE_ADMIN_URL")
    if os.getenv("SAHOOL_ENV") != "evidence-lab" or app_db is None or app_db != admin_db:
        return 3, {**report, "blockers": ["disposable_loopback_evidence_lab_required"]}
    env = {**os.environ, "INTERNAL_TENANT_ASSERTION_CERTIFICATION_REQUIRED": "1"}
    with tempfile.TemporaryDirectory(prefix="advisor-field-smoke-") as tmp:
        report_path = Path(tmp) / "results.xml"
        execution = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                f"--junitxml={report_path}",
                "tests_v9/test_internal_tenant_assertion_live_pg.py",
                "tests_v9/test_w1_03_soil_lab_canonical_live_pg.py",
            ],
            cwd=ROOT,
            env=env,
            check=False,
        )
        try:
            suites = list(ET.parse(report_path).iter("testsuite"))  # noqa: S314 — locally generated
        except (OSError, ET.ParseError):
            return 2, {**report, "blockers": ["field_test_receipt_missing"]}
    counts = {
        key: sum(int(suite.get(key, "0")) for suite in suites)
        for key in ("tests", "errors", "failures", "skipped")
    }
    if (
        execution.returncode != 0
        or not counts["tests"]
        or any(counts[key] for key in ("errors", "failures", "skipped"))
    ):
        return 2, {**report, **counts, "blockers": ["field_smoke_incomplete"]}
    return 0, {**report, **counts, "status": "SMOKE_PASSED", "blockers": []}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    check = commands.add_parser("check", help="check reviewed approvals against exported payloads")
    check.add_argument("--approvals", type=Path, default=MANIFEST_PATH)
    check.add_argument("--payloads", type=Path, help="JSON list of Qdrant payloads")
    for option in ("tenant-id", "crop", "region", "jurisdiction"):
        check.add_argument(f"--{option}")
    commands.add_parser("field-smoke", help="run synthetic field tests against a disposable lab")
    args = parser.parse_args(argv)
    code, report = check_inputs(args) if args.mode == "check" else field_smoke()
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
