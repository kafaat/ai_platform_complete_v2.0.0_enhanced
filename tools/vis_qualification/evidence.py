"""Private lab exports only. Input metadata must come from the trusted raster reader."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
from datetime import UTC, date, datetime
from pathlib import Path
from zipfile import ZipFile

import numpy as np
from PIL import Image

from services.ai_agronomist.field_boundary_backends import mask_to_polygons


def digest(data):
    return hashlib.sha256(data).hexdigest()


def binary(mask, shape):
    if not isinstance(mask, np.ndarray) or mask.dtype != np.bool_ or mask.shape != shape:
        raise ValueError("expected boolean mask on original grid")
    return mask


def overlap(actual, reference):
    """Foreground IoU. Two empty masks carry no evidence of boundary quality."""
    binary(reference, actual.shape)
    union = np.count_nonzero(actual | reference)
    return np.count_nonzero(actual & reference) / union if union else None


def pack_bits(mask):
    return base64.b64encode(np.packbits(mask).tobytes()).decode("ascii")


def _plane(data, key, shape):
    count = math.prod(shape)
    value = data.get(key)
    if not isinstance(value, str) or len(value) != 4 * ((count + 23) // 24):
        raise ValueError("missing or misaligned " + key)
    raw = base64.b64decode(value, validate=True)
    mask = np.unpackbits(np.frombuffer(raw, dtype=np.uint8))[:count].reshape(shape).astype(bool)
    if pack_bits(mask) != value:
        raise ValueError("noncanonical " + key)
    return mask


def _enough(valid, field):
    # Same common-valid threshold as shared.field_change_summary, exact at 60%.
    return bool(field.any() and 5 * int(valid.sum()) >= 3 * int(field.sum()))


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
        field = _plane(metadata, "field_bits", shape)
        valid = field & _plane(metadata, "valid_bits", shape) & np.any(np.asarray(im) != 0, axis=2)
        if not _enough(valid, field):
            raise ValueError("field coverage below 60%")
    return (
        shape,
        source,
        day,
        bbox,
        pixels,
        field,
        valid,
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
    shape, source, day, bbox, pixels, field, valid, qc_id = validate(image, metadata, scope)
    mask = np.zeros(shape, dtype=bool)
    for item in masks:
        mask |= binary(item, shape)
    mask &= valid
    iou = overlap(mask, binary(reference, shape) & valid) if reference is not None else None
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
        "field_bits": pack_bits(field),
        "valid_bits": pack_bits(valid),
        "field_px": int(field.sum()),
        "valid_px": int(valid.sum()),
        "valid_field_fraction": float(valid.sum() / field.sum()),
        "foreground_fraction_of_valid": float(mask.sum() / valid.sum()),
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
    report["geometry_sha256"] = digest(json.dumps(geo, sort_keys=True, allow_nan=False).encode())
    report["observation_sha256"] = _binding(report)
    return report, png, geo


def _binding(report):
    """Catch accidental edits to lab exports. This checksum is not authentication."""
    extras = {
        "observation_sha256",
        "elapsed_ms",
        "peak_bytes",
        "device",
        "checkpoint_sha256",
        "geotiff_sha256",
    }
    return digest(
        json.dumps(
            {k: v for k, v in report.items() if k not in extras}, sort_keys=True, allow_nan=False
        ).encode()
    )


def _check(packet):
    report, png, geo = packet
    if (
        _binding(report) != report["observation_sha256"]
        or digest(png) != report["mask_sha256"]
        or digest(json.dumps(geo, sort_keys=True, allow_nan=False).encode())
        != report["geometry_sha256"]
    ):
        raise ValueError("observation changed")


def change(before, after):
    """Never compare unlike grids, methods or tenants."""
    _check(before)
    _check(after)
    a, b = before[0], after[0]
    for key in ("field_bits", "scope", "source", "shape", "bbox", "model", "revision", "prompt"):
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

    field = _plane(a, "field_bits", a["shape"])
    common = _plane(a, "valid_bits", a["shape"]) & _plane(b, "valid_bits", b["shape"]) & field
    if not _enough(common, field):
        return {"status": "UNKNOWN"}
    old, new = read(before) & common, read(after) & common
    return {
        "status": "REVIEW_ONLY",
        "common_valid_px": int(common.sum()),
        "gain_px": int((new & ~old).sum()),
        "loss_px": int((old & ~new).sum()),
    }


def save(packet, target: Path):
    """Exclusive private file in the operator's per-tenant workspace."""
    report, png, geo = packet
    if digest(png) != report["mask_sha256"]:
        raise ValueError("mask changed")
    _check(packet)
    tif = _geotiff(report, png)
    with (
        open(target, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream,
        ZipFile(stream, "w") as archive,
    ):
        archive.writestr("mask.png", png)
        archive.writestr("mask.tif", tif)
        report = {**report, "geotiff_sha256": digest(tif)}
        archive.writestr("review.json", json.dumps(report, allow_nan=False))
        archive.writestr("geometry.geojson", json.dumps(geo, allow_nan=False))


def correct(image, packet, *, scope, include, exclude):
    """Apply operator-painted add/remove stencils. Return review overlay and unsigned training label."""
    _check(packet)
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
    valid = _plane(report, "valid_bits", shape)
    if not valid.all():
        raise ValueError("binary training labels require a fully observed crop")
    with Image.open(io.BytesIO(png)) as original:
        corrected = (binary(np.array(original), shape) | include) & ~exclude
    with Image.open(io.BytesIO(image)) as tile:
        rgb = np.array(tile)
    rgb[corrected] = (rgb[corrected] // 2) + np.array([0, 128, 0], dtype=np.uint8)
    return Image.fromarray(rgb), Image.fromarray(corrected.astype(np.uint8) * 255)


def _geotiff(report, png):
    """North-up pixel-is-area GeoTIFF. Zero is observed background, not nodata."""
    from PIL.TiffImagePlugin import ImageFileDirectory_v2

    west, south, east, north = report["bbox"]
    height, width = report["shape"]
    tags = ImageFileDirectory_v2()
    tags.tagtype[33550] = tags.tagtype[33922] = 12
    tags.tagtype[34735] = 3
    tags[33550] = ((east - west) / width, (north - south) / height, 0.0)
    tags[33922] = (0.0, 0.0, 0.0, west, north, 0.0)
    tags[34735] = (1, 1, 0, 3, 1024, 0, 1, 2, 1025, 0, 1, 1, 2048, 0, 1, 4326)
    buf = io.BytesIO()
    with Image.open(io.BytesIO(png)) as im:
        if im.size != (width, height) or im.mode != "1":
            raise ValueError("unexpected grid")
        valid = _plane(report, "valid_bits", (height, width))
        values = np.array(im.convert("L"))
        values[~valid] = 127
        tags[42113] = "127"
        Image.fromarray(values).save(buf, format="TIFF", tiffinfo=tags)
    return buf.getvalue()


def review_context(packet, *, scope, load_owner, today):
    """Compare by date only. load_owner is an authenticated owner reader, never request JSON."""
    from shared.ai.structured_advisory import fact_catalog

    _check(packet)
    report, png, _ = packet
    tenant, field, season = scope
    if tuple(report["scope"]) != scope or digest(png) != report["mask_sha256"]:
        raise ValueError("scope or mask changed")
    if report["decision"] != "HOLD" or report["field_acceptance"] != "BLOCKED_INPUT":
        raise ValueError("unexpected decision")
    result = {"decision": "HOLD", "status": "UNKNOWN", "same_day_facts": []}
    if (
        report.get("training_source") == "synthetic"
        or report["status"] != "REVIEW_ONLY"
        or date.fromisoformat(report["day"]) > today
    ):
        return result
    state = load_owner(tenant, field, season)
    if not state:
        return result
    try:
        stamp = datetime.fromisoformat(state["as_of_time"])
    except (ValueError, TypeError, KeyError):
        return result
    if (
        stamp.tzinfo is None
        or not date.fromisoformat(report["day"]) <= stamp.astimezone(UTC).date() <= today
    ):
        return result
    from services.ai_agronomist.evidence_answer import _measurements

    if not _measurements(state, field, tenant):
        return result
    facts = fact_catalog(state, field_id=field)
    source = state.get("spectral") or {}
    if (
        (source.get("schema_version") or source.get("schema")) != "canonical_spectral_state.v1"
        or state["season_id"] != season
        or state["availability"].get("spectral") is not True
        or source.get("tenant_id") != tenant
        or source.get("field_id") != field
        or source.get("season_id") != season
        or source.get("acquisition_date") != report["day"]
        or source.get("quality_status") != "validated"
        or source.get("operational_eligible") is not True
        or source.get("estimated", False) is not False
        or source.get("quality_gate_passed", True) is not True
        or source.get("real_data", True) is not True
    ):
        return result
    for name in ("ndvi", "ndmi", "ndre"):
        item = facts.get("/spectral/indices/" + name)
        record = (source.get("index_provenance") or {}).get(name)
        if (
            item
            and -1 <= item["value"] <= 1
            and isinstance(record, dict)
            and record.get("acquisition_date") == report["day"]
            and record.get("quality_status") == "validated"
            and type(record.get("value")) in (float, int)
            and record["value"] == item["value"]
            and record.get("estimated", False) is False
        ):
            result["same_day_facts"].append(item)
    if result["same_day_facts"]:
        result.update(
            status="REVIEW_ONLY",
            state_digest=state["state_digest"],
            mask_sha256=report["mask_sha256"],
            day=report["day"],
        )
    return result
