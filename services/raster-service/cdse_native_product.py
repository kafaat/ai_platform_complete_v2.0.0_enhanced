"""Request-bound native QA for CDSE Process API indicator products.

The four-band response carries the unmasked index, SCL, dataMask and a
one-based contributor ordinal. We apply the mask locally; asking CDSE to mask
is never accepted as proof that it did. Metadata is received in the same TAR,
not inferred from a catalogue candidate or a requested date.
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime

from band_math import MIN_REFLECTANCE_DENOMINATOR

SCHEMA = "sahool.cdse_native_product/1"
MASK_VERSION = "cdse-native-scl-datamask/3"
MAX_RESPONSE_BYTES = 128 * 1024 * 1024
MAX_METADATA_BYTES = 65536
# Process API default when ``input.bounds.properties.crs`` is omitted.
DEFAULT_REQUEST_CRS = "http://www.opengis.net/def/crs/OGC/1.3/CRS84"
# Each returned edge may sit at most this fraction of one requested output pixel
# from the requested bbox edge. Below half a pixel every returned pixel centre
# still falls in the requested cell, so pixel-to-ground assignment is unchanged;
# anything larger is a different grid (another place, CRS or pixel size).
GRID_EDGE_TOLERANCE_PX = 0.5


class CdseNoContributingScene(ValueError):
    """CDSE reported that no tile fed the output.

    ``updateOutputMetadata`` lists the tiles the provider mosaicked. An empty list
    is the provider's own statement that no acquisition passed the request's
    ``dataFilter`` (time window and ``maxCloudCoverage``), so the output carries no
    observation. It is a ``ValueError`` like every other rejection here, so callers
    still fail closed; only the reason differs from a malformed response.
    """


@dataclass(frozen=True)
class NativeProduct:
    tiff: bytes
    tiff_sha256: str
    evalscript_sha256: str
    tiles: tuple[tuple[str, str], ...]
    request_sha256: str | None = None
    expected_width: int | None = None
    expected_height: int | None = None
    expected_epsg: int | None = None
    expected_bbox: tuple[float, float, float, float] | None = None
    source_tiff_sha256: str | None = None


def request_digest(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _requested_grid(payload: dict) -> tuple[int, tuple[float, float, float, float]]:
    """EPSG and bbox the Process API was asked to render; the output grid is derived from both."""
    bounds = payload["input"]["bounds"]
    crs = str((bounds.get("properties") or {}).get("crs") or DEFAULT_REQUEST_CRS)
    authority, _, code = crs.rpartition("/")
    bbox = bounds.get("bbox")
    if crs == DEFAULT_REQUEST_CRS:
        epsg = 4326  # CRS84 is EPSG:4326 in lon/lat order, which is how bbox is written.
    elif authority.endswith("/EPSG/0") and code.isdigit():
        epsg = int(code)
    else:
        raise ValueError("cdse_native_request_grid_invalid")
    if not isinstance(bbox, list) or len(bbox) != 4:
        raise ValueError("cdse_native_request_grid_invalid")
    return epsg, tuple(float(v) for v in bbox)


def _assert_requested_grid(src, product: NativeProduct) -> None:
    """Returned CRS/bounds/transform/shape must be the grid the request bound."""
    from rasterio.crs import CRS

    if product.expected_epsg is None:
        return
    west, south, east, north = product.expected_bbox
    tol_x = GRID_EDGE_TOLERANCE_PX * (east - west) / product.expected_width
    tol_y = GRID_EDGE_TOLERANCE_PX * (north - south) / product.expected_height
    transform = src.transform
    returned = src.bounds
    if (
        CRS.from_user_input(src.crs).to_epsg() != product.expected_epsg
        # North-up, unrotated grid: rotated/flipped transforms are another grid.
        or transform.b != 0
        or transform.d != 0
        or transform.a <= 0
        or transform.e >= 0
        or abs(returned.left - west) > tol_x
        or abs(returned.right - east) > tol_x
        or abs(returned.bottom - south) > tol_y
        or abs(returned.top - north) > tol_y
    ):
        raise ValueError("cdse_native_grid_does_not_match_request")


# Mirror the physical domain of band_math.guarded_quotient in both wire formats.
# Tuples hold the denominator expression and inclusive range.
_QUOTIENT_DOMAIN = {
    "evi": ("s.B08 + 6*s.B04 - 7.5*s.B02 + 1", -1, 1),
    "savi": ("s.B08 + s.B04 + 0.5", -1.5, 1.5),
    "vari": ("s.B03 + s.B04 - s.B02", -1, 1),
    "gli": ("2*s.B03 + s.B04 + s.B02", -1, 1),
    "arvi": ("s.B08 + (2*s.B04 - s.B02)", -1, 1),
    "sipi": ("s.B08 - s.B04", 0, 2),
    "ccci": ("(s.B08 - s.B04) / (s.B08 + s.B04)", 0, 1),
    "msi": ("s.B08", 0, None),
    "reci": ("s.B05", -1, None),
    "gci": ("s.B03", -1, None),
}


def index_value_function(index, bands, expression):
    """Generate one scalar evaluator shared by the scalar and native QA scripts."""
    if index == "ndvi":
        # Match band_math.normalized_difference on unmodified reflectance.
        # NDVI permits any finite positive denominator, including below 0.005.
        return (
            "function indexValue(s) {\n"
            "  if (!Number.isFinite(s.B08) || !Number.isFinite(s.B04) || s.B08 < 0 || s.B04 < 0) return NaN;\n"
            "  const den = s.B08 + s.B04;\n"
            "  if (!Number.isFinite(den) || den <= 0) return NaN;\n"
            f"  const v = {expression};\n"
            "  return Number.isFinite(v) && Math.abs(v) <= 1 ? v : NaN;\n"
            "}\n"
        )
    if index not in _QUOTIENT_DOMAIN:
        return f"function indexValue(s) {{ return {expression}; }}\n"
    denominator, lo, hi = _QUOTIENT_DOMAIN[index]
    inputs = ", ".join(f"s.{band}" for band in bands)
    within_upper = "" if hi is None else f" && v <= {hi}"
    endpoint = ""
    if index == "sipi":
        # Sentinel-2 reflectances are delivered at float32 precision. Keep a
        # rounded physical endpoint without admitting a one-DN overshoot.
        endpoint = (
            "  const excess = (s.B08 - s.B02) - 2*den;\n"
            "  const tol = Math.pow(2,-23) * (s.B08 + 2*s.B04 + s.B02);\n"
            "  if (excess > 0 && excess <= tol) v = 2;\n"
        )
    return (
        "function indexValue(s) {\n"
        f"  if (![{inputs}].every(x => Number.isFinite(x) && x >= 0)) return NaN;\n"
        f"  const den = {denominator};\n"
        f"  if (!Number.isFinite(den) || den < {MIN_REFLECTANCE_DENOMINATOR}) return NaN;\n"
        f"  let v = {expression};\n"
        f"{endpoint}"
        f"  return Number.isFinite(v) && v >= {lo}{within_upper} ? v : NaN;\n"
        "}\n"
    )


def build_evalscript(index: str, expressions: dict) -> str:
    if index not in expressions:
        raise ValueError("unsupported_cdse_native_indicator")
    bands, expression = expressions[index]
    inputs = json.dumps([*bands, "SCL", "dataMask"])
    return (
        "//VERSION=3\n"
        "function setup() { return { "
        f"input: [{{bands: {inputs}}}], "
        'output: {bands: 4, sampleType: "FLOAT32"}, mosaicking: "TILE" }; }\n'
        f"{index_value_function(index, bands, expression)}"
        "function evaluatePixel(samples) {\n"
        "  for (let i = 0; i < samples.length; i++) {\n"
        "    const s = samples[i];\n"
        "    if (s.dataMask === 1) { const v = indexValue(s); "
        "return [v, s.SCL, s.dataMask, i + 1]; }\n"
        "  }\n"
        "  return [NaN, 0, 0, 0];\n"
        "}\n"
        "function updateOutputMetadata(scenes, inputMetadata, outputMetadata) {\n"
        f"  outputMetadata.userData = {{schema: {json.dumps(SCHEMA)}, "
        "tiles: scenes.tiles.map(t => ({id: String(t.shId), date: t.date}))};\n"
        "}\n"
    )


def decode_response(
    content: bytes, evalscript: str, *, request_payload: dict | None = None
) -> NativeProduct:
    """Read two bounded regular TAR members as bytes; never extract archive paths."""
    if len(content) > MAX_RESPONSE_BYTES:
        raise ValueError("cdse_native_response_too_large")
    parts: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:") as archive:
        for member in archive:
            if (
                member.name not in {"default.tif", "userdata.json"}
                or member.name in parts
                or not member.isfile()
            ):
                raise ValueError("cdse_native_response_members_invalid")
            limit = MAX_METADATA_BYTES if member.name == "userdata.json" else MAX_RESPONSE_BYTES
            if not 0 < member.size <= limit:
                raise ValueError("cdse_native_response_member_size_invalid")
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError("cdse_native_response_member_missing")
            parts[member.name] = stream.read(limit + 1)
    if set(parts) != {"default.tif", "userdata.json"}:
        raise ValueError("cdse_native_response_incomplete")
    metadata = json.loads(parts["userdata.json"])
    if not isinstance(metadata, dict) or metadata.get("schema") != SCHEMA:
        raise ValueError("cdse_native_metadata_schema_invalid")
    tiles = metadata.get("tiles")
    if isinstance(tiles, list) and not tiles:
        raise CdseNoContributingScene("cdse_native_no_contributing_scene")
    if not isinstance(tiles, list) or not 1 <= len(tiles) <= 256:
        raise ValueError("cdse_native_tiles_invalid")
    normalized = []
    for tile in tiles:
        if not isinstance(tile, dict):
            raise ValueError("cdse_native_tile_invalid")
        scene = tile.get("id")
        if (
            not isinstance(scene, str)
            or not scene.isascii()
            or not scene.isdigit()
            or len(scene) > 32
        ):
            raise ValueError("cdse_native_scene_identity_missing")
        try:
            date = datetime.fromisoformat(str(tile.get("date", "")).replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("cdse_native_acquisition_invalid") from None
        if date.tzinfo is None:
            raise ValueError("cdse_native_acquisition_timezone_missing")
        normalized.append((f"cdse:sh:{scene}", date.astimezone(UTC).isoformat()))
    expected_epsg, expected_bbox = (
        _requested_grid(request_payload) if request_payload else (None, None)
    )
    return NativeProduct(
        tiff=parts["default.tif"],
        tiff_sha256=hashlib.sha256(parts["default.tif"]).hexdigest(),
        evalscript_sha256=hashlib.sha256(evalscript.encode()).hexdigest(),
        tiles=tuple(normalized),
        request_sha256=request_digest(request_payload) if request_payload else None,
        expected_width=request_payload["output"]["width"] if request_payload else None,
        expected_height=request_payload["output"]["height"] if request_payload else None,
        expected_epsg=expected_epsg,
        expected_bbox=expected_bbox,
    )


def measured_pixels(src, product: NativeProduct, source_path: str, *, clip_inside=None):
    """Apply returned native QA and bind a single actual contributor to pixels."""
    import numpy as np
    from imagery_product_identity import canonical_processing_version

    with open(source_path, "rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != product.tiff_sha256:
            raise ValueError("cdse_native_product_checksum_mismatch")
    if src.crs is None:
        raise ValueError("cdse_native_crs_missing")
    if src.count != 4:
        raise ValueError("cdse_native_product_band_count_invalid")
    if not 0 < src.width <= 2500 or not 0 < src.height <= 2500:
        raise ValueError("cdse_native_dimensions_out_of_bounds")
    if product.expected_width is not None and (src.width, src.height) != (
        product.expected_width,
        product.expected_height,
    ):
        raise ValueError("cdse_native_dimensions_do_not_match_request")
    # Request hash proves what was asked, not where the pixels are: bind the grid too.
    _assert_requested_grid(src, product)
    value, scl, data_mask, contributor = src.read().astype("float32")
    value = np.where(src.read_masks(1) > 0, value, np.nan)
    present = data_mask == 1
    if not np.isin(data_mask, [0, 1]).all():
        raise ValueError("cdse_native_data_mask_invalid")
    if not np.isin(scl[present], range(12)).all():
        raise ValueError("cdse_native_scl_invalid")
    if not np.isin(contributor[present], range(1, len(product.tiles) + 1)).all():
        raise ValueError("cdse_native_contributor_invalid")
    if clip_inside is not None:
        if clip_inside.shape != present.shape or clip_inside.dtype != np.dtype(bool):
            raise ValueError("cdse_native_field_mask_invalid")
        present &= clip_inside
    # Native SCL 0 (no data) and 1 (saturated/defective) are never usable.
    cloud = present & np.isin(scl, [3, 8, 9, 10, 11])
    keep = present & np.isin(scl, [2, 4, 5, 6, 7]) & np.isfinite(value)
    contributors = np.unique(contributor[keep]).astype("int64")
    if len(contributors) != 1:
        raise ValueError("cdse_native_single_contributor_required")
    scene_id, acquired = product.tiles[int(contributors[0]) - 1]
    cloud_pct = float(cloud.sum()) * 100.0 / int(present.sum())
    return np.where(keep, value, np.nan), {
        "scene_id": scene_id,
        "acquisition_datetime": acquired,
        "algorithm_version": f"cdse-evalscript-sha256:{product.evalscript_sha256}",
        "qa_mask_version": MASK_VERSION,
        "input_checksum": product.source_tiff_sha256 or product.tiff_sha256,
        "request_sha256": product.request_sha256,
        "local_processing_version": canonical_processing_version(),
        "native_field_clip_applied": clip_inside is not None,
        "native_field_pixels": int(clip_inside.sum()) if clip_inside is not None else None,
        "native_invalid_scl_pixels": int((present & np.isin(scl, [0, 1])).sum()),
        "cloud_pct": cloud_pct,
        "native_present_pixels": int(present.sum()),
        "native_cloud_pixels": int(cloud.sum()),
        "native_valid_pixels": int(keep.sum()),
    }
