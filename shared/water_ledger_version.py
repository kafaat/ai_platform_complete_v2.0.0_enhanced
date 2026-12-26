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
import math
from datetime import date
from decimal import Decimal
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
PLAN_DEPTH_UNPROVEN = "water_ledger_plan_depth_unproven"
PLAN_DEPTH_EXCEEDS_DEFICIT = "water_ledger_plan_depth_exceeds_deficit"
#: One proposal of a field's ledger day waters it. decision-service holds the decisions and their
#: requests, so it says under this key of a plan's state what the day's other proposals came to.
DAY_KEY = "ledger_day"
SUPERSEDED = "water_ledger_proposal_superseded"
DAY_REQUESTED = "water_ledger_day_already_requested"
#: A person's task under a plan to stop that says more than to stop. It has no depth to compare with
#: the ledger; the same stop without the rest is asked nothing.
STOP_SAYS_MORE = "water_ledger_stop_task_says_more"
#: The one final refusal of the check before an opening, as the actuator knows it.
NOT_CURRENT = "water_ledger_decision_not_current"


def _digest(figures: dict[str, Any]) -> str:
    text = json.dumps(figures, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(f"{SCHEMA}\n{text}".encode()).hexdigest()


def _finite_nonnegative(value: Any) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _valid_figures(figures: Any) -> bool:
    if not isinstance(figures, dict) or set(figures) != {*EXACT_FIGURES, *DEPTH_FIGURES}:
        return False
    for name in ("tenant_id", "field_id", "ledger_date"):
        value = figures[name]
        if not isinstance(value, str) or not value or value != value.strip():
            return False
    try:
        if date.fromisoformat(figures["ledger_date"]).isoformat() != figures["ledger_date"]:
            return False
    except ValueError:
        return False
    if figures["applied_water_status"] not in (
        "recorded",
        "unrecorded",
        "volume_untracked",
        "inherited_unknown",
        "undeclared",
    ):
        return False
    for name in ("confidence", *DEPTH_FIGURES):
        value = figures[name]
        if value is not None and (
            not _finite_nonnegative(value) or (name == "confidence" and value > 1)
        ):
            return False
    return True


def ledger_version(
    *, tenant_id: str, field_id: str, ledger_date: str, applied_water_status: str, row: Any
) -> dict[str, Any]:
    """The version of ``row``. Neither its label nor when it was written is part of it.
    ``ValueError``: one of its figures is no finite number."""

    def number(name: str) -> float | None:
        value = row.get(name)
        if value is None:
            return None
        # The owner may read a PostgreSQL NUMERIC as Decimal, but text and boolean
        # are not observations. Check before rounding so invalid values do not become valid.
        if not isinstance(value, (int, float, Decimal)) or isinstance(value, bool):
            raise ValueError(f"invalid ledger figure: {name}")
        try:
            numeric = float(value)
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"invalid ledger figure: {name}") from exc
        if not _finite_nonnegative(numeric) or (name == "confidence" and numeric > 1):
            raise ValueError(f"invalid ledger figure: {name}")
        return round(numeric, 3)

    figures = {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "ledger_date": ledger_date,
        "applied_water_status": applied_water_status,
        "confidence": number("confidence"),
        **{name: number(name) for name in DEPTH_FIGURES},
    }
    if not _valid_figures(figures):
        raise ValueError("invalid ledger version figures")
    return {"schema": SCHEMA, "figures": figures, "digest": _digest(figures)}


def readable_version(value: Any) -> dict[str, Any] | None:
    """``value`` when its figures are meaningful and its digest is that of those figures."""
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        return None
    figures = value.get("figures")
    if not _valid_figures(figures):
        return None
    try:
        return value if value.get("digest") == _digest(figures) else None
    except (TypeError, ValueError):
        return None


# The ledger writer rounds the deficit to 0.01 mm, and the version rounds
# both depletion and RAW to 0.001 mm. An upwards discrepancy can therefore be
# at most 0.005 + 2 * 0.0005 mm. This is a precision contract, not extra water.
_OWNER_DEFICIT_ROUNDING_MM = Decimal("0.006")


def safe_ledger_depth(version: Any) -> float | None:
    """Conservative dose at version precision; None means no proven positive dose.

    Preserve the owner's two-decimal reported deficit, but never let its upward
    rounding increase the permitted amount. A larger discrepancy, an inflated
    value at a precision the ledger writer does not produce, or incomplete or
    impossible figures cannot authorize an opening.
    """
    version = readable_version(version)
    if version is None:
        return None
    figures = version["figures"]
    depletion, raw, taw, deficit = (
        figures["depletion_mm"],
        figures["raw_mm"],
        figures["taw_mm"],
        figures["deficit_mm"],
    )
    if (
        any(value is None for value in (depletion, raw, taw, deficit))
        or taw <= 0
        or raw > taw
        or depletion > taw
        or deficit <= 0
    ):
        return None
    physically_missing = round(max(depletion - raw, 0), 3)
    reported = round(deficit, 3)
    if physically_missing <= 0 or reported <= 0:
        return None
    if reported > physically_missing and (
        round(deficit, 2) != deficit
        or Decimal(str(reported)) - Decimal(str(physically_missing)) > _OWNER_DEFICIT_ROUNDING_MM
    ):
        return None
    return float(min(reported, physically_missing))


def plan_depth_refusal(version: Any, constraints: Any) -> str | None:
    """A ledger digest vouches for a balance, not an arbitrary plan amount.

    Like the decision owner's quantity guards and the reservation, use the tightest
    declared maximum. Require a positive finite bound on the plan itself, including
    for duration-only commands, and never permit more than the proven conservative
    deficit at version precision.
    """
    allowed_depth = safe_ledger_depth(version)
    if allowed_depth is None or not isinstance(constraints, dict):
        return PLAN_DEPTH_UNPROVEN
    limits = []
    for key in ("max_irrigation_mm", "max_amount_mm"):
        if key not in constraints:
            continue
        limit = constraints[key]
        if not _finite_nonnegative(limit) or limit <= 0:
            return PLAN_DEPTH_UNPROVEN
        limits.append(limit)
    if not limits:
        return PLAN_DEPTH_UNPROVEN
    return PLAN_DEPTH_EXCEEDS_DEFICIT if round(min(limits), 3) > allowed_depth else None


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
