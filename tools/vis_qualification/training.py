"""Offline binary segmentation baseline, never a deployment or a field approval.

Run python -m tools.vis_qualification.training manifest.json student.json.
Example manifest (add validation and test samples from distinct farms and sites):
{"task":"wheat_cover","tenant":"lab","source":"synthetic","samples":[
 {"split":"train","farm":"A","bbox":[44,14,44.01,14.01],"image":"a.png",
  "mask":"corrected.png","reviewer":"r1","approved":true,
  "image_sha256":"...","mask_sha256":"..."}]}

Use one tenant and task per file. Supply trusted signed-off review exports only.
Review and correct labels externally, then record raw file SHA-256 values.
Images must be RGB PNG. Human labels are L PNG (0/255). For distillation, add
teacher (L PNG probabilities scaled to 0..255), teacher_sha256 and teacher_id
(model revision) to training rows only. bbox is WGS84 west,south,east,north.
Source is "synthetic" or "field". Coordinates/reviews are operator declarations.
Use aligned, cropped tiles. For emergence_gap use only expected planting areas.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

TASKS = ("field", "pivot", "wheat_cover", "emergence_gap")
SPLITS = ("train", "validation", "test")
ALGORITHM = "rgb-context-logistic-v1"


def _identity(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing identity")
    return value.strip().casefold()


def _validate(manifest: dict) -> None:
    _identity(manifest["tenant"])
    if manifest["task"] not in TASKS or manifest["source"] not in (
        "field",
        "synthetic",
    ):
        raise ValueError("unsupported task or source")
    farms, sites = {}, []
    for row in manifest["samples"]:
        for key in ("tenant", "task", "source"):
            if key in row and row[key] != manifest[key]:
                raise ValueError(f"sample {key} conflicts with manifest")
        split = row["split"]
        if split not in SPLITS or row["approved"] is not True:
            raise ValueError("invalid split or unreviewed mask")
        _identity(row["reviewer"])
        if any(key.startswith("teacher") for key in row):
            if split != "train":
                raise ValueError("teacher labels are for training only")
            _identity(row["teacher_id"])
            _identity(row["teacher"])
        farm = _identity(row["farm"])
        if farms.setdefault(farm, split) != split:
            raise ValueError("farm crosses splits")
        bbox = row["bbox"]
        if (
            not isinstance(bbox, list)
            or len(bbox) != 4
            or any(type(v) not in (int, float) for v in bbox)
        ):
            raise ValueError("invalid bbox")
        west, south, east, north = bbox
        if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
            raise ValueError("invalid bbox")
        for group, w, s, e, n in sites:
            if group != split and west < e and east > w and north > s and south < n:
                raise ValueError("overlapping sites across splits")
        sites.append((split, west, south, east, north))
    if set(farms.values()) != set(SPLITS):
        raise ValueError("train, validation and test required")


def _read(root: Path, row: dict, key: str) -> Image.Image:
    path = (root / row[key]).resolve()
    if not path.is_relative_to(root) or path.stat().st_size > 16_000_000:
        raise ValueError("invalid input path or file size")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != row[key + "_sha256"]:
        raise ValueError("review digest mismatch")
    with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
        if image.mode != ("RGB" if key == "image" else "L") or image.n_frames != 1:
            raise ValueError("invalid PNG mode or frame count")
        if (
            max(image.size) > 2048
            or "transparency" in image.info
            or image.getexif().get(274, 1) != 1
        ):
            raise ValueError("use opaque tiles up to 2048 by 2048")
        return image.copy()


def _examples(root, rows, split, seen):
    for row in rows:
        if row["split"] != split:
            continue
        image = _read(root, row, "image")
        if not np.any(np.asarray(image), axis=2).all():
            raise ValueError("binary labels require a fully observed crop without black fill")
        fingerprint = (image.size, hashlib.sha256(image.tobytes()).digest())
        if fingerprint in seen:
            raise ValueError("duplicate image pixels")
        seen.add(fingerprint)
        mask = np.asarray(_read(root, row, "mask"))
        if mask.shape != image.size[::-1] or not np.all((mask == 0) | (mask == 255)):
            raise ValueError("expected aligned binary human labels")
        target = mask.astype(np.float32) / 255
        if "teacher" in row:
            soft = np.asarray(_read(root, row, "teacher"), dtype=np.float32) / 255
            if soft.shape != mask.shape:
                raise ValueError("teacher dimensions differ")
            target = 0.8 * target + 0.2 * soft
        yield image, target


def _features(image: Image.Image) -> np.ndarray:
    if image.mode != "RGB" or max(image.size) > 2048:
        raise ValueError("expected RGB tile up to 2048 by 2048")
    # Keep the original label grid. SAM2's apply_exg_for_sam2 resizes large tiles.
    rgb = np.asarray(image, dtype=np.float32) / 255
    red, green, blue = rgb.transpose(2, 0, 1)
    columns = [np.ones_like(red), red, green, blue, 2 * green - red - blue]
    for radius in (2, 8):
        context = np.asarray(image.filter(ImageFilter.BoxBlur(radius)), dtype=np.float32) / 255
        columns.extend(context.transpose(2, 0, 1))
    return np.stack(columns, axis=-1)


def _probabilities(x, weights):
    return 1 / (1 + np.exp(-np.clip(x @ weights, -40, 40)))


def predict(model: dict, image: Image.Image) -> np.ndarray:
    """Return one foreground mask. No instance separation or causal inference."""
    weights = np.asarray(model["weights"], dtype=np.float32)
    if (
        model["algorithm"] != ALGORITHM
        or model["task"] not in TASKS
        or weights.shape != (11,)
        or not np.isfinite(weights).all()
        or not 0 < model["threshold"] < 1
    ):
        raise ValueError("invalid student")
    return _probabilities(_features(image), weights) >= model["threshold"]


def _evaluate(examples, weights, thresholds):
    totals = np.zeros((len(thresholds), 2), dtype=np.int64)
    positive = negative = 0
    for image, truth in examples:
        labels = truth.astype(bool)
        positive += labels.sum()
        negative += (~labels).sum()
        probs = _probabilities(_features(image), weights)
        for i, threshold in enumerate(thresholds):
            pred = probs >= threshold
            totals[i] += [(pred & labels).sum(), (pred | labels).sum()]
    if not positive or not negative:
        raise ValueError("both classes required per split")
    return (totals[:, 0] / totals[:, 1]).tolist()


def train(manifest: Path) -> dict:
    raw = manifest.read_bytes()
    data = json.loads(raw)
    _validate(data)
    rows = data["samples"]
    seen = set()

    def examples(split):
        return _examples(manifest.resolve().parent, rows, split, seen)

    rng = np.random.default_rng(42)
    batches = []
    limit = max(1, min(4096, 250_000 // sum(row["split"] == "train" for row in rows)))
    for image, target in examples("train"):
        sample = rng.choice(target.size, min(target.size, limit), replace=False)
        batches.append((_features(image).reshape(-1, 11)[sample], target.ravel()[sample]))
    x, y = map(np.concatenate, zip(*batches, strict=True))
    if not (np.any(y > 0.5) and np.any(y < 0.5)):
        raise ValueError("both training classes required after sampling")
    weights = np.zeros(x.shape[1], dtype=np.float32)
    for _ in range(120):
        weights -= 0.6 * (x.T @ (_probabilities(x, weights) - y)) / len(y)
    thresholds = [0.5, 0.4, 0.6, 0.3, 0.7]
    scores = _evaluate(examples("validation"), weights, thresholds)
    threshold = thresholds[int(np.argmax(scores))]
    return {
        "algorithm": ALGORITHM,
        "task": data["task"],
        "source": data["source"],
        "tenant": data["tenant"],
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "weights": weights.tolist(),
        "teacher_ids": sorted({r["teacher_id"] for r in rows if "teacher" in r}),
        "threshold": threshold,
        "validation_foreground_iou": max(scores),
        "test_foreground_iou": _evaluate(examples("test"), weights, [threshold])[0],
        "decision": "HOLD",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    student = train(args.manifest)
    fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(student, output, allow_nan=False, indent=2)
