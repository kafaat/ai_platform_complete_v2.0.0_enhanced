"""R-SX01: the provider's grid cell, elevation, model and valid time survive normalisation.

The defect this exists for (source audit 2026-11-30, measured on 435be0f6): Open-Meteo answers
a request at (15, 44) with the forecast grid cell it actually used (``latitude``/``longitude``,
e.g. 15.125/44.125) and the elevation it processed at (``elevation``, e.g. 2400 m). Both
normalisers kept only the request coordinates in ``location``; the cell and elevation were
dropped from ``current`` and ``daily``, and ``current`` did not keep the model at all. And
``current.time`` is local wall time without an offset under ``timezone=auto``; the payload's
``utc_offset_seconds`` (the only thing that makes it an instant) was dropped too.

All additions are additive: ``location`` stays the requested point, ``time``/``timestamp`` stay
the provider's wall-clock string. No network: synthetic provider payloads only.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.fspath(_HERE))

from canonical_weather_state import (  # noqa: E402
    build_canonical_weather_state,
    current_view,
    forecast_view,
)


def _mod():
    spec = importlib.util.spec_from_file_location("open_meteo_sx01", _HERE / "open_meteo.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


om = _mod()

PROVIDER = {
    "latitude": 15.125,
    "longitude": 44.125,
    "elevation": 2400.0,
    "timezone": "Asia/Aden",
    "utc_offset_seconds": 10800,
    "current": {"temperature_2m": 25.0, "time": "2026-11-30T14:00"},
    "daily": {"time": ["2026-11-30"], "temperature_2m_max": [27.0]},
    "hourly": {"time": ["2026-11-30T14:00", "2026-11-30T15:00"], "temperature_2m": [25.0, 26.0]},
}
REQUESTED = {"lat": 15.0, "lon": 44.0}
CELL = {"lat": 15.125, "lon": 44.125}


def _assert_provenance(out: dict) -> None:
    assert out["location"] == REQUESTED, "location stays the requested point (back-compat)"
    assert out["requested_location"] == REQUESTED
    assert out["source_grid_location"] == CELL
    assert out["source_elevation_m"] == 2400.0
    assert out["utc_offset_seconds"] == 10800
    assert out["source_kind"] == "model_grid_cell"


def test_current_keeps_cell_elevation_model_and_valid_time():
    out = om.normalize_current(
        PROVIDER["current"], lat=15.0, lon=44.0, source_payload=PROVIDER, model="best_match"
    )
    _assert_provenance(out)
    assert out["model"] == "best_match"
    assert out["valid_time"] == "2026-11-30T14:00:00+03:00"
    assert out["time"] == out["timestamp"] == "2026-11-30T14:00", "wall time unchanged"


def test_daily_keeps_cell_and_elevation():
    out = om.normalize_daily(PROVIDER, lat=15.0, lon=44.0, source="open-meteo", model="best_match")
    _assert_provenance(out)
    assert out["model"] == "best_match"


def test_tile_samples_keep_the_cell_for_now_and_offsets():
    now = om.normalize_tile_sample(PROVIDER, lat=15.0, lon=44.0, time_key="now", model="icon")
    _assert_provenance(now)
    assert now["valid_time"] == "2026-11-30T14:00:00+03:00"
    later = om.normalize_tile_sample(PROVIDER, lat=15.0, lon=44.0, time_key="+1h", model="icon")
    _assert_provenance(later)
    assert later["time"] == "2026-11-30T15:00"
    assert later["valid_time"] == "2026-11-30T15:00:00+03:00"


def test_provenance_reaches_the_canonical_views():
    """``current_view``/``forecast_view`` are supersets of the normalised observation."""
    cur = om.normalize_current(
        PROVIDER["current"], lat=15.0, lon=44.0, source_payload=PROVIDER, model="best_match"
    )
    view = current_view(build_canonical_weather_state(lat_deg=15.0, current_observation=cur))
    _assert_provenance(view)
    assert view["model"] == "best_match"
    assert view["valid_time"] == "2026-11-30T14:00:00+03:00"

    daily = om.normalize_daily(PROVIDER, lat=15.0, lon=44.0, source="open-meteo", model="m")
    fview = forecast_view(build_canonical_weather_state(lat_deg=15.0, forecast_series=daily))
    _assert_provenance(fview)


def test_absent_provider_metadata_is_none_not_the_request():
    """No cell in the response ⇒ unknown, never back-filled with the requested point."""
    out = om.normalize_current({"temperature_2m": 25.0, "time": "2026-11-30T14:00"}, lat=15, lon=44)
    assert out["requested_location"] == {"lat": 15, "lon": 44}
    assert out["source_grid_location"] is None
    assert out["source_elevation_m"] is None
    assert out["utc_offset_seconds"] is None
    assert out["valid_time"] is None, "a wall-clock time without an offset names no instant"
    assert out["model"] is None


@pytest.mark.parametrize(
    "payload",
    [
        {"latitude": "x", "longitude": 44.1, "elevation": float("nan"), "utc_offset_seconds": True},
        {"latitude": 15.1, "elevation": "high", "utc_offset_seconds": 10**9},
    ],
)
def test_malformed_provider_metadata_is_unknown(payload):
    out = om.normalize_daily(
        {**payload, "daily": {"time": []}}, lat=15, lon=44, source="t", model="m"
    )
    assert out["source_grid_location"] is None
    assert out["source_elevation_m"] is None
    assert out["utc_offset_seconds"] is None
