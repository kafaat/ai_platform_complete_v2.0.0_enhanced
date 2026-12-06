"""The archive's reported model selection must match the request sent upstream.

Best Match is the existing provider behavior, including recent archive dates.
It must not be relabeled ERA5, or silently changed to a delayed reanalysis.
The provider transport is the only substituted boundary; normalization and the
canonical historical view run unchanged.
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import open_meteo  # noqa: E402
from canonical_weather_state import (  # noqa: E402
    build_canonical_weather_state,
    historical_view,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def archive_transport(monkeypatch):
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        day = request.url.params["start_date"]
        return httpx.Response(
            200,
            json={
                "latitude": 15.25,
                "longitude": 44.25,
                "elevation": 2300.0,
                "timezone": "Asia/Aden",
                "utc_offset_seconds": 10800,
                "daily": {
                    "time": [day],
                    "weather_code": [0],
                    "temperature_2m_max": [28.0],
                    "temperature_2m_min": [16.0],
                    "precipitation_sum": [0.0],
                    "et0_fao_evapotranspiration": [4.5],
                    "shortwave_radiation_sum": [20.0],
                    "wind_speed_10m_max": [18.0],
                },
            },
        )

    client_type = httpx.AsyncClient

    def client(**kwargs):
        return client_type(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setenv("OPEN_METEO_COMMERCIAL_MODE", "false")
    monkeypatch.delenv("OPEN_METEO_API_KEY", raising=False)
    monkeypatch.setattr(open_meteo, "ARCHIVE_URL", "https://archive-api.open-meteo.com/v1/archive")
    monkeypatch.setattr(open_meteo, "_BREAKER_OPEN_UNTIL", 0.0)
    monkeypatch.setattr(open_meteo, "_BREAKER_FAILURES", 0)
    monkeypatch.setattr(open_meteo, "_LAST_ERROR", None)
    monkeypatch.setattr(open_meteo, "_LAST_SUCCESS_S", None)
    monkeypatch.setattr(open_meteo.httpx, "AsyncClient", client)
    return requests


@pytest.mark.asyncio
@pytest.mark.parametrize("day", ["2001-01-01", "2026-12-06"])
async def test_archive_request_explicitly_preserves_best_match_for_all_dates(
    archive_transport, day
):
    result = await open_meteo.fetch_historical(15.0, 44.0, start_date=day, end_date=day)

    assert len(archive_transport) == 1
    request = archive_transport[0]
    assert request.url.params.get("models") == "best_match"
    assert request.url.params["start_date"] == request.url.params["end_date"] == day
    assert result["days"][0]["date"] == day
    assert result["days"][0]["solar_radiation_mj_m2"] == 20.0
    assert result["days"][0]["precipitation_mm"] == 0.0


@pytest.mark.asyncio
async def test_archive_canonical_view_reports_selected_blend_not_era5(archive_transport):
    series = await open_meteo.fetch_historical(
        15.0, 44.0, start_date="2026-01-01", end_date="2026-01-01"
    )
    state = build_canonical_weather_state(
        lat_deg=15.0,
        valid_time="2026-01-01",
        historical_series=series,
    )
    result = historical_view(state, requested_start="2026-01-01", requested_end="2026-01-01")

    assert result["model"] == "best_match"
    assert result["source"] == "open-meteo-archive"
    assert result["source_grid_location"] == {"lat": 15.25, "lon": 44.25}
    assert result["source_elevation_m"] == 2300.0
    assert result["days"][0]["temp_max_c"] == 28.0
