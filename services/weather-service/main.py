"""SAHOOL Weather Service entrypoint.

P2 decomposition shell: Open-Meteo access, cache fallback, operation-window logic,
and tile/wind-grid handlers live in ``weather_runtime.py``. This file owns only
FastAPI route registration and keeps the public contract unchanged.
"""

from __future__ import annotations

import weather_runtime as rt
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from shared.refused_request import refused_request

app = FastAPI(title="SAHOOL Weather Service", version="10.0")
app.add_exception_handler(RequestValidationError, refused_request)

# Compatibility re-exports: existing tests/operators monkeypatch these names on ``main``.
fetch_current = rt.fetch_current
fetch_forecast = rt.fetch_forecast
fetch_historical = rt.fetch_historical
fetch_tile_sample = rt.fetch_tile_sample
readiness_probe = rt.readiness_probe


app.get("/healthz")(rt.healthz)
app.get("/health")(rt.health)
app.get("/readyz")(rt.readyz)
app.get("/metrics")(rt.metrics)
app.get("/")(rt.root)
app.get("/contract")(rt.contract)
app.post("/v1/weather/raw/process")(rt.raw_weather_process)
app.get("/v1/weather/current")(rt.current_weather)
app.get("/v1/weather/forecast")(rt.forecast_weather)
app.get("/v1/weather/historical", responses=rt.HISTORICAL_RESPONSES)(rt.historical_weather)
app.get("/v1/weather/operation-window")(rt.operation_window)
app.get("/v1/weather/operation-plan")(rt.operation_plan)
app.get("/v1/weather/thermal-stress")(rt.thermal_stress)
app.get("/v1/weather/lodging-risk")(rt.lodging_risk)
app.get("/v1/weather/pollination-risk")(rt.pollination_risk)
app.get("/v1/weather/chill-accumulation")(rt.chill_accumulation)
app.post("/v1/weather/agro/et0")(rt.agro_et0)
app.post("/v1/weather/agro/et0/series")(rt.agro_et0_series)
app.post("/v1/weather/agro/etc/hourly")(rt.agro_hourly_etc)
app.post("/v1/weather/agro/gdd")(rt.agro_gdd)
app.post("/v1/weather/agro/vpd")(rt.agro_vpd)
app.post("/v1/weather/agro/canonical-state")(rt.agro_canonical_state)
app.post("/v1/weather/agro/state-report")(rt.agro_weather_state_report)
app.get("/v1/weather/tile-data/{z}/{x}/{y}")(rt.tile_data)
app.get("/v1/weather/operation-tile-data/{z}/{x}/{y}")(rt.operation_tile_data)
app.get("/v1/weather/tile-series/{z}/{x}/{y}")(rt.tile_series)
app.get("/v1/weather/wind-grid/{z}/{x}/{y}")(rt.wind_grid)
app.get("/v1/weather/cache-stats")(rt.tile_cache_stats)


# Runtime identity is read from a build-time generated, read-only image file.
# Mutable runtime environment values are deliberately not trusted.
@app.get("/runtime-identity", include_in_schema=True)
def runtime_evidence_identity():
    from shared.runtime_identity import http_build_identity as load_build_identity

    return load_build_identity("weather-service")
