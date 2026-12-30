"""Read a single qualified, closed UTC day. No live or mixed-station reconstruction."""

from datetime import UTC, datetime, time, timedelta

from fastapi import HTTPException

from api.measurement_sources import optional_source
from api.persisted_canonical_repositories import decode_jsonb
from api.water_ledger_inputs import et0_product_is_reference
from api.weather_service_client import _validated_et0_product
from shared.agronomy.station_pm import station_product_digest, validated_station_snapshot


async def _station_day(conn, scope, row_id, day, now):
    return await conn.fetchrow(
        """SELECT w.obs_date, w.station_id, w.tmin_c, w.tmax_c, w.solar_rad_mj,
                  w.station_pm_product, f.lat, f.lon, f.elevation_m
             FROM weather_observations w
             JOIN fields f ON f.tenant_id=w.tenant_id AND f.field_id=w.field_id
             JOIN iot_devices d ON d.tenant_id=w.tenant_id AND d.field_id=w.field_id
                   AND d.type='weather_station' AND d.device_id=w.station_id
            WHERE w.tenant_id=$1::uuid AND w.field_id=$2 AND w.id=$3
              AND w.source='station_daily_pm_v1' AND w.obs_date=$4
              AND d.created_at <= (w.obs_date::timestamp AT TIME ZONE 'UTC')
              AND w.created_at BETWEEN ((w.obs_date+1)::timestamp AT TIME ZONE 'UTC') AND $5""",
        scope.tenant_id,
        scope.field_id,
        row_id,
        day,
        now,
    )


def _qualified_day(row, scope, readings):
    envelope = decode_jsonb(row["station_pm_product"], {})
    if not isinstance(envelope, dict) or envelope.get("schema") != "station_pm_product.v1":
        return "invalid", None
    if envelope.get("status") == "missing":
        return "missing", None
    means = envelope["daily"]
    if envelope.get("status") != "available" or not isinstance(means, dict):
        return "invalid", None
    for code in ("C1", "C2", "C3", "C4"):
        selection = readings[code]
        if selection.get("bound") and (
            selection.get("bound_device_id") != row["station_id"]
            or selection.get("bound_certificate") != means["calibration_id"]
        ):
            return "invalid", None
    site = {key: float(row[key]) for key in ("lat", "lon", "elevation_m")}
    daily = {
        **means,
        "tmin_c": float(row["tmin_c"]),
        "tmax_c": float(row["tmax_c"]),
        "solar_rad_mj_m2": float(row["solar_rad_mj"]),
    }
    snapshot = validated_station_snapshot(
        tenant_id=scope.tenant_id,
        field_id=scope.field_id,
        station_id=row["station_id"],
        obs_date=row["obs_date"],
        daily=daily,
        site=site,
    )
    product = _validated_et0_product(envelope["product"])
    if (
        not et0_product_is_reference(product)
        or product["limitations"]
        or product["weather_snapshot_id"] != snapshot
        or product["valid_time"] != row["obs_date"].isoformat()
        or station_product_digest(product) != envelope.get("digest")
        or readings["C1"]["values"] != {"min": daily["tmin_c"], "max": daily["tmax_c"]}
        or readings["C4"]["values"] != {"value": daily["solar_rad_mj_m2"]}
    ):
        return "invalid", None
    return "available", {
        "obs_date": row["obs_date"],
        "et0_mm": product["et0_mm"],
        "rh_mean_pct": means["rh_mean_pct"],
        "wind_2m_ms": means["wind_2m_ms"],
    }


async def station_reference(conn, scope, readings, now, limitations):
    # The station's separately declared daily means never replace C2/C3 point
    # readings. Respect opt-outs and a pinned source even for those channels.
    channels = [readings[c] for c in ("C1", "C2", "C3", "C4")]
    if any(r["status"] == "unavailable" and not r.get("mode") for r in channels):
        return "unavailable", None
    if any(r.get("mode") != "auto" for r in channels):
        return "disabled", None
    c1, c4 = readings["C1"], readings["C4"]
    if not c4.get("bound") or any(
        r["status"] != "available" or r.get("source") != "auto" for r in (c1, c4)
    ):
        return "missing", None
    day = now.astimezone(UTC).date()
    closed_at = datetime.combine(day, time.min, UTC).isoformat()
    ref = c4.get("source_ref") or ""
    table, _, identity = ref.partition(":")
    if (
        c1.get("source_ref") != ref
        or table != "weather_observations"
        or not identity.isdecimal()
        or len(identity) > 19
        or int(identity) >= 2**63
        or any(r.get("observed_at") != closed_at for r in (c1, c4))
    ):
        return "invalid", None
    row = await optional_source(
        conn,
        "station_pm",
        limitations,
        _station_day,
        scope,
        int(identity),
        day - timedelta(days=1),
        now,
    )
    if row is None:
        return ("unavailable" if "station_pm_unavailable" in limitations else "missing"), None
    try:
        return _qualified_day(row, scope, readings)
    except (KeyError, TypeError, ValueError, ArithmeticError, HTTPException, RecursionError):
        # Invalid stored weather is local to this optional calculation. Never
        # catch SQL authorization, transaction or request errors in this guard.
        return "invalid", None
