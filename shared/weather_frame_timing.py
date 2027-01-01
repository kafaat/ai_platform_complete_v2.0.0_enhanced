"""Time and freshness checks shared by the weather API and its stdlib-only signal code."""

from datetime import datetime, timedelta


def weather_frame_stale(cache_state, upstream_error) -> bool:
    return bool(upstream_error) or str(cache_state) in {"stale_fallback", "stale", "unavailable"}


def spray_time_confirmed(frame: dict) -> bool:
    """A nearest-hour estimate may describe the weather, but cannot confirm this hour."""
    sample = frame.get("sample")
    if not isinstance(sample, dict) or "time_resolution" not in sample:
        return True  # Legacy plans use offsets and, where available, weather_time.
    resolution = sample["time_resolution"]
    if not isinstance(resolution, dict):
        return False
    offset = resolution.get("requested_offset_hours")
    return (
        type(offset) is int
        and offset == frame.get("hour_offset", offset)
        and resolution.get("delta_hours") == 0
        and (
            resolution.get("policy") == "exact"
            or (resolution.get("policy") == "current" and offset == 0)
        )
    )


def consecutive_spray_hours(first: dict, second: dict) -> bool:
    """The provider floors current.time to the hour before applying the next offset."""

    def stamp(frame):
        sample = frame.get("sample")
        return frame.get("weather_time") or (
            sample.get("time") if isinstance(sample, dict) else None
        )

    left, right = stamp(first), stamp(second)
    if left is None and right is None:
        return True  # Offset-only plans.
    try:
        start = datetime.fromisoformat(left).replace(minute=0, second=0, microsecond=0)
        return datetime.fromisoformat(right) - start == timedelta(hours=1)
    except (TypeError, ValueError, OverflowError):
        return False
