"""Field-bound hazard inputs and traceability. The spatial evidence is a point in a polygon."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta

from fastapi import HTTPException

from api.alert_rules import HAZARD_RULES_VERSION, hazard_gaps
from api.evidence_policy import DEFAULT_MAX_NDVI_AGE_DAYS
from api.field_context import _field_season_details
from api.soil_telemetry import irrigation_soil_input
from api.weather_alerts import point_freshness


async def field_exposure(conn, tenant_id, field_id, *, lock=False) -> dict:
    """One scope for both the weather request and its alerts. Preserve holes and multiple parts."""
    row = await conn.fetchrow(
        """SELECT f.lat, f.lon, f.crop, ST_AsEWKB(f.geom) AS boundary,
                  ST_Covers(f.geom, ST_SetSRID(ST_MakePoint(f.lon, f.lat),4326)) AS covered,
                  ST_Area(f.geom::geography) / 10000 AS area_ha,
                  s.season_id, s.crops, s.sowing_date, s.season_end, s.row_version
             FROM fields f
             LEFT JOIN seasons s ON s.field_id=f.field_id AND s.tenant_id=f.tenant_id
                                 AND s.status='active'
            WHERE f.tenant_id=$1::uuid AND f.field_id=$2"""
        + (" FOR SHARE OF f" if lock else ""),
        str(tenant_id),
        field_id,
    )
    if not row:
        raise HTTPException(404, "الحقل غير موجود ضمن هذا المستأجِر")
    lat, lon, crop, stage, sowing = _field_season_details(row, row if row["season_id"] else None)
    if lat is None or lon is None:
        raise HTTPException(422, "حدّد موقع الحقل قبل جلب الطقس.")
    today = date.today()
    planted = sowing is not None and sowing <= today
    active = planted and (row["season_end"] is None or today <= row["season_end"])
    return {
        "field_id": field_id,
        "season_id": row["season_id"] if active else None,
        "season_revision": row["row_version"],
        "crop": crop,
        "growth_stage": stage if active else None,
        "days_since_sowing": (today - sowing).days if active else None,
        "point": {"lat": lat, "lon": lon},
        "point_covered": row["covered"],
        "geometry_digest": hashlib.sha256(row["boundary"]).hexdigest() if row["boundary"] else None,
        "field_area_ha": row["area_ha"],
        "exposure_basis": "point_in_field" if row["covered"] else "unverified",
        "affected_area_ha": None,
    }


def forecast_peak(forecast, total, today: date) -> float | None:
    """Only the requested three consecutive forecast days can establish a dry or heavy period."""
    if total is None or len(forecast) != 3:
        return None
    expected = [(today + timedelta(days=n)).isoformat() for n in range(3)]
    if [day.date for day in forecast] != expected:
        return None
    return max(day.precipitation_mm for day in forecast)


def field_assessment(ctx, scope, current, soil, ndvi_date, thresholds, *, now: datetime) -> dict:
    """Expose the measurement ages and gaps behind each screening result, even if none fired."""
    moisture = irrigation_soil_input(soil, now=now)
    weather = point_freshness(
        {"valid_time": current.valid_time, "timestamp": current.timestamp},
        None,
        None,
        None,
        now=now,
    )
    weather["quality_status"] = current.quality_status
    weather["canonical_state_id"] = current.canonical_state_id
    age_days = (now.astimezone(UTC).date() - ndvi_date).days if ndvi_date else None
    return {
        "rules_version": HAZARD_RULES_VERSION,
        "assessed_at": now.isoformat(),
        "scope": scope,
        "missing_inputs": hazard_gaps(ctx),
        "thresholds": {
            "available_water_pct": thresholds.LOW_MOISTURE_SOIL_PCT,
            "heavy_rain_mm": thresholds.HEAVY_RAIN_MM,
            "critical_rain_mm": thresholds.HEAVY_RAIN_CRITICAL_MM,
        },
        "rain": {
            "history_3d_mm": ctx.historical_rain_mm_3d,
            "forecast_3d_mm": ctx.forecast_rain_mm,
            "peak_daily_mm": ctx.forecast_peak_daily_mm,
            "disease_rain_source": "history"
            if ctx.historical_rain_mm_3d is not None
            else "forecast_fallback"
            if ctx.rain_mm_3d is not None
            else "unavailable",
            "fallback_reason": "historical_rain_incomplete"
            if ctx.historical_rain_mm_3d is None
            else None,
        },
        "freshness": {
            "weather": weather,
            "soil": {
                "observed_at": moisture["soil_moisture_at"],
                "age_seconds": moisture["soil_moisture_age_s"],
                "freshness": moisture["soil_moisture_freshness"],
                "used": moisture["soil_moisture_used"],
                "available_water_pct": ctx.soil_moisture_pct,
                "fallback_reason": "reading_missing"
                if soil is None
                else "ineligible_reading"
                if not moisture["soil_moisture_used"]
                else None,
                "limitations": moisture["soil_moisture_limitations"],
            },
            "ndvi": {
                "observed_on": ndvi_date.isoformat() if ndvi_date else None,
                "age_days": age_days,
                "is_stale": age_days > DEFAULT_MAX_NDVI_AGE_DAYS if age_days is not None else None,
                "used": ctx.ndvi_current is not None and ctx.ndvi_baseline is not None,
            },
        },
    }
