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

from typing import Any

MIN_QUALITY_SCORE = 0.55
MIN_FIELD_VALID_RATIO = 0.60


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def assess_layer(layer: dict[str, Any]) -> dict[str, Any]:
    """Per-index evidence record from the layer's own QA metadata (never recomputed).

    ``field_coverage`` is the share of the stored field polygon's pixel centres that hold a
    valid value (``raster_field_coverage``); without it the coverage stays unknown rather
    than read from the bounding-box ratio, which undercounts non-rectangular fields.
    """
    coverage = layer.get("field_coverage")
    field_ratio = _number(coverage.get("valid_pixel_ratio")) if isinstance(coverage, dict) else None
    quality = _number(layer.get("quality_score"))
    reasons: list[str] = []
    if quality is not None and quality < MIN_QUALITY_SCORE:
        reasons.append("quality_score_below_minimum")
    if field_ratio is not None and field_ratio < MIN_FIELD_VALID_RATIO:
        reasons.append("field_coverage_below_minimum")
    if layer.get("successor_unreadable"):
        reasons.append("successor_unreadable")
    return {
        "sufficient": not reasons,
        "reasons": reasons,
        "quality_score": quality,
        "min_quality_score": MIN_QUALITY_SCORE,
        "field_valid_pixel_ratio": field_ratio,
        "min_field_valid_pixel_ratio": MIN_FIELD_VALID_RATIO,
        "cloud_pct": _number(layer.get("cloud_pct")),
    }
