"""An optional, subtractive release gate after the mandatory reference approval gate.

The operator mounts the *directory* containing the private ledger read-only. Every
request sees one bounded file so withdrawing the pilot does not require a restart.
No ledger can grant an unapproved citation or change retrieval/decision authority.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path

from shared.ai import reference_approvals as reviews
from shared.ai.structured_advisory import digest

SCHEMA = "sahool.rag-field-release.v1"
SCOPES = ("tenant_id", "field_id", "crop", "region", "jurisdiction")
MAX_BYTES = 256 * 1024
MAX_SECONDS = 86400
HELD = "outside_rag_release"


def excerpt_id(row):
    return digest(
        {
            key: row.get(key)
            for key in (
                "tenant_id",
                "field_id",
                "document_id",
                "chunk_id",
                "source_revision",
                "content_digest",
                "source_uri",
                "section",
                "license",
                "publisher",
                "spatial_scope",
            )
        }
    )


def approvals_id(approvals):
    return digest([approvals[key] for key in sorted(approvals)])


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


def sha(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


def validate(record):
    if (
        not isinstance(record, dict)
        or record.get("schema") != SCHEMA
        or set(record) != {"schema", "stage", "entries"}
    ):
        raise ValueError("invalid_ledger")
    entries = record["entries"]
    if not isinstance(entries, dict) or record["stage"] != (
        "shadow" if not entries else ("pilot" if len(entries) == 1 else "expanded")
    ):
        raise ValueError("invalid_stage")
    for key, row in entries.items():
        if (
            not sha(key)
            or not isinstance(row, dict)
            or set(row) != {"profile", "approvals", "capture", "start", "end", "excerpts"}
            or not all(sha(row[k]) for k in ("profile", "approvals", "capture"))
            or type(row["start"]) is not int
            or type(row["end"]) is not int
            or not 0 < row["end"] - row["start"] <= MAX_SECONDS
            or not isinstance(row["excerpts"], list)
            or not row["excerpts"]
            or not all(map(sha, row["excerpts"]))
        ):
            raise ValueError("invalid_entry")
    return record


def read(path):
    # Never follow a substituted link or wait for a FIFO on the request path.
    fd = os.open(Path(path), os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("regular_ledger_required")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_BYTES:
        raise ValueError("ledger_too_large")
    return validate(json.loads(raw, object_pairs_hook=unique))


def release_health(path, profile):
    """Report deployment state from the serving identity, with no tenant or source data."""
    try:
        record = read(path)
        entries = list(record["entries"].values())
        if not entries:
            return {"stage": "shadow", "status": "withheld", "active": 0}
        approvals = reviews.shipped_approvals()
        now = time.time()
        approval = approvals_id(approvals) if approvals else None
        active = sum(
            1
            for item in entries
            if item["profile"] == profile
            and item["approvals"] == approval
            and item["start"] <= now < item["end"]
        )
        return {
            "stage": record["stage"],
            "active": active,
            "status": "eligible" if active == len(entries) else "hold",
            "earliest_expiry_unix": min(item["end"] for item in entries),
        }
    except (
        OSError,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        RecursionError,
        OverflowError,
    ):
        return {"stage": "unknown", "status": "hold", "active": 0}


def active_entry(path, key):
    try:
        entry = read(path)["entries"].get(key)
        approvals = reviews.shipped_approvals()
        if (
            entry
            and approvals
            and entry["approvals"] == approvals_id(approvals)
            and entry["start"] <= time.time() < entry["end"]
        ):
            return entry
    except (ValueError, TypeError, OSError, RecursionError, OverflowError):
        return None
    return None


def restrict(usable, held, scope, profile, *, receipt=None):
    """Apply the additional restriction to already approved references."""
    path = os.environ.get("ADVISOR_RAG_ROLLOUT_FILE")
    if path is None:
        return usable, held
    key = digest(scope)
    entry = active_entry(path, key)
    permitted = set(entry["excerpts"]) if entry and entry["profile"] == profile else set()
    released = []
    withheld = list(held)
    for item in usable:
        if excerpt_id(item) in permitted:
            released.append(item)
        else:
            withheld.append({"chunk_id": item.get("chunk_id"), "generation_hold_reason": HELD})
    if released and receipt is not None:
        receipt["release_scope"] = key
        receipt["release_id"] = digest(entry)
    return released, withheld


def replay_allowed(cached):
    """A cached answer may contain the excerpt itself. Never regenerate it on withdrawal."""
    annotations = cached.get("annotations") or {}
    if not annotations.get("rag"):
        return True
    receipt = annotations.get("rag_retrieval") or {}
    key = receipt.get("release_scope")
    path = os.environ.get("ADVISOR_RAG_ROLLOUT_FILE")
    if path is None:
        return key is None
    entry = active_entry(path, key)
    return bool(entry and receipt.get("release_id") == digest(entry))
