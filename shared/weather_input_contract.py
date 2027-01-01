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
            or resolution.get("requested_offset_hours") != offset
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
            not isinstance(decision, dict)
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
