"""Private lab exports only. Input metadata must come from the trusted raster reader."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
from datetime import date
from pathlib import Path
from zipfile import ZipFile

import numpy as np
from PIL import Image

from services.ai_agronomist.field_boundary_backends import mask_to_polygons


def digest(data):
    return hashlib.sha256(data).hexdigest()


def binary(mask, shape):
    if (
        not isinstance(mask, np.ndarray)
        or mask.dtype != np.bool_
        or mask.shape != shape
    ):
        raise ValueError("expected boolean mask on original grid")
    return mask


def overlap(actual, reference):
    """Foreground IoU. Two empty masks carry no evidence of boundary quality."""
    binary(reference, actual.shape)
    union = np.count_nonzero(actual | reference)
    return np.count_nonzero(actual & reference) / union if union else None


def validate(image, metadata, scope):
    """Create review material for a north-up, co-registered EPSG:4326 tile."""
    if len(scope) != 3 or not all(isinstance(s, str) and s.strip() for s in scope):
        raise ValueError("tenant, field and season required")
    if tuple(metadata.get(k) for k in ("tenant", "field", "season")) != scope:
        raise ValueError("scope mismatch")
    source = metadata["source"]
    if source not in ("sentinel2", "drone") or metadata.get("accepted") is not True:
        raise ValueError("unapproved imagery")
    if source == "drone":
        qc = metadata.get("drone_quality") or {}
        if (
            qc.get("accepted") is not True
            or not isinstance(qc.get("record_id"), str)
            or not qc["record_id"].strip()
        ):
            raise ValueError("missing drone inspection")
    if metadata["sha256"] != digest(image) or metadata["crs"] != "EPSG:4326":
        raise ValueError("image binding")
    bbox = metadata["bbox"]
    w, s, e, n = bbox
    if not all(type(v) in (float, int) and math.isfinite(v) for v in bbox) or not (
        -180 <= w < e <= 180 and -90 <= s < n <= 90
    ):
        raise ValueError("bbox")
    day = date.fromisoformat(metadata["day"]).isoformat()
    if not all(isinstance(x, str) and x.strip() for x in (metadata["scene"],)):
        raise ValueError("incomplete provenance")
    with Image.open(io.BytesIO(image)) as im:
        shape = (im.height, im.width)
        if (
            im.width * im.height > 4_194_304
            or im.mode != "RGB"
            or "transparency" in im.info
            or im.getexif().get(274, 1) != 1
            or getattr(im, "n_frames", 1) != 1
        ):
            raise ValueError("expected single RGB tile")
        im.load()
        pixels = digest(im.tobytes())
    return (
        shape,
        source,
        day,
        bbox,
        pixels,
        qc["record_id"].strip() if source == "drone" else None,
    )


def observe(
    image: bytes,
    metadata: dict,
    scope: tuple[str, str, str],
    masks: list,
    *,
    model: str,
    revision: str,
    prompt: str,
    reference=None,
):
    if not all(isinstance(x, str) and x.strip() for x in (model, revision, prompt)):
        raise ValueError("incomplete model provenance")
    shape, source, day, bbox, pixels, qc_id = validate(image, metadata, scope)
    mask = np.zeros(shape, dtype=bool)
    for item in masks:
        mask |= binary(item, shape)
    iou = overlap(mask, reference) if reference is not None else None
    status = "REVIEW_ONLY" if mask.any() else "UNKNOWN"
    if iou is not None and iou < 0.85:
        status = "CONFLICT"
    buf = io.BytesIO()
    Image.fromarray(mask).save(buf, format="PNG")
    png = buf.getvalue()
    polygons = mask_to_polygons(mask.tolist(), bbox, exact=True, min_area_px=1)
    report = {
        "scope": list(scope),
        "source": source,
        "day": day,
        "scene": metadata["scene"],
        "image_sha256": digest(image),
        "mask_sha256": digest(png),
        "bbox": list(bbox),
        "shape": list(shape),
        "qc_id": qc_id,
        "model": model,
        "revision": revision,
        "prompt": prompt,
        "input_masks": len(masks),
        "geometry_mode": "foreground_union",
        "rgb_sha256": pixels,
        "foreground_px": int(mask.sum()),
        "tile_fraction": float(mask.mean()),
        "iou": iou,
        "status": status,
        "decision": "HOLD",
        "field_acceptance": "BLOCKED_INPUT",
    }
    geo = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"pixel_area": p["pixel_area"]},
                "geometry": {"type": "Polygon", "coordinates": p["coordinates"]},
            }
            for p in polygons
        ],
    }
    return report, png, geo


def change(before, after):
    """Never compare unlike grids, methods or tenants."""
    a, b = before[0], after[0]
    for key in ("scope", "source", "shape", "bbox", "model", "revision", "prompt"):
        if a[key] != b[key]:
            raise ValueError("incompatible " + key)
    if (
        a["day"] >= b["day"]
        or a["scene"].strip() == b["scene"].strip()
        or a["rgb_sha256"] == b["rgb_sha256"]
        or (a["source"] == "drone" and a["qc_id"] == b["qc_id"])
        or a["image_sha256"] == b["image_sha256"]
    ):
        raise ValueError("need distinct ordered observations")
    if any(x["status"] != "REVIEW_ONLY" for x in (a, b)):
        return {"status": "UNKNOWN"}

    def read(packet):
        if digest(packet[1]) != packet[0]["mask_sha256"]:
            raise ValueError("mask changed")
        with Image.open(io.BytesIO(packet[1])) as im:
            return binary(np.array(im), tuple(packet[0]["shape"]))

    old, new = read(before), read(after)
    return {
        "status": "REVIEW_ONLY",
        "gain_px": int((new & ~old).sum()),
        "loss_px": int((old & ~new).sum()),
    }


def save(packet, target: Path):
    """Exclusive private file in the operator's per-tenant workspace."""
    report, png, geo = packet
    if digest(png) != report["mask_sha256"]:
        raise ValueError("mask changed")
    with (
        open(
            target, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)
        ) as stream,
        ZipFile(stream, "w") as archive,
    ):
        archive.writestr("mask.png", png)
        archive.writestr("review.json", json.dumps(report, allow_nan=False))
        archive.writestr("geometry.geojson", json.dumps(geo, allow_nan=False))


def correct(image, packet, *, scope, include, exclude):
    """Apply operator-painted add/remove stencils. Return review overlay and unsigned training label."""
    report, png, _ = packet
    if (
        tuple(report["scope"]) != scope
        or digest(image) != report["image_sha256"]
        or digest(png) != report["mask_sha256"]
    ):
        raise ValueError("review binding")
    shape = tuple(report["shape"])
    if (binary(include, shape) & binary(exclude, shape)).any():
        raise ValueError("conflicting edits")
    with Image.open(io.BytesIO(png)) as original:
        corrected = (binary(np.array(original), shape) | include) & ~exclude
    with Image.open(io.BytesIO(image)) as tile:
        rgb = np.array(tile)
    rgb[corrected] = (rgb[corrected] // 2) + np.array([0, 128, 0], dtype=np.uint8)
    return Image.fromarray(rgb), Image.fromarray(corrected.astype(np.uint8) * 255)
