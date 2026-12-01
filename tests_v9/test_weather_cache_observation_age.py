"""R-DX02: the weather automation cache must not reset the age of an old observation.

The defect this exists for (source audit 2026-11-30, measured on 435be0f6): a reading whose
valid time was 1 Nov, fetched on 30 Nov (696 h later), entered ``WeatherAutomation``'s cache
with ``fetched_at = now``. The cache then reported ``age_seconds = 0`` and ``is_stale = False``
while still carrying the 1 Nov ``timestamp``, and the payload dropped the owner's
``quality_status = degraded``. Composed with fresh imagery and soil, that age produced a
``valid`` / ``auto`` field state with no weather warning.

Age is now measured from the older of the fetch instant and the declared observation instant
(an offset-aware ``valid_time``/``timestamp``), and the quality declaration travels with the
payload. A fetch can only ever make a reading *older* in this cache, never fresher.

No database, network or provider: ``current_reading`` is patched at the module boundary and the
automation runs without a pool (memory only).
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services/sahool-platform"
pytestmark = pytest.mark.unit

if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def _view(timestamp: str | None, *, quality: str = "validated", valid_time=None) -> dict:
    view = {
        "temperature_c": 25.0,
        "humidity_pct": 45.0,
        "wind_speed_ms": 2.0,
        "precipitation_mm": 0.0,
        "cloud_cover_pct": 0.0,
        "weather_code": 0,
        "timestamp": timestamp,
        "quality_status": quality,
        "missing_fields": ["wind_direction_deg"] if quality == "degraded" else [],
        "limitations": ["synthetic"] if quality == "degraded" else [],
        "canonical_state_id": "synthetic-state",
    }
    if valid_time is not None:
        view["valid_time"] = valid_time
    return view


async def _refresh_with(monkeypatch, view: dict):
    from api import weather_automation as wa
    from api import weather_service_client as wc

    reading = wc.current_from_view(view)

    async def _current(lat, lon, **_kw):
        return reading

    monkeypatch.setattr(wc, "current_reading", _current)
    monkeypatch.setattr(wa.time, "time", lambda: NOW.timestamp())
    automation = wa.WeatherAutomation()
    automation.register_location(15.0, 44.0, "synthetic-field")
    result = await automation.refresh_all()
    assert result["refreshed"] == 1, result
    return automation.get_cached(15.0, 44.0)


def _field_state(weather_age_hours: float | None) -> dict:
    from api.field_operational_state import resolve_field_state
    from api.field_state_gateway import build_state_inputs

    inputs = build_state_inputs(
        last_image_date=NOW.date(),
        latest_soil_sampled_on=NOW.date(),
        weather_age_hours=weather_age_hours,
        today=NOW.date(),
    )
    return resolve_field_state("synthetic-field", **inputs).to_dict()


async def test_old_observation_is_stale_even_when_just_fetched(monkeypatch):
    """The audit witness: 696 h old at fetch time must read 696 h old, not 0."""
    cache = await _refresh_with(monkeypatch, _view("2026-11-01T12:00:00+00:00", quality="degraded"))

    assert cache.age_seconds == 696 * 3600, "age must count from the observation, not the fetch"
    assert cache.is_stale is True
    assert cache.fetch_age_seconds == 0.0
    assert cache.observation_age_seconds == 696 * 3600

    shown = cache.to_dict()
    assert shown["is_stale"] is True
    assert shown["observed_at"] == "2026-11-01T12:00:00+00:00"
    assert shown["quality_status"] == "degraded"
    assert shown["data"]["quality_status"] == "degraded"
    assert shown["data"]["missing_fields"] == ["wind_direction_deg"]
    assert shown["data"]["limitations"] == ["synthetic"]
    assert shown["data"]["timestamp"] == "2026-11-01T12:00:00+00:00"

    state = _field_state(cache.age_seconds / 3600)
    assert state["validity"] != "valid"
    assert state["execution_mode"] == "human_review"
    assert any(w["rule_id"] == "stale_weather" for w in state["freshness_warnings"])


async def test_fresh_observation_stays_fresh_and_auto(monkeypatch):
    """Positive control: a reading observed ten minutes ago keeps the valid/auto path."""
    observed = (NOW - timedelta(minutes=10)).isoformat()
    cache = await _refresh_with(monkeypatch, _view(observed))

    assert cache.age_seconds == 600
    assert cache.is_stale is False
    assert cache.to_dict()["quality_status"] == "validated"

    state = _field_state(cache.age_seconds / 3600)
    assert state["validity"] == "valid"
    assert state["execution_mode"] == "auto"
    assert state["freshness_warnings"] == []


async def test_offset_aware_valid_time_wins_over_a_naive_local_timestamp(monkeypatch):
    """Open-Meteo's ``current.time`` is local wall time without an offset (``timezone=auto``).

    Read as UTC it would be off by the zone offset; the explicit ``valid_time`` is used instead.
    """
    cache = await _refresh_with(
        monkeypatch,
        _view("2026-11-30T14:00", valid_time="2026-11-30T14:00:00+03:00"),
    )

    assert cache.to_dict()["observed_at"] == "2026-11-30T11:00:00+00:00"
    assert cache.observation_age_seconds == 3600
    assert cache.age_seconds == 3600


async def test_unknown_observation_instant_never_makes_a_reading_fresher(monkeypatch):
    """A naive timestamp with no ``valid_time`` has no knowable instant: fetch age governs."""
    cache = await _refresh_with(monkeypatch, _view("2026-11-01T12:00"))

    assert cache.to_dict()["observed_at"] is None
    assert cache.observation_age_seconds is None
    assert cache.age_seconds == cache.fetch_age_seconds == 0.0


async def test_future_observation_does_not_shorten_the_fetch_age(monkeypatch):
    from api import weather_automation as wa

    future = (NOW + timedelta(hours=5)).isoformat()
    cache = await _refresh_with(monkeypatch, _view(future))
    monkeypatch.setattr(wa.time, "time", lambda: NOW.timestamp() + 7200)

    assert cache.fetch_age_seconds == 7200
    assert cache.observation_age_seconds == -3 * 3600
    assert cache.age_seconds == 7200


def test_reloaded_cache_row_keeps_the_observation_age(monkeypatch):
    """``load_from_db`` rebuilds entries from the stored payload and ``fetched_at``."""
    from api import weather_automation as wa

    monkeypatch.setattr(wa.time, "time", lambda: NOW.timestamp())
    entry = wa.CachedWeather(
        15.0, 44.0, {"observed_at": "2026-11-29T12:00:00+00:00"}, NOW.timestamp() - 60
    )
    assert entry.fetch_age_seconds == 60
    assert entry.age_seconds == 24 * 3600
    assert entry.is_stale is True


def test_current_reading_carries_valid_time_and_limitations():
    from api.weather_service_client import current_from_view

    reading = current_from_view(
        _view("2026-11-30T14:00", quality="degraded", valid_time="2026-11-30T14:00:00+03:00")
    )
    assert reading.valid_time == "2026-11-30T14:00:00+03:00"
    assert reading.limitations == ("synthetic",)
    assert reading.quality_status == "degraded"


@pytest.mark.parametrize(
    "value", ["not-a-time", "0001-01-01T00:00:00+05:00", "2026-11-30T12:00", "", None, 17]
)
def test_unusable_observation_values_are_unknown_not_errors(value):
    from api.weather_automation import observed_at_utc

    assert observed_at_utc(value) is None
