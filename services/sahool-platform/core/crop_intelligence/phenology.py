from __future__ import annotations

from typing import Any

from core.gdd_phenology import (
    finite_number,
    gdd_stage_thresholds,
    phenology_progress,
)
from core.gdd_phenology import (
    gdd_to_maturity as card_gdd_to_maturity,
)
from core.season_phenology import resolve_crop_id

_SCHEMA = "crop_phenology_state.v1"
_PRODUCT_VERSION = "crop-phenology/1.0.0"
_STAGE_FRACTIONS = (("initial", 0.20), ("development", 0.30), ("mid", 0.30), ("late", 0.20))


def _finite_non_negative(value: object) -> float | None:
    value = finite_number(value)
    return value if value is not None and value >= 0 else None


def build_phenology_state(
    *,
    gdd_cumulative: float | None,
    gdd_to_maturity: float | None,
    method: str | None,
    formula_version: str | None,
    source_ids: list[str] | None = None,
    crop: str | None = None,
) -> dict[str, Any]:
    """Interpret an already-computed canonical GDD product into crop stages."""
    gdd = _finite_non_negative(gdd_cumulative)
    maturity = _finite_non_negative(gdd_to_maturity)
    if gdd is None or maturity in (None, 0):
        return {
            "schema": _SCHEMA,
            "product_version": _PRODUCT_VERSION,
            "status": "unavailable",
            "gdd_cumulative": gdd,
            "gdd_to_maturity": maturity,
            "progress": None,
            "current_stage": None,
            "stage": None,
            "stage_basis": None,
            "previous_stage": None,
            "next_stage": None,
            "next_stage_gdd": None,
            "past_maturity": None,
            "method": method,
            "formula_version": formula_version,
            "evidence_ids": list(dict.fromkeys(source_ids or [])),
            "limitations": ["canonical_gdd_or_maturity_threshold_missing"],
        }

    raw_progress = gdd / maturity
    progress = min(1.0, raw_progress)
    crop_id = resolve_crop_id(crop)
    card_maturity = card_gdd_to_maturity(crop_id)
    thresholds = gdd_stage_thresholds(crop_id)
    if card_maturity == maturity and thresholds:
        resolved = phenology_progress(crop_id, None, gdd)
        names = [threshold["stage"] for threshold in thresholds]
        current_index = names.index(resolved["stage"])
        next_threshold = thresholds[current_index]["gdd_end"]
        stage_basis = "crop_card_gdd"
    else:
        cumulative = 0.0
        names = [name for name, _ in _STAGE_FRACTIONS]
        current_index = len(names) - 1
        next_threshold = maturity
        for index, (_, fraction) in enumerate(_STAGE_FRACTIONS):
            cumulative += fraction
            if progress <= cumulative:
                current_index = index
                next_threshold = cumulative * maturity
                break
        stage_basis = "generic_progress"

    current = names[current_index]
    previous = names[current_index - 1] if current_index > 0 else None
    next_stage = names[current_index + 1] if current_index + 1 < len(names) else None
    return {
        "schema": _SCHEMA,
        "product_version": _PRODUCT_VERSION,
        "status": "available",
        "gdd_cumulative": round(gdd, 4),
        "gdd_to_maturity": round(maturity, 4),
        "progress": round(progress, 4),
        "current_stage": current,
        "stage": current,
        "stage_basis": stage_basis,
        "previous_stage": previous,
        "next_stage": next_stage,
        "next_stage_gdd": round(next_threshold, 4) if next_stage is not None else None,
        "past_maturity": gdd >= maturity,
        "method": method,
        "formula_version": formula_version,
        "evidence_ids": list(dict.fromkeys(source_ids or [])),
        "limitations": [],
    }
