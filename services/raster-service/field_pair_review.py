"""Look up a lab-reviewed comparison for the exact pair, never from the HTTP body.

An operator-controlled read-only mount supplies <pair_sha256>.json after
reviewing co-registration and season records. A missing review is normal.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date
from pathlib import Path

from change_detection import detect_change
from raster_api_models import ChangeComparisonEvidence


def _pair_key(tenant, field, req, before, after):
    if not tenant or not field or not req.date_a < req.date_b:
        return None
    observations = []
    for day, grid in ((req.date_a, before), (req.date_b, after)):
        if (
            date.fromisoformat(day).isoformat() != day
            or grid.get("date") != day
            or grid.get("field_id") != field
            or grid.get("index") != req.index
            or grid.get("drone_quality") is not None
            or grid["grid_identity"].get("camera")
        ):
            return None
        provenance = grid["indicator_product"]["provenance"]
        if not isinstance(provenance, dict) or not all(
            isinstance(provenance.get(k), str)
            and provenance[k].strip().lower()
            not in ("", "unknown", "none", "n/a", "null", "unavailable")
            for k in ("scene_id", "algorithm_version")
        ):
            return None
        observations.append([day, grid["grid_identity"], provenance, grid["grid"]])
    if observations[0][2]["scene_id"] == observations[1][2]["scene_id"]:
        return None
    payload = ["sahool.field-pair/1", tenant, field, req.index, observations]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def reviewed_pair(tenant, field, req, before, after):
    """Call only after field authorization, grid alignment and both quality gates."""
    key = None
    try:
        key = _pair_key(tenant, field, req, before, after)
        root = os.getenv("RASTER_PAIR_REVIEWS_DIR")
        if not key or not root or not Path(root).is_absolute():
            return key, None
        path = Path(root) / f"{key}.json"
        if path.is_symlink() or not path.is_file():
            return key, None
        with path.open("rb") as stream:
            raw = stream.read(8193)
        if len(raw) > 8192:
            return key, None
        row = json.loads(raw)
        if not isinstance(row, dict) or row.get("pair_sha256") != key:
            return key, None
        data = ChangeComparisonEvidence.model_validate(row["evidence"], strict=True)
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", data.evidence_id):
            return key, None
        return key, data.model_dump()
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        return key, None


def compare_pair(tenant, field, req, before, after):
    """The change between two accepted grids, with the review of this very pair if there is one."""
    key, review = reviewed_pair(tenant, field, req, before, after)
    result = detect_change(
        before["grid"],
        after["grid"],
        index=req.index,
        comparison_evidence=review,
        slight_threshold=req.slight_threshold,
        severe_threshold=req.severe_threshold,
    )
    if key:
        result["comparison"]["pair_sha256"] = key
    return result
