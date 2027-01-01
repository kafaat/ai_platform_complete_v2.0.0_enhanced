"""Shared JSON-safe number contract for weather-service and BFF ET0 inputs.

No framework dependencies: direct callers receive a Pydantic ValidationError.
Strict field annotations still own bool/string/type checks; physical bounds and
ET0 selection remain the weather-service's responsibility.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Annotated

from pydantic import BaseModel, Field, ValidationError, model_validator

# Numeric JSON values only: real integer/float zero is accepted; bool and text
# are not observations. Bounds and scientific completeness remain owner policy.
Et0Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]

_WEATHER_FIELDS = frozenset(
    {
        "t_min_c",
        "t_max_c",
        "solar_rad_mj_m2",
        "rh_mean_pct",
        "wind_2m_ms",
        "t_mean_c",
        "lat_deg",
        "latitude_deg",
        "elevation_m",
        "day_of_year",
        "day_of_year_start",
        "daily_t_min",
        "daily_t_max",
        "daily_solar_rad_mj_m2",
        "daily_rh_mean_pct",
        "daily_wind_2m_ms",
    }
)

# One error for each of thousands of values would answer a small request with megabytes.
_MAX_ERRORS = 50


class Et0WeatherInput(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def reject_nonfinite_weather_values(cls, data):
        # Python's JSON decoder accepts NaN/Infinity. A standard validation
        # error retaining those float inputs cannot itself be serialized by
        # FastAPI, so reject with field locations and safe textual evidence.
        if isinstance(data, dict):
            errors = []
            for name, value in data.items():
                if name not in _WEATHER_FIELDS or name not in cls.model_fields:
                    continue
                daily = isinstance(value, list)
                for index, item in enumerate(value if daily else [value]):
                    where = (name, index) if daily else (name,)
                    if isinstance(item, (list, dict)):
                        # A measurement is never a container. Do not traverse or echo
                        # nested JSON (it can contain non-finite numbers at any depth).
                        kind = "list" if isinstance(item, list) else "object"
                        errors.append({"type": "float_type", "loc": where, "input": kind})
                    elif isinstance(item, float) and not math.isfinite(item):
                        errors.append({"type": "finite_number", "loc": where, "input": repr(item)})
                    if len(errors) == _MAX_ERRORS:
                        raise ValidationError.from_exception_data(cls.__name__, errors)
            if errors:
                raise ValidationError.from_exception_data(cls.__name__, errors)
        return data


SPRAY_MIN_C = 5.0
SPRAY_MAX_C = 30.0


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


def confirmed_spray_starts(frames: list[dict]) -> list[dict]:
    """Return starts backed by two distinct, consecutive, explicitly safe forecasts."""
    by_hour: dict[int, dict | None] = {}
    for frame in frames:
        hour = frame.get("hour_offset") if isinstance(frame, dict) else None
        if type(hour) is not int or hour < 0:
            continue
        decision = frame.get("operation")
        if (
            hour in by_hour
            or not isinstance(decision, dict)
            or decision.get("safe") is not True
            or decision.get("status") == "insufficient_data"
            or decision.get("suitability") in ("unsafe", "insufficient_data")
            or weather_frame_stale(frame.get("cache_state"), frame.get("upstream_error"))
            or not spray_time_confirmed(frame)
        ):
            by_hour[hour] = None
        else:
            by_hour[hour] = frame
    return [
        frame
        for hour, frame in by_hour.items()
        if frame
        and (following := by_hour.get(hour + 1))
        and consecutive_spray_hours(frame, following)
    ]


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
