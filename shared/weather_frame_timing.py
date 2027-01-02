"""Observation times and freshness shared by the weather API and the minimal signal image."""

from __future__ import annotations

import re
from datetime import datetime, timedelta


def weather_frame_stale(cache_state, upstream_error) -> bool:
    # Older summaries omit the cache state. When present, only the two successful
    # states emitted by _cached_sample confirm a current observation.
    return bool(upstream_error) or cache_state not in (None, "fresh", "refreshed")


# fromisoformat truncates sub-microsecond digits and normalizes offset minutes.
# Only discard precision when every discarded digit is zero.
_OBSERVATION = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:[.][0-9]{1,6}0*)?)?(?:Z|[+-][0-9]{2}:?[0-5][0-9])?"
)


def _hour_stamp(value) -> datetime | None:
    if not isinstance(value, str) or not _OBSERVATION.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def spray_frame_time(frame: dict) -> datetime | None:
    """Check the actual observation against its requested hour, including cached plans."""
    sample = frame.get("sample", {})
    offset = frame.get("hour_offset")
    if not isinstance(sample, dict) or type(offset) is not int or offset < 0:
        return None
    expected_policy = "current" if offset == 0 else "exact"
    if "time" in frame:
        key = frame["time"]
        # Tile keys can pad the hour (+03h). Require the same offset, without
        # falling back to "now" on a malformed key.
        if not (offset == 0 and key == "now"):
            match = re.fullmatch(r"\+([0-9]+)h", key) if isinstance(key, str) else None
            if not match or (match[1].lstrip("0") or "0") != str(offset):
                return None
            expected_policy = "exact"
    observed = _hour_stamp(frame.get("weather_time", sample.get("time")))
    if observed is None or _hour_stamp(sample.get("time", frame.get("weather_time"))) != observed:
        return None
    # Cached forecasts may lack an anchor, but exact hours always use the hour boundary.
    if expected_policy == "exact" and (observed.minute or observed.second or observed.microsecond):
        return None
    if "time_resolution" in sample:
        resolution = sample["time_resolution"]
        if not isinstance(resolution, dict) or (
            resolution.get("policy") != expected_policy
            or type(resolution.get("requested_offset_hours")) is not int
            or resolution.get("requested_offset_hours") != offset
            or isinstance(resolution.get("delta_hours"), bool)
            or resolution.get("delta_hours") != 0
            or _hour_stamp(resolution.get("target")) != observed
            or _hour_stamp(resolution.get("resolved")) != observed
        ):
            return None
        if "anchor" in resolution:
            anchor = _hour_stamp(resolution["anchor"])
            if anchor is None:
                return None
            # Current observations retain minutes. Forecast offsets use the hour boundary.
            if expected_policy == "exact":
                anchor = anchor.replace(minute=0, second=0, microsecond=0)
            try:
                if anchor + timedelta(hours=offset) != observed:
                    return None
            except OverflowError:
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
