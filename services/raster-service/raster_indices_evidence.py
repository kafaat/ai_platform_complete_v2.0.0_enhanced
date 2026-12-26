"""Evidence sufficiency of a field-mean index served by ``GET /v1/indices``.

Measured defect (register case 1): a mean computed from 5% clear pixels with
``quality_score`` 0.0 was served to field-intelligence like any other value, and the
consumer had nothing to tell it apart. A value is now presented only when its layer's
recorded quality allows it; otherwise it is withheld and the reason is stated.

Thresholds are the platform's existing ones: 0.55 is the vegetation service's
``VEGETATION_MIN_QUALITY`` (``quality_score`` from cloud/QA masking), and 0.60 is the
minimum valid-pixel share used by ``eo_stage_mismatch`` and ``indicator_registry``.
"""

from __future__ import annotations

import math
from typing import Any

from raster_available_dates import utc_day, utc_instant
from raster_cloud_mask_strategies import cloud_is_unmasked

MIN_QUALITY_SCORE = 0.55
MIN_FIELD_VALID_RATIO = 0.60
RADAR_INDICES = frozenset({"rvi", "sar"})  # radar sees through cloud


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def quality_score(payload: dict[str, Any]) -> float | None:
    """Only an absent native score permits fallback to confidence."""
    score = payload.get("quality_score")
    return _number(score if score is not None else payload.get("confidence"))


def refusal_reasons(
    payload: dict[str, Any], mask: str | None, *, provenance: dict[str, Any] | None = None
) -> list[str]:
    """Why an image may be shown but not approved as a measurement of its field.

    The owner's rule: cloud must be accounted for, by a known mask or a reported share of zero, and
    60 % of the field's pixels must be valid (a first limit, for the agronomist to confirm). A
    drone image is no exception until it carries a recorded check in place of the mask, which
    nothing records yet. The share is that of the saved field boundary, and nothing stands in for
    it: a rectangle full of valid pixels may cover a tenth of the field. The rectangle's own share
    must be there too: an image without it was not measured.
    """
    rectangle = _number(payload.get("valid_pixel_ratio"))
    coverage = payload.get("field_coverage")
    share = _number(coverage.get("valid_pixel_ratio")) if isinstance(coverage, dict) else None
    reasons = []
    quality = quality_score(payload)
    supplied = payload.get("quality_score") is not None or payload.get("confidence") is not None
    if supplied and (quality is None or not 0 <= quality <= 1):
        reasons.append("quality_score_invalid")
    elif quality is not None and quality < MIN_QUALITY_SCORE:
        reasons.append("quality_score_below_minimum")
    if payload.get("quality_gate_passed", True) is not True:
        reasons.append("upstream_quality_gate_failed")
    if payload.get("real_data", True) is not True:
        reasons.append("not_real_data")
    # Drone imagery has no native QA mask. A numeric zero is not a recorded inspection.
    if any(
        str(record.get(key) or "").strip().lower().replace("-", "_")
        in {"drone", "drone_orthomosaic"}
        for record in (payload, payload.get("provenance"), provenance)
        if isinstance(record, dict)
        for key in ("source_format", "satellite", "source", "provider")
    ):
        reasons.append("drone_inspection_unverified")
    if payload.get("index") not in RADAR_INDICES and cloud_is_unmasked(
        payload.get("cloud_pct"), mask
    ):
        reasons.append("cloud_not_accounted_for")
    if rectangle is None or share is None or not (0 <= rectangle <= 1 and 0 <= share <= 1):
        reasons.append("valid_pixel_share_not_measured")
    elif rectangle == 0 or share < MIN_FIELD_VALID_RATIO:
        reasons.append("valid_pixel_share_below_minimum")
    return reasons


def assess_layer(layer: dict[str, Any]) -> dict[str, Any]:
    """Per-index evidence record from the layer's own QA metadata (never recomputed).

    ``field_coverage`` is the share of the stored field polygon's pixel centres that hold a
    valid value (``raster_field_coverage``); without it the coverage stays unknown rather
    than read from the bounding-box ratio, which undercounts non-rectangular fields.

    A value is withheld for what refuses the image everywhere else (:func:`refusal_reasons`) too.
    """
    coverage = layer.get("field_coverage")
    field_ratio = _number(coverage.get("valid_pixel_ratio")) if isinstance(coverage, dict) else None
    quality = quality_score(layer)
    reasons: list[str] = []
    # A worker's own copy may name a mask that was asked for and never applied.
    masked = layer.get("cloud_mask_applied") is True
    reasons += refusal_reasons(layer, layer.get("qa_mask_version") if masked else None)
    if layer.get("successor_unreadable"):
        reasons.append("successor_unreadable")
    acquired = layer.get("acquisition_date")
    try:
        instant = utc_instant(acquired)
        day = utc_day(acquired)
    except OverflowError:
        instant = day = None
    return {
        "sufficient": not reasons,
        "observed_at": day,
        "acquisition_datetime": instant.isoformat() if instant else None,
        "reasons": reasons,
        "quality_score": quality,
        "min_quality_score": MIN_QUALITY_SCORE,
        "field_valid_pixel_ratio": field_ratio,
        "min_field_valid_pixel_ratio": MIN_FIELD_VALID_RATIO,
        "cloud_pct": _number(layer.get("cloud_pct")),
    }
