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

import drone_quality
from raster_available_dates import utc_day, utc_instant
from raster_cloud_mask_strategies import cloud_is_unmasked
from scene_policy import MIN_FIELD_VALID_RATIO

MIN_QUALITY_SCORE = 0.55
RADAR_INDICES = frozenset({"rvi", "sar"})  # radar sees through cloud
DISPLAY_IMAGE = "truecolor"  # a picture for the map: it has no index value


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:  # a whole number no float holds: JSON sets no limit
        return None
    return number if math.isfinite(number) else None


def refusal_reasons(payload: dict[str, Any], mask: str | None) -> list[str]:
    """Why an image may be shown but not approved as a measurement of its field.

    The owner's rule: cloud must be accounted for, by a known mask or a reported share of zero, and
    60 % of the field's pixels must be valid (a first limit, for the agronomist to confirm). A
    drone image has no mask, and no strategy that could measure its cloud: only a recorded and
    reviewed inspection of that very image accounts for it (``drone_quality``, ADR-0061), whatever
    share or mask is reported, and it accounts for nothing else. The share is that of the saved
    field boundary, and nothing stands in for it: a rectangle full of valid pixels may cover a tenth
    of the field. The rectangle's own share must be there too: an image without it was not measured.
    """
    rectangle = _number(payload.get("valid_pixel_ratio"))
    coverage = payload.get("field_coverage")
    share = _number(coverage.get("valid_pixel_ratio")) if isinstance(coverage, dict) else None
    inspection = payload.get("drone_quality")
    drone = (
        isinstance(inspection, dict)
        or drone_quality.is_drone(payload)
        # ``satellite`` is the name raster_assets keeps the source format under.
        or drone_quality.DRONE in (payload.get("source"), payload.get("satellite"))
    )
    reasons = []
    if payload.get("index") == DISPLAY_IMAGE:
        reasons.append("display_image_not_a_measurement")
    if drone:
        inspection = inspection if isinstance(inspection, dict) else {}
        if inspection.get("accepted") is not True:
            reasons += ["cloud_not_accounted_for", *(inspection.get("reasons") or [])]
    elif payload.get("index") not in RADAR_INDICES and cloud_is_unmasked(
        payload.get("cloud_pct"), mask
    ):
        reasons.append("cloud_not_accounted_for")
    if rectangle is None or share is None or not (0 <= rectangle <= 1 and 0 <= share <= 1):
        reasons.append("valid_pixel_share_not_measured")
    elif rectangle == 0 or share < MIN_FIELD_VALID_RATIO:
        reasons.append("valid_pixel_share_below_minimum")
    return reasons


def _quality_reasons(layer: dict[str, Any]) -> tuple[float | None, list[str]]:
    """The recorded score of a layer, and why its own quality metadata refuses it.

    Confidence stands in only for a score that is absent. What was recorded and is no share of one
    is not an absent score: it is refused and not repeated as a figure.
    """
    recorded = layer.get("quality_score")
    if recorded is None:
        recorded = layer.get("confidence")
    quality = _number(recorded)
    if quality is not None and not 0 <= quality <= 1:
        quality = None
    reasons = []
    if recorded is not None and quality is None:
        reasons.append("quality_score_invalid")
    elif quality is not None and quality < MIN_QUALITY_SCORE:
        reasons.append("quality_score_below_minimum")
    if layer.get("quality_gate_passed", True) is not True:
        reasons.append("upstream_quality_gate_failed")
    if layer.get("real_data", True) is not True:
        reasons.append("not_real_data")
    return quality, reasons


def assess_layer(layer: dict[str, Any]) -> dict[str, Any]:
    """Per-index evidence record from the layer's own QA metadata (never recomputed).

    ``field_coverage`` is the share of the stored field polygon's pixel centres that hold a
    valid value (``raster_field_coverage``); without it the coverage stays unknown rather
    than read from the bounding-box ratio, which undercounts non-rectangular fields.

    A value is withheld for what refuses the image everywhere else (:func:`refusal_reasons`) too.
    """
    coverage = layer.get("field_coverage")
    field_ratio = _number(coverage.get("valid_pixel_ratio")) if isinstance(coverage, dict) else None
    quality, reasons = _quality_reasons(layer)
    # The name of a mask counts only where the mask was applied, as for every other reader.
    applied = layer.get("cloud_mask_applied") is True
    reasons += refusal_reasons(layer, layer.get("qa_mask_version") if applied else None)
    if layer.get("successor_unreadable"):
        reasons.append("successor_unreadable")
    instant = utc_instant(layer.get("acquisition_date"))
    return {
        "sufficient": not reasons,
        # Of this index's own image: the indices of one answer may be of different days.
        "observed_at": utc_day(layer.get("acquisition_date")),
        "acquisition_datetime": instant.isoformat() if instant else None,
        "reasons": reasons,
        "quality_score": quality,
        "min_quality_score": MIN_QUALITY_SCORE,
        "field_valid_pixel_ratio": field_ratio,
        "min_field_valid_pixel_ratio": MIN_FIELD_VALID_RATIO,
        "cloud_pct": _number(layer.get("cloud_pct")),
    }
