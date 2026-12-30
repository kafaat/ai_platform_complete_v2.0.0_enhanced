"""One field observation per ODK/Kobo submission, before accepting it for projection."""

from __future__ import annotations

import json
import math
from typing import Any

_KEYS = frozenset(("observed_property", "value", "note", "observed_at", "severity", "lat", "lng"))
_COORDINATES = {"lat": 90, "lng": 180}


def _coordinate(key: str, value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"invalid_{key}")
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(f"invalid_{key}") from None
    if not math.isfinite(number) or abs(number) > _COORDINATES[key]:
        raise ValueError(f"invalid_{key}")
    return number


def normalize_observation(raw: dict[str, Any], *, grouped: bool) -> dict[str, Any]:
    """Recognize root keys and flattened Kobo groups. Never join independent readings."""
    try:
        json.dumps(raw, allow_nan=False)
    except ValueError:
        raise ValueError("invalid_json_number") from None
    out: dict[str, Any] = {}
    reading_groups: set[str] = set()
    for name, value in raw.items():
        group, _, key = name.rpartition("/") if grouped else ("", "", name)
        if key in ("fieldId", "field_id"):
            if not isinstance(value, str) or not value.strip():
                continue
            key, value = "field_id", value.strip()
        elif key not in _KEYS:
            continue
        if group and key in ("observed_property", "value"):
            reading_groups.add(group)
        if key in _COORDINATES:
            value = _coordinate(key, value)
        if (
            key in ("observed_property", "severity")
            and value is not None
            and not isinstance(value, str)
        ):
            raise ValueError(f"invalid_{key}")
        if key in out and json.dumps(value, sort_keys=True) != json.dumps(out[key], sort_keys=True):
            raise ValueError(f"ambiguous_{key}")
        out[key] = value
    if len(reading_groups) > 1:
        raise ValueError("ambiguous_reading_group")
    return out
