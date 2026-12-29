"""Read the field's decision inputs under RLS. No database lease during weather calls."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date

from core.authorization import Permission
from core.canonical_field_state import DecisionScope, _digest
from core.observation_quality import measurement
from fastapi import HTTPException

from api import weather_service_client as weather
from api.farm_scope import allowed_on_stored_farm, require_server_farm_scope
from api.field_context import _historical_rain_3d_mm, _load_recommendation_policy, _season_stage
from api.persisted_canonical_repositories import decode_jsonb
from api.recommendations_hub import RecommendationContext
from api.weather_advice import irrigation_rain_window

# Keep season selection deterministic and consistent with field_material_digest.
# Do not put raw boundaries or coordinates in the client-facing snapshot.
_INPUTS = """
SELECT f.field_id, f.farm_id, f.lat, f.lon, f.crop, f.area_ha, f.irrigation_type,
       COALESCE(ST_AsEWKB(f.geom)::text, f.geometry::text) AS boundary,
       s.season_id, s.crops, s.cultivar, s.sowing_date, s.irrigation_type AS season_irrigation_type
  FROM fields f
  LEFT JOIN LATERAL (
      SELECT season_id, crops, cultivar, sowing_date, irrigation_type FROM seasons
      WHERE field_id=f.field_id AND tenant_id=f.tenant_id AND status='active'
      ORDER BY created_at DESC, season_id LIMIT 1
  ) s ON true
 WHERE f.tenant_id=$1::uuid AND f.field_id=$2
"""


@dataclass(frozen=True)
class FieldInputs:
    scope: DecisionScope
    lat: float | None
    lon: float | None
    crop: str | None
    cultivar: str | None
    sowing_date: date | None
    area_ha: float | None
    enabled_ids: frozenset[str] | None

    def context(self, today: date) -> RecommendationContext:
        sown = self.sowing_date if self.sowing_date and self.sowing_date <= today else None
        stage = _season_stage(self.crop, (today - sown).days) if sown else None
        return RecommendationContext(
            field_id=self.scope.field_id,
            crop=self.crop,
            today=today,
            stage=stage,
            sowing_date=sown,
        )


async def read_field_inputs(
    conn, user, field_id: str, *, permission=Permission.FIELD_VIEW
) -> FieldInputs:
    row = await conn.fetchrow(_INPUTS, str(user.tenant_id), field_id)
    if row is None:
        raise HTTPException(404, "field_not_found")
    await require_server_farm_scope(conn, user, refresh=True)
    if not allowed_on_stored_farm(user, permission, row["farm_id"]):
        raise HTTPException(403, "farm_access_denied")
    enabled = await _load_recommendation_policy(conn)
    scope = DecisionScope(
        tenant_id=str(user.tenant_id),
        farm_id=row["farm_id"],
        field_id=field_id,
        season_id=str(row["season_id"]) if row["season_id"] is not None else None,
        material_digest=_digest(dict(row)),
        policy_digest=_digest(None if enabled is None else sorted(enabled)),
    )
    crops = decode_jsonb(row["crops"], [])
    crop = crops[0] if isinstance(crops, list) and crops else row["crop"]
    return FieldInputs(
        scope,
        float(row["lat"]) if row["lat"] is not None else None,
        float(row["lon"]) if row["lon"] is not None else None,
        crop if isinstance(crop, str) else None,
        row["cultivar"],
        row["sowing_date"],
        float(row["area_ha"]) if row["area_ha"] is not None else None,
        frozenset(enabled) if enabled is not None else None,
    )


async def _optional(name, fetch, deadline):
    try:
        async with asyncio.timeout_at(deadline):
            return await fetch()
    except (PermissionError, MemoryError):
        raise
    except Exception as exc:
        if getattr(exc, "status_code", None) in (401, 403) or getattr(
            getattr(exc, "response", None), "status_code", None
        ) in (401, 403):
            raise HTTPException(503, "weather_authorization_failed") from exc
        logging.warning("recommendation weather %s unavailable (%s)", name, type(exc).__name__)
        return None


async def load_weather(
    ctx: RecommendationContext, lat: float | None, lon: float | None, *, timeout: float = 8.0
) -> tuple[bool, frozenset[str]]:
    """Read each independent source once. A failed current reading cannot erase ET0."""
    lat = measurement(lat, minimum=-90, maximum=90)
    lon = measurement(lon, minimum=-180, maximum=180)
    if lat is None or lon is None:
        return False, frozenset()

    async def forecast():
        days = await weather.forecast_readings(lat, lon, days=3)
        if not days:
            return None
        recent, expected, _ = irrigation_rain_window(
            [getattr(d, "precipitation_mm", None) for d in days[:3]]
        )
        return measurement(getattr(days[0], "et0_mm", None), minimum=0), recent, expected

    async def current():
        reading = await weather.current_reading(lat, lon)
        return (
            measurement(getattr(reading, "temperature_c", None)),
            measurement(getattr(reading, "humidity_pct", None), minimum=0, maximum=100),
        )

    deadline = asyncio.get_running_loop().time() + timeout
    tasks = [
        asyncio.create_task(_optional(name, fetch, deadline))
        for name, fetch in (
            ("forecast", forecast),
            ("current", current),
            ("history", lambda: _historical_rain_3d_mm(lat, lon, None)),
        )
    ]
    try:
        daily, now, rain = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    unavailable = set()
    if daily is not None:
        ctx.et0_mm, ctx.rain_recent_mm, ctx.forecast_rain_mm = daily
    else:
        unavailable.update(("et0_mm", "rain_recent_mm", "forecast_rain_mm"))
    if now is not None:
        ctx.temp_c, ctx.humidity_pct = now
    else:
        unavailable.update(("temp_c", "humidity_pct"))
    # Preserve the established forecast fallback for an incomplete archive.
    rain = measurement(rain, minimum=0)
    ctx.rain_from_forecast = rain is None and ctx.forecast_rain_mm is not None
    ctx.rain_mm_3d = rain if rain is not None else ctx.forecast_rain_mm
    if ctx.rain_mm_3d is None and daily is None:
        unavailable.add("rain_mm_3d")
    complete = all(
        value is not None
        for value in (ctx.et0_mm, ctx.forecast_rain_mm, ctx.temp_c, ctx.humidity_pct, rain)
    )
    return complete, frozenset(unavailable)
