"""Canonical operational water truth for irrigation decisions.

This module is the single server-side resolver for high-impact irrigation inputs.
It never accepts agronomic facts from the client and never invents missing values.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.season_phenology import crop_kc_profile, resolve_crop_id, stage_kc

from api.calibration_ingest import active_raw_activation
from api.canonical_root_zone_profile import resolve_canonical_root_zone_profile
from api.connection_lease import released
from api.field_context import _field_weather_context
from api.irrigation_state_guard import (
    DEFAULT_MAX_LEDGER_AGE_HOURS,
    ledger_expert_fraction,
    ledger_row_age_hours,
    ledger_trigger_basis,
)
from api.water_ledger_auto import (
    FORECAST_RAIN_LIMITATION,
    expert_fraction_version,
    resolve_forecast_rain_in_chain,
)
from api.water_ledger_compute import last_entry_day
from api.water_ledger_inputs import depletion_fraction, et0_is_reference, et0_weather_inputs
from api.weather_service_client import get_et0_series, get_weather_forecast

SCHEMA_VERSION = "canonical_water_state.v1"
#: Same 72 h ledger age as the irrigation state guard — one constant, imported, not copied.
MAX_LEDGER_AGE_HOURS = DEFAULT_MAX_LEDGER_AGE_HOURS


def _digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(raw).hexdigest()


def _rowdict(row: Any) -> dict | None:
    """A database row as evidence that travels as JSON: dates become their ISO text.

    The digests already read them as this text (``default=str``), so no stored digest changes.
    """
    if row is None:
        return None
    return {
        key: str(value) if isinstance(value, date) else value for key, value in dict(row).items()
    }


def _finite_number(value: Any) -> bool:
    # PostgreSQL NUMERIC may be Decimal; client/provider strings and bools are not quantities.
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError):
        return False


@dataclass(frozen=True)
class CanonicalWaterState:
    schema_version: str
    tenant_id: str
    field_id: str
    season_id: str
    crop: str
    growth_stage: str
    depletion_mm: float
    depletion_confidence: float | None
    ledger_date: str
    ledger_age_hours: float
    taw_mm: float
    raw_fraction: float
    raw_mm: float
    root_depth_m: float
    soil_texture: str
    forecast: list[dict]
    evidence: dict
    quality_status: str
    operational_eligible: bool
    limitations: list[str]
    water_state_digest: str
    weather_snapshot_digest: str
    soil_profile_digest: str
    season_state_digest: str
    # End of the forecast's last local calendar day, in UTC. It is outside the state digest:
    # it bounds which resource windows a daily decision may consult, it is not a water fact.
    forecast_window_end_utc: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


async def resolve_canonical_water_state(
    conn,
    *,
    tenant_id: str,
    field_id: str,
    horizon_days: int = 7,
    expected_season_id: str | None = None,
    check_weather_scope: Callable[[], Awaitable[str | None]] | None = None,
) -> CanonicalWaterState | dict:
    """Resolve canonical water state or return a fail-closed blocked payload."""
    horizon_days = max(1, min(int(horizon_days), 14))
    lat, lon, crop, stage, days_since_sowing = await _field_weather_context(conn, field_id)

    season = await conn.fetchrow(
        "SELECT season_id, sowing_date, crops, cultivar FROM seasons "
        "WHERE field_id=$1 AND status='active' ORDER BY created_at DESC LIMIT 1",
        field_id,
    )
    if season is None:
        return {"status": "blocked", "reason": "no_active_season", "field_id": field_id}
    season_id = str(season["season_id"])

    def blocked(reason: str) -> dict:
        return {"status": "blocked", "reason": reason, "field_id": field_id, "season_id": season_id}

    if expected_season_id is not None and season_id != expected_season_id:
        return blocked("season_mismatch")

    # Variety source contract: seasons.cultivar is the canonical variety identifier
    # (v32: «الصنف / variety»). seasons.seed_variety_source is deliberately NOT a
    # fallback — v42 defines it as the seed supplier/origin, not a variety name.
    variety = str(season.get("cultivar") or "").strip() or None
    if not crop:
        return {
            "status": "blocked",
            "reason": "crop_unknown",
            "field_id": field_id,
            "season_id": season_id,
        }

    ledger = await conn.fetchrow(
        "SELECT ledger_date, depletion_mm, confidence, et0_mm, kc, etc_mm, rain_mm, decision, "
        "taw_mm, raw_mm "
        "FROM water_ledger WHERE field_id=$1 AND ledger_date<=$2 "
        "AND (ledger_date<$2 OR COALESCE(depletion_mm, NULLIF(irrigation_mm, 0), NULLIF(rain_mm, 0)) IS NOT NULL) ORDER BY ledger_date DESC LIMIT 1",
        field_id,
        last_entry_day(),
    )
    if ledger is None or ledger["depletion_mm"] is None:
        return {
            "status": "blocked",
            "reason": "no_ground_truth_depletion",
            "field_id": field_id,
            "season_id": season_id,
        }

    depletion = ledger["depletion_mm"]
    if not _finite_number(depletion) or depletion < 0:
        return blocked("invalid_ground_truth_depletion")
    confidence = ledger["confidence"]
    if confidence is not None and (not _finite_number(confidence) or not 0 <= confidence <= 1):
        return blocked("invalid_depletion_confidence")
    ledger_date = ledger["ledger_date"]
    if not isinstance(ledger_date, date) or isinstance(ledger_date, datetime):
        return blocked("invalid_water_ledger_date")
    now = datetime.now(UTC)
    age_hours = ledger_row_age_hours(ledger_date, now)
    if age_hours < 0:
        return blocked("water_ledger_date_in_future")

    crop_id = resolve_crop_id(crop)
    kc_profile = crop_kc_profile(crop_id)
    if kc_profile is None or days_since_sowing is None:
        return {
            "status": "blocked",
            "reason": "canonical_phenology_missing",
            "field_id": field_id,
            "season_id": season_id,
        }
    season_days = max(1.0, float(sum(kc_profile.stage_days)))
    phenology_progress = max(0.0, min(1.0, float(days_since_sowing) / season_days))
    # The fraction the ledger's own threshold rests on: the expert's, or else p من FAO-56
    # Table 22 للمحصول مُعدَّلاً بـETc القيد (لا 0.5 ثابتة لكلّ محصول). A person's row carries no
    # threshold: the activation in force then steers it, as it does the recommendation.
    expert_fraction = ledger_expert_fraction(ledger)
    expert_version = expert_fraction_version(ledger.get("decision"))
    if ledger_trigger_basis(dict(ledger), None) is None:
        activation = await active_raw_activation(
            conn, tenant_id=tenant_id, field_id=field_id, season_id=season_id
        )
        expert_fraction = activation["raw_fraction"] if activation else None
        expert_version = activation["version"] if activation else None
    root_zone = await resolve_canonical_root_zone_profile(
        conn,
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        crop=crop_id or str(crop),
        variety=variety,
        phenology_progress=phenology_progress,
        raw_fraction=expert_fraction or depletion_fraction(crop_id, ledger["etc_mm"])[0],
    )
    if isinstance(root_zone, dict):
        return {
            "status": "blocked",
            "reason": root_zone.get("reason", "canonical_root_zone_unavailable"),
            "field_id": field_id,
            "season_id": season_id,
        }

    async def recheck_weather_scope() -> dict | None:
        changed = await check_weather_scope() if check_weather_scope is not None else None
        if changed is None:
            return None
        return {**blocked("domain_state_changed_during_evaluation"), "missing": [changed]}

    if invalid := await recheck_weather_scope():
        return invalid
    async with released(conn):  # PERF-09: no pooled connection is held across this HTTP call
        fc = await get_weather_forecast(lat, lon, days=horizon_days)
    if invalid := await recheck_weather_scope():
        return invalid
    days = fc.get("days") or []
    if not isinstance(days, list) or len(days) < horizon_days:
        return {
            "status": "blocked",
            "reason": "weather_forecast_incomplete",
            "field_id": field_id,
            "season_id": season_id,
        }

    # Daily weather follows the local calendar declared by weather-service.
    # Missing legacy timezone metadata retains the UTC calendar; invalid metadata blocks.
    try:
        zone = fc.get("timezone")
        weather_tz = UTC if zone is None else ZoneInfo(zone)
        first_date = now.astimezone(weather_tz).date()
        for i, day in enumerate(days[:horizon_days]):
            expected_date = (first_date + timedelta(days=i)).isoformat()
            if not isinstance(day, dict) or day.get("date") != expected_date:
                return blocked("weather_forecast_dates_invalid")
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        return blocked("weather_forecast_dates_invalid")
    if any(
        not _finite_number(d.get("precipitation_mm")) or d["precipitation_mm"] < 0
        for d in days[:horizon_days]
    ):
        return blocked("canonical_rain_incomplete")

    # An operational calculation must use field elevation, never a fixed 2000 m or
    # Weather Engine's implicit sea-level default when elevation is absent.
    elevation = await conn.fetchval("SELECT elevation_m FROM fields WHERE field_id=$1", field_id)
    if not _finite_number(elevation):
        return blocked("canonical_field_elevation_missing")

    # ET0 is produced only by Weather Engine; the forecast endpoint supplies meteorology.
    # CANONICAL-WATER-STATE-ET0-INPUT-KEYS-01: كان يُرسِل ``humidity_mean_pct`` — مفتاحٌ لا يُصدِره
    # ``normalize_daily`` (يُصدِر ``rh_mean_pct``) — فلا يكتمل PM ويسقط المحرّك إلى Hargreaves؛ وكان يُرسِل
    # ``wind_max_ms`` (قصوى اليوم على 10م) بوصفها ريحَ 2م. التحويلُ الآن واحدٌ مع دفتر الماء اليوميّ:
    # المتوسّط على 10م ⇒ 2م بمعادلة FAO-56 47، ولا تُشتقّ الريح من القصوى أبداً.
    met = [et0_weather_inputs(d) for d in days[:horizon_days]]
    async with released(conn):  # PERF-09
        series = await get_et0_series(
            daily_t_min=[d.get("temp_min_c") for d in days[:horizon_days]],
            daily_t_max=[d.get("temp_max_c") for d in days[:horizon_days]],
            daily_solar_rad_mj_m2=[m["solar_rad_mj_m2"] for m in met],
            daily_rh_mean_pct=[m["rh_mean_pct"] for m in met],
            daily_wind_2m_ms=[m["wind_2m_ms"] for m in met],
            lat_deg=lat,
            elevation_m=float(elevation),
            daily_dates=[d.get("date") for d in days[:horizon_days]],
            tenant_id=tenant_id,
            valid_period={"start": days[0].get("date"), "end": days[horizon_days - 1].get("date")},
        )
    et0_days = series.get("daily_et0_mm") or []
    raw_methods = series.get("methods")
    et0_methods = (
        [raw_methods[i] if i < len(raw_methods) else None for i in range(horizon_days)]
        if isinstance(raw_methods, list)
        else [None] * horizon_days
    )
    if (
        not isinstance(et0_days, list)
        or len(et0_days) < horizon_days
        or any(not _finite_number(v) or v < 0 for v in et0_days[:horizon_days])
    ):
        return {
            "status": "blocked",
            "reason": "canonical_et0_incomplete",
            "field_id": field_id,
            "season_id": season_id,
        }

    forecast: list[dict] = []
    for i, d in enumerate(days[:horizon_days]):
        rain = d["precipitation_mm"]
        kc = stage_kc(crop_id, None if days_since_sowing is None else days_since_sowing + i)
        if kc is None:
            return {
                "status": "blocked",
                "reason": "canonical_kc_missing",
                "field_id": field_id,
                "season_id": season_id,
            }
        # لا `runoff_mm` هنا: الجريانُ السطحيّ **غيرُ منمذَج** في هذا المُنتِج، وصفرٌ
        # صريح كان يُقرأ قياساً. والمستهلكون يُبدِلون صفراً عند الغياب
        # (`.get("runoff_mm", 0.0)`)، فالحسابُ لا يتغيّر — يتغيّر **ادّعاؤه**.
        forecast.append(
            {
                "date": d.get("date"),
                "et0_mm": float(et0_days[i]),
                "kc": float(kc),
                "rain_mm": float(rain),
                "source": "weather-engine-et0-series+season-phenology",
                "et0_method": et0_methods[i],
            }
        )

    limitations = list(root_zone.limitations)
    # اتّجاهيٌّ لا عشوائيّ: كلُّ المطر يُحتسَب فعّالاً ⇒ يُبخَس الاستنزافُ ويُنقَص الريّ،
    # وأشدُّه على المنحدرات. يُعلَن حتّى يُبنى المستهلِكُ الغائب
    # لـ`canonical_sprinkler_runoff_capability` (مُنتِجٌ قائمٌ بلا مستهلك).
    limitations.append("surface runoff not modelled: rain counted as fully effective")
    if age_hours > MAX_LEDGER_AGE_HOURS:
        limitations.append(f"water ledger stale: {age_hours:.1f}h > {MAX_LEDGER_AGE_HOURS:.0f}h")
    # يومٌ لا يُعلِن طريقتَه يُعدّ متدهوراً (``et0_is_reference``). ET0 المتدهور قيمةٌ لا غياب، فلا يحجب
    # الأهليّةَ التشغيليّة — لكنّه يُنزِل الجودة عن «verified» ويُسمّى، ويصل إلى MPC تدهوراً.
    et0_fallback_days = sum(1 for m in et0_methods if not et0_is_reference({"method": m}))
    if et0_fallback_days:
        limitations.append(
            f"et0_reference_unavailable: {et0_fallback_days}/{horizon_days} days not FAO-56 PM"
        )
    # Forecast rain the archive has not confirmed makes the ledger depletion a lower bound: a
    # "not due" read from it may be wrong, so the state is not operationally eligible.
    forecast_rain = await resolve_forecast_rain_in_chain(conn, field_id)
    if forecast_rain is not None:
        limitations.append(FORECAST_RAIN_LIMITATION)
    if float(ledger["depletion_mm"]) > float(root_zone.taw_mm):
        return {
            "status": "blocked",
            "reason": "inconsistent_depletion_exceeds_taw",
            "field_id": field_id,
            "season_id": season_id,
        }

    evidence = {
        # The worker's flags and threshold steer the fraction above; they are not water evidence.
        "ledger": {
            k: v for k, v in _rowdict(ledger).items() if k not in {"decision", "taw_mm", "raw_mm"}
        },
        "soil": {
            "root_zone_profile_id": root_zone.soil_hydraulic_profile_id,
            "root_zone_profile_digest": root_zone.profile_digest,
            "root_policy_version": root_zone.root_policy_version,
            "quality_status": root_zone.quality_status,
            "evidence": root_zone.evidence,
        },
        "season": {
            "season_id": season_id,
            "crop": crop,
            "stage": stage,
            "days_since_sowing": days_since_sowing,
        },
        "weather_source": fc.get("source") or "weather-engine",
        "et0_methods": et0_methods,
        "location": {"lat": float(lat), "lon": float(lon), "elevation_m": float(elevation)},
    }
    if forecast_rain is not None:
        evidence["forecast_rain_in_chain"] = forecast_rain
    if expert_version:
        evidence["raw_calibration_version"] = expert_version
    weather_digest = _digest(forecast)
    soil_digest = root_zone.profile_digest
    season_digest = _digest(evidence["season"])
    operational_eligible = (
        age_hours <= MAX_LEDGER_AGE_HOURS
        and root_zone.operational_eligible
        and forecast_rain is None
    )
    quality = "verified" if operational_eligible and not et0_fallback_days else "degraded"
    base = {
        "schema_version": SCHEMA_VERSION,
        "tenant_id": tenant_id,
        "field_id": field_id,
        "season_id": season_id,
        "crop": str(crop),
        "growth_stage": str(stage),
        "depletion_mm": float(ledger["depletion_mm"]),
        "depletion_confidence": None
        if ledger["confidence"] is None
        else float(ledger["confidence"]),
        "ledger_date": str(ledger_date),
        "ledger_age_hours": round(age_hours, 2),
        "taw_mm": float(root_zone.taw_mm),
        "raw_fraction": float(root_zone.raw_fraction),
        "raw_mm": float(root_zone.raw_mm),
        "root_depth_m": float(root_zone.root_depth_m),
        "soil_texture": "governed_hydraulic_profile",
        "forecast": forecast,
        "evidence": evidence,
        "quality_status": quality,
        "operational_eligible": operational_eligible,
        "limitations": limitations,
        "weather_snapshot_digest": weather_digest,
        "soil_profile_digest": soil_digest,
        "season_state_digest": season_digest,
    }
    water_digest = _digest(base)
    window_end = datetime.combine(
        first_date + timedelta(days=horizon_days), time.min, tzinfo=weather_tz
    ).astimezone(UTC)
    return CanonicalWaterState(
        **base,
        water_state_digest=water_digest,
        forecast_window_end_utc=window_end.isoformat(),
    )
