"""Shared spray evidence checks for the platform, weather service and minimal signal image."""

from __future__ import annotations

import math
from datetime import datetime, timedelta

SPRAY_MIN_C = 5.0
SPRAY_MAX_C = 30.0


def weather_frame_stale(cache_state, upstream_error) -> bool:
    return bool(upstream_error) or str(cache_state) in {"stale_fallback", "stale", "unavailable"}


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


def _hour_stamp(value) -> datetime | None:
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def spray_frame_time(frame: dict) -> datetime | None:
    """Check the actual observation against its requested hour, including cached plans."""
    sample = frame.get("sample") or {}
    offset = frame.get("hour_offset")
    if not isinstance(sample, dict) or type(offset) is not int or offset < 0:
        return None
    observed = _hour_stamp(frame.get("weather_time", sample.get("time")))
    if observed is None or _hour_stamp(sample.get("time", frame.get("weather_time"))) != observed:
        return None
    if "time_resolution" in sample:
        resolution = sample["time_resolution"]
        if not isinstance(resolution, dict) or (
            resolution.get("policy") != ("current" if offset == 0 else "exact")
            or type(resolution.get("requested_offset_hours")) is not int
            or resolution.get("requested_offset_hours") != offset
            or isinstance(resolution.get("delta_hours"), bool)
            or resolution.get("delta_hours") != 0
            or _hour_stamp(resolution.get("target")) != observed
            or _hour_stamp(resolution.get("resolved")) != observed
        ):
            return None
    return observed


def adjacent_spray_hours(first: dict, second: dict) -> bool:
    """Provider offsets count from the start of the current hour, including at 12:15."""
    start = spray_frame_time(first)
    end = spray_frame_time(second)
    if start is None or end is None:
        return False
    try:
        return end - start.replace(minute=0, second=0, microsecond=0) == timedelta(hours=1)
    except TypeError:  # Mixed aware and naive timestamps cannot confirm an interval.
        return False


SPRAY_BLOCKING_FACTORS = frozenset(
    {
        "wind_speed_high",
        "wind_gust_high",
        "rain_present",
        "humidity_high",
        "temperature_outside_spray_window",
    }
)


def valid_spray_decision_shape(decision: object) -> bool:
    """Reject malformed evidence before iterating factors or comparing categories."""
    if not isinstance(decision, dict):
        return False
    factors = decision.get("limiting_factors", [])
    return (
        isinstance(factors, list)
        and all(isinstance(item, str) for item in factors)
        and all(isinstance(decision.get(key, ""), str) for key in ("suitability", "status"))
    )


def confirmed_spray_window(frames: list[dict], start: dict) -> bool:
    """A two-hour spray task requires a unique, fresh and safe pair at the proposed start."""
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
        decision = frame.get("operation") or {}
        if (
            not valid_spray_decision_shape(decision)
            or decision.get("safe") is not True
            or decision.get("status") == "insufficient_data"
            or decision.get("suitability") in {"unsafe", "insufficient_data"}
            or any(
                str(f) in SPRAY_BLOCKING_FACTORS or str(f).startswith("missing_")
                for f in decision.get("limiting_factors") or []
            )
        ):
            return False
        pair.append(frame)
    return pair[0] == start and adjacent_spray_hours(*pair)
