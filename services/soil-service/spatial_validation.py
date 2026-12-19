"""Replay a lab-approved spatial split. The HTTP request never supplies this file."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Fold(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fit_id: Key
    training_fields: list[Key]
    held_out_fields: list[Key]


class SpatialRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Digest binds the reviewed OOF predictions, labels and model scope.
    input_sha256: Key
    block_scheme: Key
    field_blocks: dict[Key, Key]
    folds: list[Fold]


def input_digest(
    records, *, tenant_id, governorate, crop, product_type, dataset_version, model_version
):
    data = [
        tenant_id,
        governorate,
        crop,
        product_type,
        dataset_version,
        model_version,
        [r.model_dump(mode="json") for r in sorted(records, key=lambda x: x.validation_id)],
    ]
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def approved_run(digest):
    root = os.getenv("SAHOOL_SOIL_CV_DIR", "")
    if not root or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        return None
    try:
        raw = (Path(root) / (digest + ".json")).read_bytes()
        run = SpatialRun.model_validate_json(raw)
    except (OSError, ValueError):
        return None
    if run.input_sha256 != digest:
        return None
    return run, hashlib.sha256(raw).hexdigest()


def verify_folds(run, fields):
    """Require one held-out prediction group per field, including block peers."""
    seen, seen_blocks, fits = set(), set(), set()
    blocks = run.field_blocks
    if len(run.folds) < 2:
        return False
    for fold in run.folds:
        train, test = set(fold.training_fields), set(fold.held_out_fields)
        if (
            not train
            or not test
            or not (train | test) <= blocks.keys()
            or len(test) != len(fold.held_out_fields)
            or len(train) != len(fold.training_fields)
            or fold.fit_id in fits
            or test & seen
        ):
            return False
        held = {blocks[f] for f in test}
        if held & (seen_blocks | {blocks[f] for f in train}):
            return False
        seen.update(test)
        seen_blocks.update(held)
        fits.add(fold.fit_id)
    return seen == fields
