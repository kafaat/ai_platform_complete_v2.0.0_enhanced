"""Exercise production VRT + band_math against an independent pixel oracle."""

from __future__ import annotations

import hashlib
import json
import math
import sys
import tempfile
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services/raster-service"))


def valid_samples(red, nir, scl):
    import numpy as np

    return (
        np.isfinite(red)
        & np.isfinite(nir)
        & np.isin(scl, [2, 4, 5, 6, 7])
        & (red >= 0)
        & (nir >= 0)
        & (red <= 1.2)
        & (nir <= 1.2)
        & ((red + nir) > 0)
    )


def checked_error(actual, reference):
    import numpy as np

    if actual.shape != reference.shape or not actual.size:
        raise AssertionError("empty or unmatched NDVI")
    if np.ma.is_masked(actual) or np.ma.is_masked(reference):
        raise AssertionError("masked NDVI comparison")
    error = float(np.max(np.abs(actual - reference)))
    if not np.isfinite(error) or error > 1e-6:
        raise AssertionError("invalid NDVI or error above 1e-6")
    return error


def compare_window(paths, geometry, directory):
    import band_math
    import numpy as np
    import rasterio
    from rasterio.features import geometry_mask
    from rasterio.warp import Resampling, reproject, transform_geom
    from stac_vrt import build_band_vrt

    vrt, mapping = build_band_vrt(
        paths, str(directory), clip_geometry=geometry, max_pixels=1_000_000
    )
    with rasterio.open(vrt) as src:
        if src.crs.to_epsg() is None or abs(src.res[0] - 10) > 1e-9 or abs(src.res[1] - 10) > 1e-9:
            raise ValueError("experiment requires a projected 10 m grid")
        if not src.crs.is_projected or src.crs.linear_units != "metre":
            raise ValueError("experiment requires metre units")
        shape, transform, crs = src.shape, src.transform, src.crs
        polygon = transform_geom("EPSG:4326", crs, geometry)
        inside = geometry_mask([polygon], shape, transform, invert=True)
        actual, reference = {}, {}
        for name in ("red", "nir", "scl"):
            index = mapping[name]
            raw = src.read(index, masked=True).astype("float64").filled(np.nan)
            actual[name] = (
                band_math.to_reflectance(raw, src.scales[index - 1], src.offsets[index - 1], np)
                if name != "scl"
                else raw
            )
            # Independent alignment uses reproject, not the VRT or its sidecars.
            with rasterio.open(paths[name]) as source:
                data = source.read(1, masked=True).astype("float64").filled(np.nan)
                target = np.full(shape, np.nan)
                reproject(
                    data,
                    target,
                    src_transform=source.transform,
                    src_crs=source.crs,
                    src_nodata=np.nan,
                    dst_transform=transform,
                    dst_crs=crs,
                    dst_nodata=np.nan,
                    resampling=Resampling.nearest,
                )
                reference[name] = (
                    target * source.scales[0] + source.offsets[0] if name != "scl" else target
                )

    def validity(bands):
        return inside & valid_samples(bands["red"], bands["nir"], bands["scl"])

    av, rv = validity(actual), validity(reference)
    if not np.array_equal(av, rv):
        raise AssertionError("validity masks differ")
    if not av.any():
        raise AssertionError("no valid pixels; cannot prove numerical equivalence")
    actual_ndvi = band_math.ndvi(actual["red"][av], actual["nir"][av], np)
    r, n = reference["red"][rv], reference["nir"][rv]
    expected = (n - r) / (n + r)
    error = checked_error(actual_ndvi, expected)
    # A separate diagnostic; these operations intentionally have different meanings.
    order_delta = float(np.mean(expected) - (np.mean(n) - np.mean(r)) / (np.mean(n) + np.mean(r)))
    return {
        "valid_pixels": int(av.sum()),
        "mean_ndvi": float(np.mean(actual_ndvi, dtype=np.float64)),
        "grid_sha256": hashlib.sha256(
            json.dumps(
                [shape, list(transform), crs.to_epsg(), geometry], sort_keys=True, allow_nan=False
            ).encode()
        ).hexdigest(),
        "mask_sha256": hashlib.sha256(av.tobytes()).hexdigest(),
        "ndvi_sha256": hashlib.sha256(actual_ndvi.astype("<f8").tobytes()).hexdigest(),
        "mask_equal": True,
        "max_error": error,
        "mean_ndvi_minus_ndvi_of_means": order_delta,
        "correctness_pass": True,
        "performance_status": "NOT_MEASURED",
    }


def benchmark_windows(paths, geometries, repeats=20):
    """Repeated per-field VRT construction versus a shared scene VRT.

    This measures the named helper strategies, not the HTTP service or current
    production batch implementation. OS/provider cache is uncontrolled. Bytes
    count materialized arrays, never claimed as network transfer.
    """
    import resource

    import band_math
    import numpy as np
    import rasterio
    from rasterio.mask import mask
    from rasterio.warp import transform_geom
    from stac_vrt import build_band_vrt

    from .spatial import percentile

    if repeats < 20 or not geometries:
        raise ValueError("requires geometries and at least 20 repeats")

    def read_field(source, mapping, geometry):
        polygon = transform_geom("EPSG:4326", source.crs, geometry)
        data, transform = mask(
            source,
            [polygon],
            crop=True,
            filled=False,
            indexes=[mapping[x] for x in ("red", "nir", "scl")],
        )
        data = data.astype("float64").filled(np.nan)
        red = band_math.to_reflectance(
            data[0], source.scales[mapping["red"] - 1], source.offsets[mapping["red"] - 1], np
        )
        nir = band_math.to_reflectance(
            data[1], source.scales[mapping["nir"] - 1], source.offsets[mapping["nir"] - 1], np
        )
        valid = valid_samples(red, nir, data[2])
        values = np.full(red.shape, np.nan)
        values[valid] = band_math.ndvi(red[valid], nir[valid], np)
        if not np.isfinite(values[valid]).all():
            raise AssertionError("nonfinite valid NDVI")
        return values, transform, data.nbytes + values.nbytes

    timings = {"per_field_vrt": [], "shared_scene_vrt": []}
    logical_bytes = {}
    first = {}
    with tempfile.TemporaryDirectory() as directory:
        for sample in range(repeats + 1):
            order = list(timings) if sample % 2 == 0 else list(reversed(timings))
            outputs = {}
            for strategy in order:
                start = time.perf_counter()
                results, materialized = [], 0
                with tempfile.TemporaryDirectory(dir=directory) as bundle:
                    if strategy == "shared_scene_vrt":
                        # Construct one bounded grid for all fields in this scene.
                        from rasterio.features import bounds

                        boxes = [bounds(g) for g in geometries]
                        west, south = min(b[0] for b in boxes), min(b[1] for b in boxes)
                        east, north = max(b[2] for b in boxes), max(b[3] for b in boxes)
                        envelope = {
                            "type": "Polygon",
                            "coordinates": [
                                [
                                    [west, south],
                                    [east, south],
                                    [east, north],
                                    [west, north],
                                    [west, south],
                                ]
                            ],
                        }
                        vrt, mapping = build_band_vrt(
                            paths, bundle, clip_geometry=envelope, max_pixels=1_000_000
                        )
                        with rasterio.open(vrt) as src:
                            for geometry in geometries:
                                values, transform, size = read_field(src, mapping, geometry)
                                results.append((values, transform))
                                materialized += size
                    else:
                        for geometry in geometries:
                            with tempfile.TemporaryDirectory(dir=bundle) as field_bundle:
                                vrt, mapping = build_band_vrt(
                                    paths,
                                    field_bundle,
                                    clip_geometry=geometry,
                                    max_pixels=1_000_000,
                                )
                                with rasterio.open(vrt) as src:
                                    values, transform, size = read_field(src, mapping, geometry)
                                    results.append((values, transform))
                                    materialized += size
                elapsed = time.perf_counter() - start
                if sample == 0:
                    first[strategy] = elapsed
                else:
                    timings[strategy].append(elapsed)
                logical_bytes[strategy] = materialized
                outputs[strategy] = results
            for (a, at), (b, bt) in zip(
                outputs["per_field_vrt"], outputs["shared_scene_vrt"], strict=True
            ):
                if not at.almost_equals(bt) or a.shape != b.shape:
                    raise AssertionError("candidate output grid differs")
                if not np.array_equal(np.isfinite(a), np.isfinite(b)):
                    raise AssertionError("candidate mask differs")
                if not np.isfinite(a).any() or not np.allclose(
                    a, b, atol=1e-6, rtol=0, equal_nan=True
                ):
                    raise AssertionError("candidate NDVI differs or is empty")
    summaries = {
        k: {"p50": percentile(v, 0.5), "p95": percentile(v, 0.95), "n": len(v)}
        for k, v in timings.items()
    }
    gain = 1 - summaries["shared_scene_vrt"]["p95"] / summaries["per_field_vrt"]["p95"]
    return {
        "timings": summaries,
        "first_open_seconds": first,
        "cache": "uncontrolled",
        "p95_gain": gain,
        "adoption_pass": gain >= 0.2,
        "correctness_pass": True,
        "materialized_array_bytes": logical_bytes,
        "network_bytes_status": "NOT_MEASURED",
        "peak_process_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        "scope": "VRT helpers; excludes discovery, HTTP API, upload and persistence",
    }


def freeze_window(result: dict) -> bytes:
    """Only serialize a successful, nonempty comparison for an independent scorer."""
    if (
        not isinstance(result, dict)
        or result.get("mask_equal") is not True
        or result.get("correctness_pass") is not True
        or type(result.get("valid_pixels")) is not int
        or result["valid_pixels"] <= 0
    ):
        raise ValueError("unqualified_window")
    for key in ("grid_sha256", "mask_sha256", "ndvi_sha256"):
        value = result.get(key)
        if (
            not isinstance(value, str)
            or len(value) != 64
            or any(c not in "0123456789abcdef" for c in value)
        ):
            raise ValueError("stage_digest_missing")
    for key, low, high in (("mean_ndvi", -1, 1), ("max_error", 0, 1e-6)):
        if type(result.get(key)) not in (float, int) or not low <= result[key] <= high:
            raise ValueError("invalid_window_metric")
    return json.dumps(result, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def score_window(
    receipt: bytes, expected_digest: str, *, expected_pixels: int, expected_mean: float
):
    """Evaluator only: caller supplies a separately pinned digest and withheld controls."""
    if hashlib.sha256(receipt).hexdigest() != expected_digest:
        raise ValueError("window_digest_mismatch")
    result = json.loads(receipt)
    if freeze_window(result) != receipt:
        raise ValueError("noncanonical_window")
    if (
        type(expected_pixels) is not int
        or expected_pixels != result["valid_pixels"]
        or type(expected_mean) not in (float, int)
        or not -1 <= expected_mean <= 1
        or not math.isclose(expected_mean, result["mean_ndvi"], abs_tol=1e-6, rel_tol=0)
    ):
        raise ValueError("reference_mismatch")
    return {"status": "PASS_SCOPED", "window_sha256": expected_digest}


@dataclass(frozen=True)
class WindowControl:
    receipt_sha256: str
    grid_sha256: str
    mask_sha256: str
    pixels: int
    mean: float


def _valid_id(value):
    return type(value) is str and bool(value) and value == value.strip() and value.isprintable()


def score_batch(
    windows: Iterable[tuple[tuple[str, str], bytes]],
    controls: Mapping[tuple[str, str], WindowControl],
) -> dict:
    """All or nothing for one tenant and revision; keys are field ID and UTC day.

    The evaluator supplies the trusted snapshot index and independent spatial
    and numerical controls. No decision is emitted for incomplete submissions.
    """
    pending = dict(controls)
    if not pending:
        raise ValueError("empty_controls")
    accepted = []
    for key, receipt in windows:
        if (
            not isinstance(key, tuple)
            or len(key) != 2
            or not _valid_id(key[0])
            or not isinstance(key[1], str)
            or date.fromisoformat(key[1]).isoformat() != key[1]
            or key not in pending
        ):
            raise ValueError("unexpected_or_duplicate_window")
        ref = pending.pop(key)
        score_window(
            receipt, ref.receipt_sha256, expected_pixels=ref.pixels, expected_mean=ref.mean
        )
        result = json.loads(receipt)
        if ref.grid_sha256 != result["grid_sha256"] or ref.mask_sha256 != result["mask_sha256"]:
            raise ValueError("spatial_reference_mismatch")
        accepted.append((key, ref.receipt_sha256))
    if pending:
        raise ValueError("incomplete_batch")
    manifest = json.dumps(sorted(accepted), separators=(",", ":")).encode()
    return {
        "status": "PASS_SCOPED",
        "windows": len(accepted),
        "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
    }


def freeze_submission(
    path: Path, windows: Iterable[tuple[tuple[str, str], bytes]], *, tenant: str, revision: str
) -> str:
    """Create a single write-once snapshot. Keep its returned digest separately."""
    import os

    if not all(_valid_id(v) for v in (tenant, revision)):
        raise ValueError("invalid_scope")
    rows = []
    seen = set()
    for key, receipt in windows:
        if (
            not isinstance(key, tuple)
            or len(key) != 2
            or not all(_valid_id(t) for t in key)
            or date.fromisoformat(key[1]).isoformat() != key[1]
            or key in seen
        ):
            raise ValueError("invalid_observation_id")
        if type(receipt) is not bytes or freeze_window(json.loads(receipt)) != receipt:
            raise ValueError("noncanonical_window")
        seen.add(key)
        rows.append([key, receipt.decode()])
    if not rows:
        raise ValueError("empty_submission")
    raw = json.dumps([tenant, revision, sorted(rows)], separators=(",", ":")).encode()
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        draft = Path(folder) / "draft"
        draft.write_bytes(raw)
        draft.chmod(0o400)
        os.link(draft, path)
    return hashlib.sha256(raw).hexdigest()


def evaluate_submission(
    path: Path,
    expected_sha256: str,
    controls: Mapping[tuple[str, str], WindowControl],
    *,
    tenant: str,
    revision: str,
) -> dict:
    """Read the pinned bytes once. Controls are only supplied to this evaluator."""
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("submission_digest_mismatch")
    owner, version, rows = json.loads(raw)
    if not all(map(_valid_id, (tenant, revision))) or (owner, version) != (tenant, revision):
        raise ValueError("scope_mismatch")
    result = score_batch(((tuple(key), receipt.encode()) for key, receipt in rows), controls)
    return {**result, "submission_sha256": expected_sha256}
