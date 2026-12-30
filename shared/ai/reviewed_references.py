"""Build field-scoped chunks from the approved excerpts, never from a seed export."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import UTC, datetime
from urllib.parse import urlsplit

from shared.ai.reference_approvals import generation_hold_reason, normalize_scope, shipped_approvals

_FIELDS = {
    "tenant_id",
    "field_id",
    "crop",
    "region",
    "source_revision",
    "source_uri",
    "jurisdiction",
    "content_digest",
    "license",
}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_reference_key")
        result[key] = value
    return result


def reviewed_chunks(raw: bytes, tenant_id: str, scope: dict) -> list[dict]:
    """All rows must pass before the single writer publishes any of them.

    The operator supplies the original excerpt, not approval or citation authority.
    The server gets scope from the field owner and approval records from its image.
    """
    return _checked_chunks(raw, tenant_id, scope, shipped_approvals())


def inspect_candidate(raw: bytes, tenant_id: str, scope: dict, manifest: dict) -> dict:
    """Offline only. Neither the writer nor the advisor accepts candidate records."""
    from shared.ai.reference_approvals import index_approvals
    from shared.ai.structured_advisory import digest

    existing = shipped_approvals()
    if existing is None:
        raise ValueError("invalid_approval_manifest")
    proposed = index_approvals(manifest)
    chunks = _checked_chunks(raw, tenant_id, scope, proposed)
    current = set(existing)
    changed = {k for k in current & set(proposed) if proposed[k] != existing[k]}
    matches = {(x["metadata"]["content_digest"], x["metadata"]["source_revision"]) for x in chunks}
    # Explicitly surface changes outside the supplied review scope. A single
    # field's payload can never qualify a whole multi-scope manifest.
    return {
        "excerpts": len(chunks),
        "crop_id": chunks[0]["metadata"]["crop"],
        "candidate_digest": digest(manifest),
        "candidate_records": len(proposed),
        "added": len(set(proposed) - current),
        "changed": len(changed),
        "removed": len(current - set(proposed)),
        "unexamined_additions_or_changes": len(((set(proposed) - current) | changed) - matches),
        "reviewer_authenticated": False,
        "authority": "none",
    }


def _checked_chunks(raw, tenant_id, scope, approvals):
    if tenant_id in {"__global__", "__seed_quarantine__"} or not re.fullmatch(
        r"[A-Za-z0-9_-]{1,64}", tenant_id
    ):
        raise ValueError("invalid_reference_tenant")
    field_id = scope.get("field_id") or ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", field_id):
        raise ValueError("reference_field_required")
    if approvals is None:
        raise ValueError("invalid_approval_manifest")
    if not approvals:
        raise ValueError("reviewed_approvals_missing")
    try:
        rows = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("invalid_reference_json") from exc
    if not isinstance(rows, list) or not rows:
        raise ValueError("reference_excerpts_required")

    # The field owner selects a canonical crop. Bundle aliases must resolve
    # to that crop, and approval must explicitly cover the ID the
    # Advisor requests. A different active season cannot select this excerpt.
    try:
        from core.crop_cards.loader import load_crop_card
        from core.season_phenology import resolve_crop_id
    except ImportError as exc:
        raise ValueError("crop_catalog_unavailable") from exc
    label = scope.get("crop")
    crop_id = resolve_crop_id(label) if isinstance(label, str) else None
    if not crop_id or not load_crop_card(crop_id):
        raise ValueError("reference_crop_unresolved")

    today = datetime.now(UTC).date()
    # Check the full active approval set so two separate uploads cannot silently
    # replace distinct paragraphs sharing the same chapter-level locator.
    locators = Counter(
        (record["source"].get("source_uri"), normalize_scope(record["source"].get("locator")))
        for record in approvals.values()
        if record["reviewed_on"] <= today.isoformat() <= record["valid_until"]
    )
    documents = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"page_content", "metadata"}:
            raise ValueError("invalid_reference_row")
        text, meta = row["page_content"], row["metadata"]
        if not isinstance(text, str) or not text.strip():
            raise ValueError("excerpt_has_no_text")
        if (
            not isinstance(meta, dict)
            or set(meta) != _FIELDS
            or not all(isinstance(v, str) and v and v == v.strip() for v in meta.values())
        ):
            raise ValueError("invalid_reference_metadata")
        if (
            meta["tenant_id"] != tenant_id
            or resolve_crop_id(meta["crop"]) != crop_id
            or any(meta[key] != scope.get(key) for key in ("field_id", "region"))
        ):
            raise ValueError("reference_scope_mismatch")
        if normalize_scope(scope.get("country")) != normalize_scope(meta["jurisdiction"]):
            raise ValueError("jurisdiction_not_applicable")
        reason = generation_hold_reason(
            {**meta, "text": text},
            approvals,
            crop=crop_id,
            region=scope.get("region"),
            jurisdiction=meta["jurisdiction"],
            as_of=today,
        )
        if reason:
            raise ValueError(reason)
        record = approvals[meta["content_digest"], meta["source_revision"]]
        source = record["source"]
        if (
            source.get("source_uri") != meta["source_uri"]
            or source.get("license") != meta["license"]
            or not source.get("locator")
            or record["applicability"]["jurisdiction"] != meta["jurisdiction"]
        ):
            raise ValueError("reviewed_provenance_mismatch")
        locator = normalize_scope(source["locator"])
        if locators[source["source_uri"], locator] != 1:
            raise ValueError("ambiguous_reviewed_locator")
        uri = urlsplit(source["source_uri"])
        if uri.scheme != "https" or not uri.hostname or uri.username is not None:
            raise ValueError("invalid_reference_uri")
        # Each separately reviewed locator is a complete one-chunk document.
        # Revision changes replace only that locator, never another field or a normal upload.
        identity = json.dumps(
            [
                "reviewed-v1",
                tenant_id,
                field_id,
                crop_id,
                scope["region"],
                normalize_scope(scope["country"]),
                source["source_uri"],
                locator,
            ]
        )
        doc_id = hashlib.sha256(identity.encode()).hexdigest()
        if doc_id in documents:
            raise ValueError("duplicate_reference_locator")
        chunk_id = hashlib.sha256(f"{doc_id}:{meta['content_digest']}".encode()).hexdigest()
        documents[doc_id] = {
            "chunk_id": chunk_id,
            "tenant_id": tenant_id,
            "text": text,
            "source_type": "curated_reference",
            "document_id": doc_id,
            "chunk_index": 0,
            "total_chunks": 1,
            "metadata": {
                **meta,
                **scope,
                "crop": crop_id,
                "publisher": source["publisher"],
                "title": source["title"],
                "section": source["locator"],
                "publication_date": source["publication_date"],
                "approval_id": record["approval_id"],
                "valid_until": record["valid_until"],
                "source_class": "curated_reference",
                "evidence_level": "document",
                "prescriptive_eligible": False,
            },
        }
    return list(documents.values())


def confirmed_receipts(chunks: list[dict], receipts: object) -> bool:
    """A count alone does not show that this publication won or identify the revision."""
    pending = {c["document_id"]: c for c in chunks}
    if not isinstance(receipts, list) or len(receipts) != len(pending):
        return False
    for receipt in receipts:
        if not isinstance(receipt, dict) or not isinstance(receipt.get("document_id"), str):
            return False
        chunk = pending.pop(receipt["document_id"], None)
        if (
            not chunk
            or receipt.get("tenant_id") != chunk["tenant_id"]
            or receipt.get("revision") != chunk["metadata"]["source_revision"]
            or type(receipt.get("chunks_written")) is not int
            or receipt["chunks_written"] != 1
            or receipt.get("superseded") is not False
        ):
            return False
    return not pending
