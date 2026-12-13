from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from api import irrigation_runtime_orchestrator as mod

D = "a" * 64
START = datetime(2026, 12, 12, 23, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("energy_subhour", "energy_window_hour_invalid"),
        ("energy_naive", "energy_window_hour_invalid"),
        ("energy_malformed_prefix", "energy_window_hour_invalid"),
        ("weather_duplicate", "native_hourly_etc_hour_duplicate"),
        ("weather_offset_duplicate", "native_hourly_etc_hour_duplicate"),
        ("weather_naive", "native_hourly_etc_hour_invalid"),
        ("weather_subhour", "native_hourly_etc_hour_invalid"),
        ("offset_equivalent", None),
        ("complete_midnight", None),
    ],
)
async def test_weather_energy_join_requires_exact_unique_source_hours(monkeypatch, case, reason):
    hours = [(START + timedelta(hours=i)).isoformat().replace("+00:00", "Z") for i in range(3)]
    weather = {
        "status": "verified",
        "quality_status": "provider_native",
        "content_digest": D,
        "hours": [
            {
                "hour": hour,
                "et0_mm": 0.25,
                "kc": 1.0,
                "etc_mm": 0.25,
                "effective_rain_mm": 0.0,
                "net_crop_demand_mm": 0.25,
                "content_digest": D,
            }
            for hour in hours
        ],
    }
    windows = [
        {
            "hour": hour,
            "operational": i != 1,
            "maximum_available_power_kw": 80.0,
            "maximum_starting_kva": 100.0,
            "permitted_load_ids": ["pump"] if i != 1 else [],
        }
        for i, hour in enumerate(hours)
    ]
    offset = timezone(timedelta(hours=3))
    if case == "energy_subhour":
        windows[0]["hour"] = (START + timedelta(minutes=30)).isoformat()
    elif case == "energy_naive":
        windows[0]["hour"] = START.replace(tzinfo=None).isoformat()
    elif case == "energy_malformed_prefix":
        windows.insert(0, {**windows[0], "hour": "invalid"})
    elif case in ("weather_duplicate", "weather_offset_duplicate"):
        duplicate = {**weather["hours"][0], "etc_mm": 9.0, "content_digest": "b" * 64}
        if case == "weather_offset_duplicate":
            duplicate["hour"] = START.astimezone(offset).isoformat()
        weather["hours"].append(duplicate)
    elif case == "weather_naive":
        weather["hours"][0]["hour"] = START.replace(tzinfo=None).isoformat()
    elif case == "weather_subhour":
        weather["hours"][0]["hour"] = (START + timedelta(minutes=30)).isoformat()
    elif case == "offset_equivalent":
        weather["hours"][0]["hour"] = START.astimezone(offset).isoformat()
        windows[1]["hour"] = (START + timedelta(hours=1)).astimezone(offset).isoformat()

    fetch = AsyncMock(return_value=weather)
    monkeypatch.setattr(mod, "get_hourly_etc_product", fetch)
    joined, product = await mod._hourly_forecast(
        tenant_id="synthetic-tenant-a",
        field_id="pivot-a-50ha",
        water_state={
            "forecast": [{"date": "2026-12-12", "kc": 1.0}, {"date": "2026-12-13", "kc": 1.0}],
            "evidence": {"location": {"lat": 15.0, "lon": 44.0}},
        },
        capability={"hourly_operating_windows": windows},
        horizon_hours=3,
        conn=None,
    )
    assert fetch.await_args.kwargs["tenant_id"] == "synthetic-tenant-a"
    if reason:
        assert joined == []
        assert product["status"] == "blocked"
        assert product["reason"] == reason
        assert product["content_digest"] == D
    else:
        assert [row["hour"] for row in joined] == hours
        assert joined[1]["etc_mm"] == 0.25
        assert joined[1]["maximum_available_power_kw"] == 0.0
        assert joined[1]["permitted_load_ids"] == []
        assert product == weather
