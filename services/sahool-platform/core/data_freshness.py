"""Shared time policies for field evidence. No HTTP or storage dependencies."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if hasattr(value, "isoformat"):
        value = value.isoformat()
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def _freshness_score(items: list[dict[str, Any]], date_keys: tuple[str, ...]) -> float | None:
    latest: datetime | None = None
    for item in items:
        for key in date_keys:
            dt = _parse_dt(item.get(key))
            if dt and (latest is None or dt > latest):
                latest = dt
    if latest is None:
        return None
    age_days = max(0.0, (datetime.now(UTC) - latest.astimezone(UTC)).total_seconds() / 86400.0)
    if age_days <= 7:
        return 1.0
    if age_days >= 730:
        return 0.0
    return round(max(0.0, 1.0 - (age_days / 730.0)), 3)


DEFAULT_MAX_NDVI_AGE_DAYS = 14.0


def current_ndvi(
    mean: float | None, observed_on: date | None, today: date | None = None
) -> float | None:
    """The stored mean while it still speaks for the crop of today, else ``None``: an undated one
    does not, nor one dated ahead (a day of clock difference apart). The age limit is that of the
    stress alert (``platform_runtime._CURRENT_NDVI``). Images are dated in UTC, and so is today."""
    if mean is None or observed_on is None:
        return None
    age = ((today or datetime.now(UTC).date()) - observed_on).days
    return mean if -1 <= age <= DEFAULT_MAX_NDVI_AGE_DAYS else None
