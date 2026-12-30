"""Check the weather recovery predicates on real, session-private PostgreSQL tables."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

FILE = Path(__file__).resolve().parents[1] / "services/sahool-platform/api/weather_automation.py"
SPEC = importlib.util.spec_from_file_location("_advisor_weather_recovery", FILE)
weather = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = weather
SPEC.loader.exec_module(weather)

FIRST = (15.30111, 44.20222)
MOVED = (15.30136, 44.20249)
OTHER_CELL = (15.30161, 44.20249)


@pytest.mark.unit
def test_shared_weather_serialization_exposes_only_the_cell_and_public_reading():
    raw = {
        "lat": FIRST[0],
        "lon": FIRST[1],
        "field_id": "private",
        "tenant_id": "secret",
        "temperature_c": 27,
    }
    shown = weather.CachedWeather(*FIRST, raw, time.time()).to_dict()
    assert (shown["lat"], shown["lon"]) == (15.301, 44.202)
    assert shown["data"] == {"temperature_c": 27}
    assert raw["field_id"] == "private"


async def exercise(dsn, per_field):
    import asyncpg

    worker = weather.WeatherAutomation()
    conn = await asyncpg.connect(dsn, timeout=5, command_timeout=10)
    try:
        async with conn.transaction():
            # Match v9 and v309 uniqueness without accessing any permanent relation.
            await conn.execute(
                "CREATE TEMP TABLE weather_automation_locations ("
                "location_key text, field_id text, lat float8, lon float8, registered_at timestamptz DEFAULT now(), "
                + ("UNIQUE(location_key, field_id)" if per_field else "UNIQUE(location_key)")
                + ") ON COMMIT DROP"
            )
            await conn.execute(
                "CREATE TEMP TABLE weather_automation_cache (location_key text PRIMARY KEY, "
                "data_json jsonb, fetched_at timestamptz) ON COMMIT DROP"
            )

            # Seed both historical schemas explicitly. The v343 registration
            # command is deliberately immune to temporary-table shadowing.
            async def seed(field_id, location):
                return (
                    await conn.execute(
                        "INSERT INTO pg_temp.weather_automation_locations "
                        "(location_key,field_id,lat,lon) VALUES ($1,$2,$3,$4) ON CONFLICT DO NOTHING",
                        worker._key_str(*location),
                        field_id,
                        *location,
                    )
                    == "INSERT 0 1"
                )

            assert await seed("a", FIRST)
            assert not await seed("a", MOVED)
            assert await worker.is_registered_cell(conn, "a", *MOVED)
            assert not await worker.is_registered_cell(conn, "a", *OTHER_CELL)
            assert not await worker.is_registered_cell(conn, "b", *MOVED)
            assert await seed("b", MOVED) is per_field
            started = await conn.fetchval("SELECT clock_timestamp()")
            payload = {"temperature_c": 28}
            await conn.execute(
                "INSERT INTO pg_temp.weather_automation_cache VALUES ($1, $2::jsonb, clock_timestamp())",
                worker._key_str(*MOVED),
                json.dumps(payload),
            )
            check = worker.has_persisted_cell
            assert await check(conn, "a", *MOVED, started, payload)
            assert not await check(conn, "a", *OTHER_CELL, started, payload)
            assert not await check(conn, "a", *MOVED, started, {"temperature_c": 29})
            assert not await check(conn, "a", *MOVED, started + timedelta(hours=1), payload)
            assert not await check(conn, "unregistered", *MOVED, started, payload)
            await conn.execute(
                "UPDATE pg_temp.weather_automation_locations SET registered_at=clock_timestamp() + interval '1 hour' "
                "WHERE field_id='a'"
            )
            assert not await check(conn, "a", *MOVED, started, payload)
            assert await check(conn, "b", *MOVED, started, payload) is per_field
            await conn.execute(
                "UPDATE pg_temp.weather_automation_locations SET registered_at=NULL, lat=$1 WHERE field_id='a'",
                OTHER_CELL[0],
            )
            assert not await worker.is_registered_cell(conn, "a", *MOVED)
            assert not await check(conn, "a", *MOVED, started, payload)
    finally:
        await conn.close()


@pytest.mark.integration
@pytest.mark.parametrize("per_field", [False, True])
def test_weather_recovery_after_movement_within_a_registered_cell(per_field):
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("TEST_DATABASE_URL is required for the PostgreSQL recovery test")
    asyncio.run(exercise(dsn, per_field))
