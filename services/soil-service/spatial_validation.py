"""Reproducible spatial kNN baseline on accepted field samples.

One measurement per field, season and depth held constant across the run.
The model is deliberately fixed: no tuning on held-out labels, no use of
caller predictions. A successful run only qualifies this specific estimator.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections import defaultdict
from pathlib import Path
from statistics import fmean
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from shared.contracts.soil.p5 import FieldValidationRecord, ValidationPoint

MODEL = "soil-spatial-knn3-v1"
TARGETS = {"salinity": ("ec_ds_m", "dS/m"), "texture_probability": ("clay_pct", "%")}
BLOCK_DEGREES = 0.05
BUFFER_M = 500
MAX_SAMPLES = 1000


def _distance(a: ValidationPoint, b: ValidationPoint) -> float:
    x, y = math.radians(a.latitude), math.radians(b.latitude)
    d = math.radians(a.longitude - b.longitude)
    h = math.sin((x - y) / 2) ** 2 + math.cos(x) * math.cos(y) * math.sin(d / 2) ** 2
    return 12742000 * math.asin(math.sqrt(min(1.0, h)))


def _block(point):
    return [math.floor(x / BLOCK_DEGREES) for x in (point.latitude, point.longitude)]


def _check_rows(rows, target, unit, tenant_id, governorate, crop):
    if not 4 <= len(rows) <= MAX_SAMPLES:
        raise ValueError("invalid spatial sample count")
    for row in rows:
        if (
            row.tenant_id != tenant_id
            or row.governorate != governorate
            or row.crop != crop
            or not row.accepted
            or row.rejection_reasons
            or not (row.season_id or "").strip()
            or row.sample_point is None
            or row.gps_accuracy_m is None
            or not 0 <= row.gps_accuracy_m <= 50
            or len(row.measurements) != 1
        ):
            raise ValueError("invalid spatial evidence or scope")
        m = row.measurements[0]
        if (
            m.property_name != target
            or m.unit != unit
            or m.depth_cm is None
            or m.method != ("saturation_extract_25c" if unit == "dS/m" else "hydrometer")
            or not math.isfinite(m.measured_value)
            or m.measured_value < 0
            or m.measured_value > (100 if unit == "%" else 1000)
        ):
            raise ValueError("invalid target measurement")
    for ids in (
        [r.validation_id for r in rows],
        [r.field_id for r in rows],
        [r.measurements[0].evidence_id for r in rows],
    ):
        if len(set(ids)) != len(rows) or any(not x or x.strip() != x for x in ids):
            raise ValueError("duplicate or missing sample identity")
    if len({(r.season_id, r.measurements[0].depth_cm) for r in rows}) != 1:
        raise ValueError("inconsistent season or depth")


def spatial_predictions(
    records: list[FieldValidationRecord],
    *,
    tenant_id,
    governorate,
    crop,
    product_type,
    dataset_version,
):
    """Return OOF records and auditable fold membership for immutable owner data."""
    if product_type not in TARGETS or not dataset_version.strip():
        raise ValueError("unsupported spatial calibration")
    target, unit = TARGETS[product_type]
    rows = sorted(records, key=lambda x: x.validation_id)
    _check_rows(rows, target, unit, tenant_id, governorate, crop)
    blocks = defaultdict(list)
    for r in rows:
        blocks[tuple(_block(r.sample_point))].append(r)
    if len(blocks) < 3:
        raise ValueError("at least three occupied spatial blocks required")

    folds = []
    predicted = []
    # Assign whole blocks before any fitting. Purge training sites close to
    # every test site, including the two reported GPS error radii.
    groups = [[] for _ in range(min(5, len(blocks)))]
    for i, block in enumerate(sorted(blocks)):
        groups[i % len(groups)].extend(blocks[block])
    for test in groups:
        held = {r.field_id for r in test}
        train = [
            r
            for r in rows
            if r.field_id not in held
            and all(
                _distance(r.sample_point, t.sample_point)
                >= BUFFER_M + r.gps_accuracy_m + t.gps_accuracy_m
                for t in test
            )
        ]
        if len(train) < 3:
            raise ValueError("insufficient sites after spatial buffer")
        predictions = {}
        errors = []
        for t in test:
            nearest = sorted(train, key=lambda r: _distance(t.sample_point, r.sample_point))[:3]
            value = fmean(r.measurements[0].measured_value for r in nearest)
            m = t.measurements[0]
            predictions[t.validation_id] = value
            errors.append(value - m.measured_value)
            predicted.append(
                t.model_copy(
                    update={"measurements": [m.model_copy(update={"predicted_value": value})]}
                )
            )
        folds.append(
            {
                "train_fields": [r.field_id for r in train],
                "test_fields": [r.field_id for r in test],
                "predictions": predictions,
                "mae": fmean(map(abs, errors)),
                "rmse": math.sqrt(fmean(e * e for e in errors)),
            }
        )
    payload = [r.model_dump(mode="json") for r in rows]
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    evidence = {
        "model": MODEL,
        "dataset": dataset_version,
        "season": rows[0].season_id,
        "source_sha256": digest,
        "block_degrees": BLOCK_DEGREES,
        "buffer_m": BUFFER_M,
        "blocks_by_field": {r.field_id: _block(r.sample_point) for r in rows},
        "validation_fields": {r.validation_id: r.field_id for r in rows},
        "folds": folds,
    }
    return predicted, evidence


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
