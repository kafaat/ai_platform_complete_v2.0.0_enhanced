"""Weather request stack and calculations with in-memory Open-Meteo transport only."""

from datetime import date, timedelta
from unittest.mock import patch

import httpx


def provider(request):
    args = request.url.params
    start = date.fromisoformat(args.get("start_date", "2026-07-14"))
    n = int(args.get("forecast_days", 3))
    if "end_date" in args:
        n = (date.fromisoformat(args["end_date"]) - start).days + 1
    if not 1 <= n <= 366:
        return httpx.Response(400, json={"reason": "lab supports 1 to 366 days"})
    dates = [str(start + timedelta(days=i)) for i in range(n)]
    data = {
        "timezone": "UTC",
        "utc_offset_seconds": 0,
        "elevation": 1400,
        "latitude": float(args["latitude"]),
        "longitude": float(args["longitude"]),
    }
    values = {
        "temperature_2m": 24.0,
        "temperature_2m_min": 17.0,
        "temperature_2m_max": 29.0,
        "is_day": 1,
        "relative_humidity_2m": 62.0,
        "relative_humidity_2m_mean": 62.0,
        "surface_pressure": 900.0,
        "precipitation": 0.0,
        "et0_fao_evapotranspiration": 0.2,
        "wind_speed_10m": 2.5,
        "shortwave_radiation_sum": 17.0,
        "weather_code": 0,
    }
    for name in ("current", "daily", "hourly"):
        if name not in args:
            continue
        times = (
            dates
            if name == "daily"
            else [f"{d}T{hour:02d}:00" for d in dates for hour in range(24)]
        )
        if name == "hourly" and "forecast_hours" in args:
            times = times[: int(args["forecast_hours"])]
        obj = {"time": times}
        for field in args[name].split(","):
            obj[field] = [values.get(field, 1.0)] * len(times)
            if field in ("sunrise", "sunset"):
                obj[field] = [d + ("T06:00" if field == "sunrise" else "T18:00") for d in dates]
        data[name] = {k: v[0] for k, v in obj.items()} if name == "current" else obj
    return httpx.Response(200, json=data)


def synthetic_transport():
    """Replace only the outgoing httpx transport, leaving ASGI or TCP ingress intact."""

    async def mock_send(client, request, **kwargs):
        target = request.url
        allowed = {
            ("api.open-meteo.com", "/v1/forecast"),
            ("archive-api.open-meteo.com", "/v1/archive"),
        }
        if request.method != "GET" or (target.host, target.path) not in allowed:
            raise httpx.ConnectError("non-weather request blocked by lab", request=request)
        response = provider(request)
        response.request = request
        return response

    return patch.object(httpx.AsyncHTTPTransport, "handle_async_request", mock_send)


async def weather(lab):
    coords = {"lat": 15.0, "lon": 44.0}
    full = {
        "t_max_c": 34.0,
        "t_min_c": 18.0,
        "rh_mean_pct": 45.0,
        "wind_2m_ms": 2.0,
        "solar_rad_mj_m2": 22.0,
        "lat_deg": 15.5,
        "elevation_m": 2000,
        "day_of_year": 100,
    }
    days = {
        "daily_t_min": [16.0, 18.0],
        "daily_t_max": [30.0, 32.0],
        "daily_dates": ["2026-07-14", "2026-07-15"],
    }
    state = {
        **full,
        "gdd_daily_t_min": days["daily_t_min"],
        "gdd_daily_t_max": days["daily_t_max"],
        "gdd_base_c": 10,
    }
    bodies = {
        "agro_et0": full,
        "agro_et0_series": {**days, "lat_deg": 15.5, "day_of_year_start": 195},
        "agro_gdd": {**days, "base_c": 10},
        "agro_vpd": {k: full[k] for k in ("t_max_c", "t_min_c", "rh_mean_pct")},
        "agro_canonical_state": state,
        "agro_weather_state_report": state,
        "agro_hourly_etc": {
            **coords,
            "horizon_hours": 3,
            "daily_kc_by_date": {"2026-07-14": 0.8},
            "daily_runoff_mm_by_date": {"2026-07-14": 0.2},
        },
        "raw_weather_process": coords,
    }

    with synthetic_transport():
        for name, row in lab.rows.items():
            if name == "runtime_evidence_identity":
                from shared.runtime_identity import BUILD_METADATA_PATH

                if BUILD_METADATA_PATH.is_file():
                    await lab.request(name, note="image metadata present")
                else:
                    missing = await lab.request(
                        name,
                        note="source checkout lacks immutable image metadata",
                        expected=503,
                        kind="dependency",
                    )
                    assert missing.headers["cache-control"] == "no-store"
                    assert missing.json()["detail"] == "immutable_build_identity_unavailable"
                continue
            params = {}
            if (
                row["path"].startswith("/v1/weather/")
                and row["method"] == "GET"
                and "{" not in row["path"]
                and name != "tile_cache_stats"
            ):
                params.update(coords)
                if name in {"historical_weather", "chill_accumulation"}:
                    params.update(start_date="2026-01-01", end_date="2026-01-03")
            result = await lab.request(
                name,
                path={"z": 5, "x": 19, "y": 14},
                json=bodies.get(name),
                params=params,
                note="local calculations, synthetic Open-Meteo transport",
            )
            if name != "metrics":
                assert result.json()
                if name == "readyz":
                    assert result.json()["status"] == "ready", result.json()
                if name == "agro_gdd":
                    assert result.json()["daily_gdd"] == [13, 15]
                if name == "agro_et0":
                    assert result.json()["method"] == "fao56_penman_monteith"
                if name == "agro_et0_series":
                    assert result.json()["methods"] == ["hargreaves_fallback"] * 2
                if name == "agro_hourly_etc":
                    assert result.json()["status"] == "verified"
                if name == "agro_canonical_state":
                    state_id = result.json()["state_id"]
                if name == "agro_weather_state_report":
                    assert result.json()["state_id"] == state_id
        assert (
            await lab.client.get("/v1/weather/current", params={"lat": 92, "lon": 44})
        ).status_code == 422
