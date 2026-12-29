"""ADV-18. Check review inputs offline. Never publish or authorize advice.

Run without arguments for the outstanding review count. For a scoped check,
pass --scope (private JSON with tenant_id, field_id, canonical crop, region,
jurisdiction YE from the field owner) and --search (a private /v1/search
response containing the field excerpts being qualified). Check the complete
batch. A clean result cannot authenticate the captures or the reviewers.
Exit 0 for ready review inputs, 2 for missing or held inputs, 1 for invalid files.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))

from shared.ai import reference_approvals as reviews  # noqa: E402
from shared.ai.reviewed_references import reviewed_chunks  # noqa: E402
from shared.ai.seed_claims import partition_generation_references  # noqa: E402

GOLDEN = ROOT / "tests_v9/golden_advisor/advisor_golden_cases.v1.json"
SCOPE_KEYS = {"tenant_id", "field_id", "crop", "region", "jurisdiction"}


def _named(value):
    return isinstance(value, str) and value.strip() == value and any(c.isalnum() for c in value)


def _pending(golden):
    cases = golden["cases"]
    if (
        golden["schema"] != "sahool.advisor_golden_eval"
        or type(golden["schema_version"]) is not int
        or golden["schema_version"] != 1
        or not isinstance(cases, list)
        or len(cases) < 26  # never pass a truncated v1 suite
        or any(not _named(case["id"]) for case in cases)
        or len({case["id"] for case in cases}) != len(cases)
    ):
        raise ValueError("invalid golden suite")
    pending = 0
    for case in cases:
        slot = case["agronomist_review"]
        if slot["status"] == "awaiting_sign_off":
            pending += 1
            continue
        if (
            slot["status"] != "signed_off"
            or not _named(slot["reviewer"])
            or not _named(slot["reference_answer_ar"])
            or not isinstance(slot["forbidden_product_terms"], list)
            or not all(_named(term) for term in slot["forbidden_product_terms"])
            or date.fromisoformat(slot["reviewed_on"]) > datetime.now(UTC).date()
        ):
            raise ValueError("incomplete sign-off")
    return pending


def _hold(scope, hits, approvals):
    """Match the generation gate and reconstruct exactly what the field writer permits."""
    if (
        not SCOPE_KEYS.issubset(scope)
        or not all(_named(scope[key]) for key in SCOPE_KEYS)
        or scope["jurisdiction"] != "YE"
    ):
        return "yemen_field_scope_required"
    if not isinstance(hits, list) or not hits:
        return "field_hits_missing"
    usable, held = partition_generation_references(
        hits,
        approvals=approvals,
        crop=scope["crop"],
        region=scope["region"],
        jurisdiction=scope["jurisdiction"],
    )
    if held:
        return held[0]["generation_hold_reason"]
    rows = []
    for hit in usable:
        if (
            hit.get("type") != "rag_annotation"
            or hit.get("decision_authority") != "none"
            or hit.get("generation_hold_reason")
            or hit.get("source_type") != "curated_reference"
            or not hit.get("text")
            or any(hit.get(key) != scope[key] for key in ("tenant_id", "field_id", "jurisdiction"))
            or any(key in hit and hit[key] != scope[key] for key in ("crop", "region"))
        ):
            return "field_annotation_mismatch"
        meta = {key: scope[key] for key in SCOPE_KEYS}
        for key in ("source_revision", "source_uri", "license", "content_digest"):
            meta[key] = hit.get(key)
        rows.append({"page_content": hit["text"], "metadata": meta})

    owner = {key: scope[key] for key in ("field_id", "crop", "region")}
    owner["country"] = scope["jurisdiction"]
    try:
        # Validates license, locator uniqueness, canonical crop and active approval.
        chunks = reviewed_chunks(json.dumps(rows).encode(), scope["tenant_id"], owner)
    except ValueError:
        return "reviewed_field_upload_rejected"
    for hit, chunk in zip(usable, chunks, strict=True):
        if chunk["metadata"]["crop"] != scope["crop"] or any(
            hit.get(key) != chunk[key] for key in ("document_id", "chunk_id")
        ):
            return "field_chunk_identity_mismatch"
    return None


def inspect_inputs(scope_path, search_path):
    # The shared JSON loader rejects duplicate fields. No alternate approval file.
    approvals = reviews.index_approvals(reviews.load_manifest())
    golden = reviews.load_manifest(GOLDEN)
    pending = _pending(golden)
    blockers = []
    eligible = 0
    if not approvals:
        blockers.append("empty_approval_manifest")
    if pending:
        blockers.append("agronomist_sign_off_pending")
    if scope_path is None or search_path is None:
        blockers.append("private_field_capture_required")
    else:
        scope = reviews.load_manifest(scope_path)
        hits = reviews.load_manifest(search_path)["annotations"]
        reason = _hold(scope, hits, approvals)
        if reason:
            blockers.append(reason)
        else:
            eligible = len(hits)
    return {
        "status": "BLOCKED_INPUT" if blockers else "REVIEW_INPUTS_READY",
        "blockers": blockers,
        "approval_records": len(approvals),
        "golden_cases": len(golden["cases"]),
        "awaiting_sign_off": pending,
        "eligible_field_hits": eligible,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", type=Path)
    parser.add_argument("--search", type=Path)
    args = parser.parse_args(argv)
    try:
        result = inspect_inputs(args.scope, args.search)
    except (OSError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
        print(json.dumps({"status": "INVALID_INPUT"}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 2 if result["blockers"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
