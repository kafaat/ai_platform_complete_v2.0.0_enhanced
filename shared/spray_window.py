"""Shared spray evidence checks for the platform, weather service and minimal signal image."""

from __future__ import annotations

import math

from shared.weather_frame_timing import adjacent_spray_hours, weather_frame_stale

SPRAY_MIN_C = 5.0
SPRAY_MAX_C = 30.0


def missing_spray_inputs(*, wind, precip, temp, gust, humidity) -> list[str]:
    """Both weather schemas require observed gusts, not estimated sustained wind."""
    missing = []
    for name, value in (
        ("wind", wind),
        ("precip", precip),
        ("temp", temp),
        ("gust", gust),
        ("humidity", humidity),
    ):
        try:
            valid = (
                not isinstance(value, bool)
                and isinstance(value, (int, float))
                and math.isfinite(value)
                and (name == "temp" or value >= 0)
                and (name != "humidity" or value <= 100)
            )
        except OverflowError:
            valid = False
        if not valid:
            missing.append(name)
    return missing


# These producer vetoes survive even if a cached safety flag contradicts them.
SPRAY_UNCONFIRMED_FACTORS = frozenset({"frame_stale", "frame_time_unconfirmed"})
SPRAY_BLOCKING_FACTORS = SPRAY_UNCONFIRMED_FACTORS | frozenset(
    {
        "wind_speed_high",
        "wind_gust_high",
        "rain_present",
        "humidity_high",
        "temperature_outside_spray_window",
    }
)


def single_spray_item(plan: dict | None) -> dict | None:
    """Reject ambiguous plans consistently when signalling and saving spray tasks."""
    if not isinstance(plan, dict) or not isinstance(plan.get("operations"), list):
        return None
    items = [
        i for i in plan["operations"] if isinstance(i, dict) and i.get("operation") == "spraying"
    ]
    return items[0] if len(items) == 1 else None


def _valid_spray_code(value: object) -> bool:
    # Producers use lower-case codes. A padded or recased veto must not turn into a caution.
    return isinstance(value, str) and bool(value) and value == value.strip().lower()


def spray_blocking_reasons(decision: dict, *, require_safe: bool = True) -> list[str]:
    """Read the same vetoes for tasks and alerts, including malformed provider fields."""
    if not isinstance(decision, dict) or not decision:
        return ["no_operation_decision"]
    factors = decision.get("limiting_factors", [])
    score = decision.get("score")
    if (
        decision.get("operation", "spraying") != "spraying"
        or not isinstance(factors, list)
        or not all(_valid_spray_code(factor) for factor in factors)
        or ("suitability" in decision and not _valid_spray_code(decision["suitability"]))
        # Legacy summaries may omit the score. Never coerce booleans or strings into confidence.
        or ("score" in decision and (type(score) not in (int, float) or not 0 <= score <= 1))
        or decision.get("status", "ok") not in ("ok", "insufficient_data")
        or ("safe" in decision and type(decision["safe"]) is not bool)
    ):
        return ["invalid_spray_decision"]
    reasons = [f for f in factors if f in SPRAY_BLOCKING_FACTORS or f.startswith("missing_")]
    if decision.get("status") == "insufficient_data" or decision.get("suitability") in (
        "unsafe",
        "insufficient_data",
    ):
        reasons.append(decision.get("suitability") or decision["status"])
    if decision.get("safe") is False and not reasons:
        reasons.append("unsafe")
    if require_safe and "safe" not in decision and not reasons:
        reasons.append("unconfirmed_spray_decision")
    return list(dict.fromkeys(reasons))


def confirmed_spray_window(frames: list[dict], start: dict) -> bool:
    """A two-hour spray task requires a unique, fresh and safe pair at the proposed start."""
    if not isinstance(frames, list) or not isinstance(start, dict):
        return False
    offset = start.get("hour_offset")
    if type(offset) is not int or offset < 0:
        return False
    pair = []
    for hour in (offset, offset + 1):
        matches = [f for f in frames if isinstance(f, dict) and f.get("hour_offset") == hour]
        if len(matches) != 1:
            return False
        frame = matches[0]
        if weather_frame_stale(frame.get("cache_state"), frame.get("upstream_error")):
            return False
        if spray_blocking_reasons(frame.get("operation")):
            return False
        pair.append(frame)
    if pair[0] != start or not adjacent_spray_hours(*pair):
        return False
    # A separately decoded best frame must satisfy the same typed evidence contract.
    return start is pair[0] or (
        not spray_blocking_reasons(start.get("operation")) and adjacent_spray_hours(start, pair[1])
    )
