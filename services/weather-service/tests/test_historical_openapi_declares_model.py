"""`/v1/weather/historical` declares its provenance fields in OpenAPI.

The archive response carries `model` (the provider model selection, `best_match`)
and `source`. Before this test the route had no response schema, so OpenAPI
described the 200 body as an untyped object and a client generated from it could
not see the provenance it is meant to read. The schema is documentation only: the
body the route returns must stay byte-for-byte what `historical_view` produces.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from canonical_weather_state import build_canonical_weather_state, historical_view  # noqa: E402
from open_meteo import normalize_daily  # noqa: E402

main = importlib.import_module("main")
rt = importlib.import_module("weather_runtime")

pytestmark = pytest.mark.unit

_ROUTE = "/v1/weather/historical"


def _archive_series(start: str, day_count: int) -> dict:
    days = [f"{start[:-2]}{int(start[-2:]) + i:02d}" for i in range(day_count)]
    payload = {
        "latitude": 15.25,
        "longitude": 44.25,
        "timezone": "Asia/Aden",
        "daily": {
            "time": days,
            "temperature_2m_max": [30.0] * day_count,
            "temperature_2m_min": [18.0] * day_count,
            "precipitation_sum": [0.0] * day_count,
            "et0_fao_evapotranspiration": [4.1] * day_count,
            "wind_speed_10m_max": [10.0] * day_count,
            "weather_code": [0] * day_count,
        },
    }
    return normalize_daily(
        payload, lat=15.0, lon=44.0, source="open-meteo-archive", model="best_match"
    )


def _resolve(schema: dict, spec: dict) -> dict:
    ref = schema.get("$ref")
    if not ref:
        return schema
    node: dict = spec
    for part in ref.lstrip("#/").split("/"):
        node = node[part]
    return node


def test_openapi_declares_model_and_source_for_the_historical_route():
    spec = main.app.openapi()
    content = spec["paths"][_ROUTE]["get"]["responses"]["200"]["content"]
    schema = _resolve(content["application/json"]["schema"], spec)

    properties = schema.get("properties") or {}
    assert "model" in properties, f"200 schema exposes {sorted(properties)}"
    assert "source" in properties
    assert "best_match" in properties["model"].get("description", "")


def test_the_current_response_validates_and_is_unchanged(monkeypatch):
    start, end = "2026-03-01", "2026-03-03"

    async def fake_historical(lat, lon, start_date, end_date):
        return _archive_series(start_date, 3)

    monkeypatch.setattr(main, "fetch_historical", fake_historical)
    response = TestClient(main.app).get(f"{_ROUTE}?lat=15&lon=44&start_date={start}&end_date={end}")
    assert response.status_code == 200
    body = response.json()

    validated = rt.HistoricalWeatherResponse.model_validate(body)
    assert validated.model == "best_match"
    assert validated.source == "open-meteo-archive"

    series = _archive_series(start, 3)
    state = build_canonical_weather_state(
        lat_deg=15.0, valid_time=series["range"]["start"], historical_series=series
    )
    expected = historical_view(state, requested_start=start, requested_end=end)
    # Ids derive from content, so an unchanged body is equal key-for-key and in order.
    assert list(body) == list(expected)
    assert body == expected
