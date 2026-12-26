"""Which version of its water-ledger row an irrigation proposal was read from.

The platform owns ``water_ledger`` and decision-service cannot read it. A proposal of the daily
bridge (``irrigation_deficit``) therefore keeps the figures that decide its depth. Before that depth
is requested, and again before the valve opens, the platform compares them with the row as it is, and
decision-service creates no request that opens water without the platform's signed word for exactly
the version it stored. Names and pure functions only: both services read them here.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

SCHEMA = "water-ledger-version/v1"
#: The key in ``decision_value``, and the name of the signed query argument of the execute route.
KEY = "ledger_version"
#: Who signs that the row still says it.
SERVICE = "sahool-platform"

DECISION_TYPE = "irrigation_deficit"
SOURCE_TYPE = "water_ledger"
DECISION_ID_PREFIX = "wtrdec_"
LINEAGE_PREFIX = "wtrlin_"

#: Compared as they are. ``confidence`` and the applied-water status change what the depth means.
EXACT_FIGURES = ("tenant_id", "field_id", "ledger_date", "applied_water_status", "confidence")
#: Compared within the rounding of a stored balance (mm).
DEPTH_FIGURES = ("depletion_mm", "deficit_mm", "taw_mm", "raw_mm")

CHECK_REQUIRED = "water_ledger_check_required"
CHECK_INVALID = "water_ledger_check_invalid"
CHECK_UNAVAILABLE = "water_ledger_check_unavailable"
#: One proposal of a field's ledger day waters it. decision-service holds the decisions and their
#: requests, so it says under this key of a plan's state what the day's other proposals came to.
DAY_KEY = "ledger_day"
SUPERSEDED = "water_ledger_proposal_superseded"
DAY_REQUESTED = "water_ledger_day_already_requested"
#: The one final refusal of the check before an opening, as the actuator knows it.
NOT_CURRENT = "water_ledger_decision_not_current"


def _digest(figures: dict[str, Any]) -> str:
    text = json.dumps(figures, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(f"{SCHEMA}\n{text}".encode()).hexdigest()


def ledger_version(
    *, tenant_id: str, field_id: str, ledger_date: str, applied_water_status: str, row: Any
) -> dict[str, Any]:
    """The version of ``row``. Neither its label nor when it was written is part of it.
    ``ValueError``: one of its figures is no finite number."""

    def number(name: str) -> float | None:
        value = row.get(name)
        return None if value is None else round(float(value), 3)

    figures = {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "ledger_date": ledger_date,
        "applied_water_status": applied_water_status,
        "confidence": number("confidence"),
        **{name: number(name) for name in DEPTH_FIGURES},
    }
    return {"schema": SCHEMA, "figures": figures, "digest": _digest(figures)}


def readable_version(value: Any) -> dict[str, Any] | None:
    """``value`` when it is a whole version whose digest is that of its own figures."""
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        return None
    figures = value.get("figures")
    if not isinstance(figures, dict) or set(figures) != {*EXACT_FIGURES, *DEPTH_FIGURES}:
        return None
    try:
        return value if value.get("digest") == _digest(figures) else None
    except (TypeError, ValueError):
        return None


def same_depths(one: dict[str, Any], other: dict[str, Any], *, tolerance_mm: float) -> bool:
    """Do two versions hold the same depths, rounding aside?"""
    a, b = one["figures"], other["figures"]
    for name in DEPTH_FIGURES:
        if a[name] is None or b[name] is None:
            if a[name] is not b[name]:
                return False
        elif abs(a[name] - b[name]) > tolerance_mm:
            return False
    return True


def same_balance(one: dict[str, Any], other: dict[str, Any], *, tolerance_mm: float) -> bool:
    """Do two versions say the same, rounding aside?"""
    exact = all(one["figures"][name] == other["figures"][name] for name in EXACT_FIGURES)
    return exact and same_depths(one, other, tolerance_mm=tolerance_mm)


def day_refusal(day: dict[str, Any]) -> str | None:
    """Why no proposal of the day but another one may water the field, from decision-service's words.
    The day that was watered comes first: a newer proposal would not change it."""
    if day["requested_decision_id"]:
        return DAY_REQUESTED
    return SUPERSEDED if day["newer_decision_id"] else None


def rests_on_ledger_row(*, decision_id: Any, decision_type: Any, decision_value: Any) -> bool:
    """Is this decision's depth read from a ledger row? Any one of its marks is enough."""
    value = decision_value if isinstance(decision_value, dict) else {}
    return (
        str(decision_type or "").strip().lower() == DECISION_TYPE
        or str(value.get("source_type") or "").strip().lower() == SOURCE_TYPE
        or str(decision_id or "").startswith(DECISION_ID_PREFIX)
        or str(value.get("candidate_lineage_id") or "").startswith(LINEAGE_PREFIX)
    )
