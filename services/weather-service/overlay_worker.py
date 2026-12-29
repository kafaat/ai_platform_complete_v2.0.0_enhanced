"""Poll explicitly assigned fields. Report stale or incomplete forecasts without fabricating values."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import asyncpg
from overlay_writer import project

import shared  # noqa: F401  mask process secrets before the worker connects or logs

STATUS = Path("/tmp/weather-overlay-status.json")
LOG = logging.getLogger("weather-overlay")


def assignments(raw: str) -> list[tuple[UUID, str, str]]:
    rows = json.loads(raw)
    if not isinstance(rows, list) or not 1 <= len(rows) <= 500:
        raise ValueError("WEATHER_OVERLAY_PLAN must contain 1 to 500 field assignments")
    plan = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"tenant", "field", "source"}:
            raise ValueError("each assignment needs tenant, field and source")
        if not all(
            isinstance(s, str) and 1 <= len(s) <= 128 and s.strip() == s for s in row.values()
        ):
            raise ValueError("invalid assignment value")
        key = (UUID(row["tenant"]), row["field"])
        if key in plan or len(row["field"]) > 50 or not key[0].int:
            raise ValueError("duplicate or invalid field assignment")
        plan[key] = row["source"]
    return [(t, f, src) for (t, f), src in plan.items()]


async def cycle(conn, plan):
    # Use the database clock. Never feed a previous issue into a new validity window.
    issued = await conn.fetchval(
        "SELECT date_trunc('hour', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
    )
    result = {
        "issued": issued.isoformat(),
        "inserted": 0,
        "replaced": 0,
        "already_recorded": 0,
        "failed": 0,
    }
    for index, (tenant, field, source) in enumerate(plan):
        try:
            outcome = await project(conn, tenant, field, source, issued)
        except (ValueError, asyncpg.PostgresError, TimeoutError) as exc:
            result["failed"] += 1
            LOG.warning("assignment %d failed (%s)", index, type(exc).__name__)
        else:
            result[outcome] += 1
    return result


def healthy(state: dict, now: float, interval: int) -> bool:
    # A recent heartbeat can belong to the previous hour, even with no failures.
    current = datetime.fromtimestamp(now, UTC).replace(minute=0, second=0, microsecond=0)
    return (
        isinstance(state, dict)
        and state.get("issued") == current.isoformat()
        and all(
            type(state.get(k)) is int and state[k] >= 0
            for k in ("failed", "inserted", "replaced", "already_recorded")
        )
        and type(state.get("completed")) in (float, int)
        and current.timestamp() <= state["completed"]
        and state["failed"] == 0
        and 0 <= now - state["completed"] <= 2 * interval + 30
        and state["inserted"] + state["replaced"] + state["already_recorded"] > 0
    )


async def serve(run_once: bool, interval: int):
    plan = assignments(os.environ["WEATHER_OVERLAY_PLAN"])
    url = os.environ["WEATHER_OVERLAY_DATABASE_URL"]
    if not url.strip():
        raise ValueError("restricted WEATHER_OVERLAY_DATABASE_URL required")
    STATUS.unlink(missing_ok=True)
    while True:
        conn = await asyncpg.connect(url, timeout=10, command_timeout=30, ssl="verify-full")
        try:
            if await conn.fetchval("""SELECT EXISTS(SELECT FROM pg_roles
                     WHERE pg_has_role(current_user,oid,'MEMBER') AND (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication OR rolname <> 'sahool_weather_overlay'))"""):
                raise RuntimeError("weather projection requires a restricted role")
            result = await cycle(conn, plan)
        finally:
            await conn.close()
        result["completed"] = time.time()
        content = json.dumps(result)
        staging = STATUS.with_suffix(".pending")
        staging.write_text(content)
        staging.replace(STATUS)
        print(content, flush=True)
        if run_once:
            return int(not healthy(result, time.time(), interval))
        await asyncio.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--health", action="store_true")
    args = parser.parse_args()
    interval = int(os.getenv("WEATHER_OVERLAY_INTERVAL_SEC", "300"))
    if not 10 <= interval <= 1800:
        raise SystemExit("interval must be between 10 and 1800 seconds")
    if args.health:
        try:
            return int(not healthy(json.loads(STATUS.read_text()), time.time(), interval))
        except (OSError, ValueError, KeyError, TypeError):
            return 1
    return asyncio.run(serve(args.once, interval))


if __name__ == "__main__":
    raise SystemExit(main())
