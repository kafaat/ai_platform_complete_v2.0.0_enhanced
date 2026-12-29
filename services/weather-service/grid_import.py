"""Import one complete approved hourly control forecast from UTF-8 JSON on stdin."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sys
from datetime import UTC, datetime, timedelta

import asyncpg

MAX_BYTES = 8 * 1024 * 1024
MAX_CELLS = 1000
OBSERVATIONS = (
    "temperature_2m_c",
    "humidity_percent",
    "wind_speed_10m_ms",
    "precipitation_mm",
    "precipitation_probability",
    "et0_mm",
    "delta_t_c",
)
INSERT = """
INSERT INTO public.weather_forecasts
    (source,forecast_reference_time,grid_id,time,temperature_2m_c,humidity_percent,
     wind_speed_10m_ms,precipitation_mm,precipitation_probability,et0_mm,delta_t_c,ensemble_member)
VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,0)
ON CONFLICT (time,grid_id,forecast_reference_time,ensemble_member) DO NOTHING
"""
RECORDED = """
SELECT grid_id,time,temperature_2m_c,humidity_percent,wind_speed_10m_ms,precipitation_mm,
       precipitation_probability,et0_mm,delta_t_c
FROM public.weather_forecasts
WHERE source=$1 AND forecast_reference_time=$2 AND ensemble_member=0
ORDER BY grid_id COLLATE "C",time LIMIT $3
"""


def unique_keys(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate JSON key")
    return values


def exact_keys(item, keys):
    if not isinstance(item, dict) or set(item) != set(keys):
        raise ValueError("unexpected or missing forecast fields")


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("expected a finite number")
    return float(value)


def parse_feed(raw: bytes, source: str):
    if len(raw) > MAX_BYTES:
        raise ValueError("forecast exceeds size limit")
    feed = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys)
    exact_keys(feed, ("source", "issued", "cells"))
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", source) or feed["source"] != source:
        raise ValueError("unapproved grid source")
    if not isinstance(feed["issued"], str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:00:00Z", feed["issued"]
    ):
        raise ValueError("expected UTC issue hour")
    issued = datetime.fromisoformat(feed["issued"])
    cells = feed["cells"]
    if not isinstance(cells, list) or not 1 <= len(cells) <= MAX_CELLS:
        raise ValueError("invalid number of cells")
    locations = {}
    records = []
    for cell in cells:
        exact_keys(cell, ("grid_id", "lat", "lon", "hours"))
        key = cell["grid_id"]
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", key)
            or key in locations
        ):
            raise ValueError("invalid or duplicate grid ID")
        lat, lon = number(cell["lat"]), number(cell["lon"])
        if not -90 <= lat <= 90 or not -180 <= lon <= 180:
            raise ValueError("invalid coordinates")
        locations[key] = (lat, lon)
        if not isinstance(cell["hours"], list) or len(cell["hours"]) != 24:
            raise ValueError("expected 24 hours per cell")
        for i, row in enumerate(cell["hours"]):
            exact_keys(row, ("time", *OBSERVATIONS))
            when = issued + timedelta(hours=i)
            if row["time"] != when.strftime("%Y-%m-%dT%H:00:00Z"):
                raise ValueError("expected consecutive UTC hours starting at issue")
            values = tuple(number(row[k]) for k in OBSERVATIONS)
            temp, humidity, wind, rain, probability, et0, delta = values
            if not (
                -100 <= temp <= 70
                and 0 <= humidity <= 100
                and 0 <= wind <= 150
                and 0 <= rain <= 1000
                and 0 <= probability <= 100
                and 0 <= et0 <= 100
                and -100 <= delta <= 100
            ):
                raise ValueError("observation outside supported range")
            records.append((key, when, *values))
    if len(set(locations.values())) != len(locations):
        raise ValueError("duplicate grid location")
    return issued, locations, sorted(records)


def verify_finish(issued: datetime, finished: datetime) -> None:
    if not issued <= finished < issued + timedelta(hours=1):
        raise ValueError("forecast hour expired during import")


async def ingest(conn, source, batch):
    issued, locations, records = batch
    async with conn.transaction():
        await conn.execute("SET LOCAL search_path = pg_catalog,public")
        if not await conn.fetchval("""
            SELECT current_user='sahool_weather_grid' AND session_user=current_user
               AND NOT (rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole OR rolreplication)
               AND NOT EXISTS(SELECT FROM pg_auth_members WHERE member=r.oid)
               AND NOT has_table_privilege(current_user,'public.weather_grid','INSERT,UPDATE,DELETE')
               AND NOT has_table_privilege(current_user,'public.weather_forecasts','UPDATE,DELETE,TRUNCATE')
               AND NOT has_table_privilege(current_user,'public.weather_signals','SELECT,INSERT,UPDATE,DELETE')
            FROM pg_roles r WHERE rolname=current_user
        """):
            raise ValueError("restricted grid login required")
        # A source is registered atomically by an operator. Serialise duplicate submissions.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", "grid:" + source)
        now = await conn.fetchval("SELECT clock_timestamp()")
        if issued != now.astimezone(UTC).replace(minute=0, second=0, microsecond=0):
            raise ValueError("stale or future issue")
        grid = await conn.fetch(
            """
            SELECT grid_id,lat,lon,ST_Y(geom)=lat AND ST_X(geom)=lon
              AND resolution_deg>0 AND resolution_deg<=180 AS consistent
            FROM public.weather_grid WHERE source=$1 LIMIT $2
        """,
            source,
            MAX_CELLS + 1,
        )
        if any(r["consistent"] is not True for r in grid) or locations != {
            r["grid_id"]: (r["lat"], r["lon"]) for r in grid
        }:
            raise ValueError("feed does not match the complete registered grid")

        async def existing():
            rows = await conn.fetch(RECORDED, source, issued, len(records) + 1)
            return [tuple(row) for row in rows]

        stored = await existing()
        if stored != records:
            await conn.executemany(INSERT, [(source, issued, *row) for row in records])
            if await existing() != records:
                raise ValueError("conflicting forecast for this issue")
        finished = await conn.fetchval("SELECT clock_timestamp()")
        verify_finish(issued, finished)
        return len(records) - len(stored)


async def run():
    source = os.environ["WEATHER_GRID_SOURCE"]
    batch = parse_feed(sys.stdin.buffer.read(MAX_BYTES + 1), source)
    url = os.environ["WEATHER_GRID_DATABASE_URL"]
    if not url.strip():
        raise ValueError("grid connection required")
    conn = await asyncpg.connect(url, ssl="verify-full", timeout=10, command_timeout=60)
    try:
        inserted = await ingest(conn, source, batch)
    finally:
        await conn.close(timeout=5)
    return {
        "issued": batch[0].isoformat(),
        "cells": len(batch[1]),
        "observations": len(batch[2]),
        "inserted": inserted,
    }


if __name__ == "__main__":
    try:
        print(json.dumps(asyncio.run(run())))
    except (
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        RecursionError,
        asyncpg.PostgresError,
        asyncpg.InterfaceError,
        OSError,
    ) as error:
        # Never include connection parameters, database rows or provider data.
        sys.exit(f"grid import rejected ({type(error).__name__})")
