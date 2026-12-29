"""Look up a lab-reviewed comparison for the exact pair, never from the HTTP body.

An operator-controlled read-only mount supplies <pair_sha256>.json after
reviewing co-registration and season records. A missing review is normal.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import date
from pathlib import Path

from fastapi import HTTPException
from raster_api_models import ChangeComparisonEvidence, FieldChangeRequest

from shared.field_change_summary import image_identity

logger = logging.getLogger("raster-service")
PIXELS_UNREAD = "change_source_pixels_unavailable"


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


def _common_pixels(req, before, after):
    """Both grids again, over the pixels both images measured; None when one cannot be read."""
    import object_store
    from raster_field_coverage import common_pixel_grids

    uris = [
        ((g.get("indicator_product") or {}).get("provenance") or {}).get("source_uri")
        for g in (before, after)
    ]
    if not all(uris):
        return None
    grid = before["grid"]
    try:
        return common_pixel_grids(
            *(object_store.to_gdal_path(uri) for uri in uris),
            len(grid),
            len(grid[0]),
            bounds=(-1, 1) if req.index == "ndvi" else None,
        )
    except ConnectionError as exc:
        raise HTTPException(503, "raster_lookup_failed") from exc
    except Exception as exc:  # noqa: BLE001 — said as a refusal, never as the older figure
        logger.warning("field change: source pixels not read (%s)", type(exc).__name__)
        return None


async def change_from(tenant, field, req) -> tuple[FieldChangeRequest, str]:
    """The request with the smallest change the map classifies, and who set that: the request, the
    farm (NDVI only, ADR-0064) or this service. A farm's value that cannot be read is said, not
    taken for unset."""
    if "slight_threshold" in req.model_fields_set:
        return req, "request"
    if req.index != "ndvi" or not tenant:
        return req, "service_default"
    from db_persist import _connect

    from shared.agronomy.agronomic_settings import NDVI_CHANGE, read_settings

    conn = await _connect()
    if conn is None:
        return req, "service_default_farm_value_unread"
    try:
        await conn.execute("SELECT set_config('app.current_tenant', $1, false)", str(tenant))
        found = await read_settings(conn, str(tenant), field, [NDVI_CHANGE])
    except Exception as exc:  # noqa: BLE001 — said in the answer, next to the map
        logger.warning("field change: farm setting not read (%s)", type(exc).__name__)
        return req, "service_default_farm_value_unread"
    finally:
        await conn.close()
    if NDVI_CHANGE not in found:
        return req, "service_default"
    return req.model_copy(update={"slight_threshold": found[NDVI_CHANGE]}), "farm_setting"


def compare_field_pair(tenant, field, req, before, after):
    """Compare authorized, aligned field observations with their optional review.

    The shown grids average each image over its own pixels, so their difference would also hold
    the difference between two parts of a cell. The change is drawn from the pixels both images
    measured, and without them there is no change to report.
    """
    from change_detection import detect_change

    key, review = reviewed_pair(tenant, field, req, before, after)
    common = _common_pixels(req, before, after)
    nothing = [[None] * len(row) for row in before["grid"]]
    result = detect_change(
        *(common or (nothing, nothing)),
        index=req.index,
        comparison_evidence=review,
        slight_threshold=req.slight_threshold,
        severe_threshold=req.severe_threshold,
    )
    # Whoever read the two means in an earlier request can tell whether these are their images.
    result["image_sha256"] = [
        image_identity(
            {
                **((g.get("indicator_product") or {}).get("provenance") or {}),
                "geometry_revision": (g.get("grid_identity") or {}).get("geometry_revision"),
                "mean": (g.get("stats") or {}).get("mean"),
            }
        )
        for g in (before, after)
    ]
    if common is None:
        result["reason_codes"] = [PIXELS_UNREAD]
        result["interpretation_ar"] = "تعذّرت قراءة إحدى الصورتين، فلا مقارنة بينهما الآن."
    return key, result
