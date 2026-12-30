"""Single registered v27 weather cell job, invoked by advisor_field_sync via docker exec.

Runs in isolation with the platform's own worker module and pool. A temporary
worker with no pool cannot discover or fetch other registered locations. Only
the shared public weather record is persisted. No private field data is cached.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from urllib.parse import urlsplit


async def refresh(worker, pool, field_id, lat, lon):
    if not await worker.is_registered_cell(pool, field_id, lat, lon):
        raise RuntimeError("registered_cell_required")

    # v343 preserves the instant of the actual fetch through persistence and replay.
    started = await pool.fetchval("SELECT clock_timestamp()")
    worker.register_location(lat, lon, field_id)
    result = await worker.refresh_all()
    observation = worker.get_cached(lat, lon)
    if (
        result.get("refreshed") != 1
        or not observation
        or observation.is_stale
        or not observation.observed_at
        or observation.observation_age_seconds < 0
        or observation.data.get("quality_status") != "validated"
        or not observation.data.get("canonical_state_id")
        or observation.data.get("source") != "weather-service"
        or "field_id" in observation.data
        or "tenant_id" in observation.data
    ):
        raise RuntimeError("no_validated_observation")

    # The worker logs but swallows a cache write failure. Only a matching,
    # post-registration DB readback confirms that the write is visible.
    if not await worker.is_registered_cell(pool, field_id, lat, lon):
        raise RuntimeError("registration_changed")
    worker.set_pool(pool)
    await worker._persist_cache(lat, lon, observation.data)
    confirmed = await worker.has_persisted_cell(pool, field_id, lat, lon, started, observation.data)
    if not confirmed or time.time() < observation.fetched_at:
        raise RuntimeError("persistence_unconfirmed")
    return {"found": True, **observation.to_dict()}


async def main():
    import asyncpg
    from api.weather_automation import WeatherAutomation

    data = json.load(sys.stdin)
    dsn = os.environ["JOBS_DATABASE_URL"]
    target = urlsplit(dsn)
    if (
        target.hostname != "sahool-postgres"
        or target.path != "/sahool"
        or target.username != "sahool_platform_jobs"
    ):
        raise RuntimeError("local_jobs_database_required")
    async with asyncpg.create_pool(
        dsn, min_size=1, max_size=1, command_timeout=10, statement_cache_size=0
    ) as pool:
        row = await refresh(WeatherAutomation(), pool, **data)
        print(json.dumps(row, allow_nan=False))


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), timeout=60))
