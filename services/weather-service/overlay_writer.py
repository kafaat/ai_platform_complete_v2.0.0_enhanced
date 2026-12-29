"""Project one complete control-member grid forecast into a tenant's field.

Run from the repository with PYTHONPATH=services/sahool-platform:. and asyncpg.
The ingestion scheduler supplies an approved source, field and forecast issue time.
No live provider calls, extrapolation outside the polygon, or synthetic fallback.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID

import asyncpg
from core.weather_overlay_pipeline import build_overlay_record

# Preserve missing cells and hours. Selecting only rows with observations would hide holes.
GRID = """
WITH cells AS (
 SELECT g.grid_id, g.geom, f.geometry_version
 FROM fields f JOIN weather_grid g ON ST_Covers(f.geom, g.geom)
 WHERE f.tenant_id=$1 AND f.field_id=$2 AND g.source=$3
   AND ST_Dimension(f.geom)=2 AND ST_IsValid(f.geom)
)
SELECT g.grid_id AS cell_key, ST_AsEWKB(g.geom) AS location, h.hour, g.geometry_version,
       w.temperature_2m_c AS temp_avg, w.humidity_percent AS humidity,
       w.wind_speed_10m_ms AS wind_speed, w.precipitation_mm AS precip_sum,
       w.precipitation_probability AS precip_prob, w.et0_mm AS et0, w.delta_t_c AS delta_t
FROM cells g CROSS JOIN generate_series(0,23) AS h(hour)
LEFT JOIN weather_forecasts w ON w.grid_id=g.grid_id AND w.source=$3
 AND w.forecast_reference_time=$4 AND w.ensemble_member=0
 AND w.time=$4::timestamptz + h.hour * interval '1 hour'
ORDER BY g.grid_id, h.hour
"""
WRITE = """
INSERT INTO field_weather_overlay (
 tenant_id, field_id, time, forecast_source, temperature_min_c, temperature_max_c,
 temperature_avg_c, humidity_avg_percent, wind_speed_avg_ms, precipitation_sum_mm,
 precipitation_probability, et0_sum_mm, delta_t_avg_c, spray_suitability_score,
 disease_risk_score, heat_stress_hours, frost_risk_hours, trafficability_score,
 grid_cells_count, hours_evaluated, frost_evaluable_hours, heat_evaluable_hours, field_geometry_version)
VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23)
-- A row of another boundary describes another area, and its frost warning ends with it: compute
-- this issue again for the boundary the field has now. project() rolls back when that has moved on.
ON CONFLICT (tenant_id,field_id,time) DO UPDATE SET
 (temperature_min_c, temperature_max_c, temperature_avg_c, humidity_avg_percent,
  wind_speed_avg_ms, precipitation_sum_mm, precipitation_probability, et0_sum_mm,
  delta_t_avg_c, spray_suitability_score, disease_risk_score, heat_stress_hours,
  frost_risk_hours, trafficability_score, grid_cells_count, hours_evaluated,
  frost_evaluable_hours, heat_evaluable_hours, field_geometry_version)
 = ROW (EXCLUDED.temperature_min_c, EXCLUDED.temperature_max_c, EXCLUDED.temperature_avg_c,
  EXCLUDED.humidity_avg_percent, EXCLUDED.wind_speed_avg_ms, EXCLUDED.precipitation_sum_mm,
  EXCLUDED.precipitation_probability, EXCLUDED.et0_sum_mm, EXCLUDED.delta_t_avg_c,
  EXCLUDED.spray_suitability_score, EXCLUDED.disease_risk_score, EXCLUDED.heat_stress_hours,
  EXCLUDED.frost_risk_hours, EXCLUDED.trafficability_score, EXCLUDED.grid_cells_count,
  EXCLUDED.hours_evaluated, EXCLUDED.frost_evaluable_hours, EXCLUDED.heat_evaluable_hours,
  EXCLUDED.field_geometry_version)
WHERE field_weather_overlay.forecast_source = EXCLUDED.forecast_source
  AND field_weather_overlay.field_geometry_version IS DISTINCT FROM EXCLUDED.field_geometry_version
RETURNING CASE WHEN xmax = 0 THEN 'inserted' ELSE 'replaced' END
"""


def aggregate(tenant: UUID, field: str, data: list) -> dict:
    if not data:
        raise ValueError("no eligible grid cells for field and tenant")
    seen = set()
    locations = {}
    rows = []
    for item in data:
        row = dict(item)
        key = (row["location"], row["hour"])
        if key in seen or type(row["hour"]) is not int or not 0 <= row["hour"] < 24:
            raise ValueError("duplicate cell or invalid forecast hour")
        seen.add(key)
        locations.setdefault(row["location"], row["cell_key"])
        if locations[row["location"]] != row["cell_key"]:
            raise ValueError("inconsistent grid identifiers")
        for name in (
            "temp_avg",
            "humidity",
            "wind_speed",
            "precip_sum",
            "precip_prob",
            "et0",
            "delta_t",
        ):
            x = row[name]
            if type(x) not in (int, float) or not math.isfinite(x):
                raise ValueError("missing or invalid observation: " + name)
        if not (
            0 <= row["humidity"] <= 100
            and 0 <= row["precip_prob"] <= 100
            and row["wind_speed"] >= 0
            and row["precip_sum"] >= 0
            and row["et0"] >= 0
            and -100 <= row["temp_avg"] <= 70
        ):
            raise ValueError("invalid forecast units or range")
        row["temp_min"] = row["temp_max"] = row["temp_avg"]
        rows.append(row)
    if len(seen) != 24 * len(locations) or len(set(locations.values())) != len(locations):
        raise ValueError("incomplete or duplicated grid")
    result = build_overlay_record(field, str(tenant), rows)
    if not result or result["hours_evaluated"] != 24:
        raise ValueError("incomplete forecast")
    # Depth in mm is intensive across cells and additive across hours.
    for name, column in (("precipitation_sum_mm", "precip_sum"), ("et0_sum_mm", "et0")):
        result[name] = round(math.fsum(row[column] for row in rows) / len(locations), 3)
    # Cell centres do not establish fractional polygon area.
    result["spatial_coverage"] = None
    return result


def verify_finish(issued: datetime, finished: datetime) -> None:
    if not issued <= finished < issued + timedelta(hours=1):
        raise ValueError("forecast hour expired during projection")


def verify_replay(previous, source, version) -> None:
    if not previous or previous["forecast_source"] != source:
        raise ValueError("different forecast source already recorded")
    if version is None or previous["field_geometry_version"] != version:
        raise ValueError("field geometry changed for this forecast issue")


async def project(conn, tenant: UUID, field: str, source: str, issued: datetime) -> str:
    if not source.strip() or issued.tzinfo is None:
        raise ValueError("source and aware timestamp required")
    issued = issued.astimezone(UTC)
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
        now = await conn.fetchval("SELECT clock_timestamp()")
        if (
            not now - timedelta(hours=1) < issued <= now
            or issued.minute
            or issued.second
            or issued.microsecond
        ):
            raise ValueError("expected the current UTC forecast hour")
        rows = await conn.fetch(GRID, tenant, field, source, issued)
        record = aggregate(tenant, field, rows)
        # Bind the version read in the very same snapshot as the grid membership.
        version = rows[0]["geometry_version"]
        outcome = await conn.fetchval(
            WRITE,
            tenant,
            field,
            issued,
            source,
            record["temperature_min_c"],
            record["temperature_max_c"],
            record["temperature_avg_c"],
            record["humidity_avg_percent"],
            record["wind_speed_avg_ms"],
            record["precipitation_sum_mm"],
            record["precipitation_probability"],
            record["et0_sum_mm"],
            record["delta_t_avg_c"],
            record["spray_suitability_score"],
            record["disease_risk_score"],
            record["heat_stress_hours"],
            record["frost_risk_hours"],
            record["trafficability_score"],
            record["grid_cells_count"],
            record["hours_evaluated"],
            record["frost_evaluable_hours"],
            record["heat_evaluable_hours"],
            version,
        )
        if outcome is None:
            previous = await conn.fetchrow(
                "SELECT forecast_source, field_geometry_version FROM field_weather_overlay "
                "WHERE tenant_id=$1 AND field_id=$2 AND time=$3",
                tenant,
                field,
                issued,
            )
            verify_replay(previous, source, version)
        current = await conn.fetchval(
            "SELECT geometry_version FROM fields WHERE tenant_id=$1 AND field_id=$2",
            tenant,
            field,
        )
        if current != version:
            raise ValueError("field geometry changed during projection")
        # Recheck after aggregation and any wait on the unique key. A stale
        # insert must roll back, and a replay must not report a fresh result.
        finished = await conn.fetchval("SELECT clock_timestamp()")
        verify_finish(issued, finished)
        return outcome or "already_recorded"


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant", type=UUID)
    parser.add_argument("field")
    parser.add_argument("source")
    parser.add_argument("issued", type=datetime.fromisoformat)
    args = parser.parse_args()
    conn = await asyncpg.connect(os.environ["WEATHER_OVERLAY_DATABASE_URL"], command_timeout=30)
    try:
        if await conn.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ):
            raise RuntimeError("restricted weather writer required")
        print(await project(conn, args.tenant, args.field, args.source, args.issued))
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
