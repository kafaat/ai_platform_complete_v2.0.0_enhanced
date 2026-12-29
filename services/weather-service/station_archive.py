"""Import a station's HMAC-authenticated daily export. Run as a separate, restricted job.

    python services/weather-service/station_archive.py report.json report.sha256

The station signs the exact UTF-8 file bytes with HMAC-SHA256. The detached signature
is 64 hex characters. STATION_HMAC_KEY_FILE contains the dedicated station key as
raw bytes (32 to 4096 bytes, including any newline). Keep it outside the repository.
STATION_DATABASE_URL, STATION_TENANT_ID, STATION_DEVICE_ID and STATION_FIELD_ID
are trusted job settings, independently provisioned for that same station.

The station_daily_v1 schema names units explicitly. Report one or more of the
paired tmin_c / tmax_c in Celsius, rainfall_mm and solar_rad_mj_m2 accumulated
over obs_date, a complete UTC day. Absent channels are omitted, never zero-filled.

station_daily_pm_v1 additionally accepts rh_mean_pct and wind_2m_ms as daily
means, plus calibration_id. The platform independently verifies the certificate
before using the site-bound daily product. Incomplete products retain the other station readings.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import os
import re
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

# The standalone command runs from the service directory in the container.
# A repository checkout also needs the shared package at the project root.
if (
    __name__ == "__main__"
    and len(Path(__file__).resolve().parents) > 2
    and (Path(__file__).resolve().parents[2] / "shared").is_dir()
):
    sys.path.append(str(Path(__file__).resolve().parents[2]))


class ArchiveRejected(ValueError):
    """A stable error code, with no credentials or untrusted file data."""


def _read(path: Path, limit: int) -> bytes:
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if not raw or len(raw) > limit:
        raise ArchiveRejected("invalid_file_size")
    return raw


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ArchiveRejected("duplicate_json_key")
    return result


# The archive format follows the platform's physical sensor limits and the
# database's exact decimal scale. A daily integral of 1400 W/m² is 120.96 MJ/m².
_CHANNELS = {
    "tmin_c": (-20, 60, 2),
    "tmax_c": (-20, 60, 2),
    "rainfall_mm": (0, 500, 2),
    "solar_rad_mj_m2": (0, Decimal("120.96"), 3),
}


_PM_SCHEMA = "station_daily_pm_v1"
_PM_CHANNELS = {"rh_mean_pct": (0, 100, 2), "wind_2m_ms": (0, 50, 3)}


def _verified_report(path: Path, signature_path: Path) -> dict:
    raw = _read(path, 8192)
    signature = _read(signature_path, 66)
    key = _read(Path(os.environ["STATION_HMAC_KEY_FILE"]), 4096)
    if len(key) < 32:
        raise ArchiveRejected("station_key_too_short")
    if not re.fullmatch(rb"[a-fA-F0-9]{64}(?:\r?\n)?", signature) or not hmac.compare_digest(
        hmac.digest(key, raw, "sha256"), bytes.fromhex(signature.decode("ascii"))
    ):
        raise ArchiveRejected("signature_mismatch")
    try:
        data = json.loads(
            raw.decode("utf-8"), parse_float=Decimal, parse_int=Decimal, object_pairs_hook=_object
        )
    except (UnicodeDecodeError, json.JSONDecodeError, InvalidOperation, RecursionError) as exc:
        raise ArchiveRejected("invalid_json") from exc
    pm = isinstance(data, dict) and data.get("schema") == _PM_SCHEMA
    expected = {
        "schema": _PM_SCHEMA if pm else "station_daily_v1",
        "timezone": "UTC",
        "tenant_id": str(UUID(os.environ["STATION_TENANT_ID"])),
        "field_id": os.environ["STATION_FIELD_ID"],
        "station_id": os.environ["STATION_DEVICE_ID"],
    }
    if not isinstance(data, dict) or any(
        not v.strip() or len(v) > 50 or data.get(k) != v for k, v in expected.items()
    ):
        raise ArchiveRejected("station_binding_mismatch")
    day = data.get("obs_date")
    if not isinstance(day, str) or not re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        raise ArchiveRejected("invalid_day")
    try:
        data["obs_date"] = date.fromisoformat(day)
    except ValueError as exc:
        raise ArchiveRejected("invalid_day") from exc
    channels = data.keys() - expected.keys() - {"obs_date"}
    limits = _CHANNELS
    if pm:
        limits = {**_CHANNELS, **_PM_CHANNELS}
        if "calibration_id" in data:
            from shared.agronomy.station_pm import valid_certificate_id

            if not valid_certificate_id(data["calibration_id"]):
                raise ArchiveRejected("invalid_calibration_id")
            channels.remove("calibration_id")
    if not channels or not channels <= limits.keys() or ("tmin_c" in data) != ("tmax_c" in data):
        raise ArchiveRejected("invalid_channels")
    for name in channels:
        value = data[name]
        low, high, scale = limits[name]
        if (
            not isinstance(value, Decimal)
            or not value.is_finite()
            or not low <= value <= high
            or value != value.quantize(Decimal(1).scaleb(-scale))
        ):
            raise ArchiveRejected("invalid_channel_value")
    if "tmin_c" in data and data["tmin_c"] > data["tmax_c"]:
        raise ArchiveRejected("invalid_temperature_order")
    return data


def _station_pm_product(report, location):
    from et0 import et0_agro_product

    from shared.agronomy.station_pm import station_product_digest, validated_station_snapshot

    def channel(key):
        value = report.get(key)
        return None if value is None else float(value) or 0.0

    day = report["obs_date"]
    means = {
        "calibration_id": report.get("calibration_id"),
        **{key: channel(key) for key in _PM_CHANNELS},
    }
    envelope = {"schema": "station_pm_product.v1", "daily": means, "status": "missing"}
    daily = {**means, **{key: channel(key) for key in ("tmin_c", "tmax_c", "solar_rad_mj_m2")}}
    if any(v is None for v in daily.values()) or any(
        location[k] is None for k in ("lat", "lon", "elevation_m")
    ):
        return envelope
    site = {name: float(location[name]) for name in ("lat", "lon", "elevation_m")}
    try:
        snapshot = validated_station_snapshot(
            tenant_id=report["tenant_id"],
            field_id=report["field_id"],
            station_id=report["station_id"],
            obs_date=day,
            daily=daily,
            site=site,
        )
    except (ValueError, TypeError, OverflowError):
        return {**envelope, "status": "invalid"}
    product = et0_agro_product(
        t_max_c=daily["tmax_c"],
        t_min_c=daily["tmin_c"],
        solar_rad_mj_m2=daily["solar_rad_mj_m2"],
        rh_mean_pct=daily["rh_mean_pct"],
        wind_2m_ms=daily["wind_2m_ms"],
        lat_deg=site["lat"],
        elevation_m=site["elevation_m"],
        day_of_year=day.timetuple().tm_yday,
        valid_time=day.isoformat(),
        weather_snapshot_id_override=snapshot,
    )
    if product["method"] != "fao56_penman_monteith" or product["quality_status"] != "validated":
        return {**envelope, "status": "invalid"}
    return {
        **envelope,
        "status": "available",
        "product": product,
        "digest": station_product_digest(product),
    }


async def _insert_pm(conn, scope, values, report):
    # A conditional insert closes the gap between reading the site and
    # writing its snapshot without granting this restricted job UPDATE rights.
    location = await conn.fetchrow(
        """SELECT f.lat, f.lon, f.elevation_m
             FROM iot_devices d JOIN fields f ON f.tenant_id=d.tenant_id AND f.field_id=d.field_id
            WHERE d.tenant_id=$1::uuid AND f.field_id=$2 AND d.device_id=$3
              AND d.type='weather_station' AND d.created_at<=($4::date::timestamp AT TIME ZONE 'UTC')""",
        *scope,
    )
    if location is None:
        raise ArchiveRejected("station_not_bound_or_daily_conflict")
    pm = _station_pm_product(report, location)
    created = await conn.fetchval(
        """INSERT INTO weather_observations
          (tenant_id,field_id,station_id,obs_date,tmin_c,tmax_c,rainfall_mm,solar_rad_mj,
           source,station_pm_product,created_at)
          SELECT d.tenant_id,f.field_id,d.device_id,$4::date,$5,$6,$7,$8,
                 'station_daily_pm_v1',$9::jsonb,clock_timestamp()
            FROM iot_devices d JOIN fields f ON f.tenant_id=d.tenant_id AND f.field_id=d.field_id
           WHERE d.tenant_id=$1::uuid AND f.field_id=$2 AND d.device_id=$3
             AND d.type='weather_station' AND d.created_at<=($4::date::timestamp AT TIME ZONE 'UTC')
             AND f.lat IS NOT DISTINCT FROM $10 AND f.lon IS NOT DISTINCT FROM $11
             AND f.elevation_m IS NOT DISTINCT FROM $12
          ON CONFLICT (station_id,obs_date) DO NOTHING RETURNING id""",
        *scope,
        *values,
        json.dumps(pm, allow_nan=False),
        location["lat"],
        location["lon"],
        location["elevation_m"],
    )
    if created is not None:
        return {"status": "created", "id": created, "pm_status": pm["status"]}
    previous = await conn.fetchrow(
        """SELECT id,station_pm_product->>'status' AS pm_status FROM weather_observations
          WHERE tenant_id=$1::uuid AND field_id=$2 AND station_id=$3 AND obs_date=$4
            AND source='station_daily_pm_v1' AND tmin_c IS NOT DISTINCT FROM $5
            AND tmax_c IS NOT DISTINCT FROM $6 AND rainfall_mm IS NOT DISTINCT FROM $7
            AND solar_rad_mj IS NOT DISTINCT FROM $8 AND station_pm_product->'daily'=$9::jsonb""",
        *scope,
        *values,
        json.dumps(pm["daily"], allow_nan=False),
    )
    if previous is None:
        raise ArchiveRejected("station_not_bound_or_daily_conflict")
    return {"status": "duplicate", **dict(previous)}


async def import_station_archive(conn, path: Path, signature_path: Path) -> dict:
    """Verify the signed file before issuing any SQL on the job's connection."""
    report = _verified_report(path, signature_path)
    async with conn.transaction():
        # Do not accept an elevated pool login running SET ROLE, a maintenance role,
        # or an operator override that switches off RLS checks.
        if not await conn.fetchval(
            """SELECT NOT EXISTS (SELECT 1 FROM pg_roles
                     WHERE rolname IN (current_user,session_user) AND (rolsuper OR rolbypassrls))
                  AND row_security_active('public.weather_observations'::regclass)
                  AND row_security_active('public.iot_devices'::regclass)
                  AND row_security_active('public.fields'::regclass)"""
        ):
            raise ArchiveRejected("restricted_rls_role_required")
        tenant = report["tenant_id"]
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await conn.execute("SET LOCAL lock_timeout='3s'")
        day = report["obs_date"]
        if day >= await conn.fetchval("SELECT (clock_timestamp() AT TIME ZONE 'UTC')::date"):
            raise ArchiveRejected("utc_day_incomplete")
        scope = tenant, report["field_id"], report["station_id"], day
        values = tuple(
            report.get(k) for k in ("tmin_c", "tmax_c", "rainfall_mm", "solar_rad_mj_m2")
        )
        # Joining inside the insert binds both device and field to the same snapshot.
        if report["schema"] == _PM_SCHEMA:
            return await _insert_pm(conn, scope, values, report)
        created = await conn.fetchval(
            """INSERT INTO weather_observations
               (tenant_id,field_id,station_id,obs_date,tmin_c,tmax_c,rainfall_mm,solar_rad_mj,source,created_at)
               SELECT d.tenant_id,f.field_id,d.device_id,$4::date,$5,$6,$7,$8,
                      'station_daily_v1',clock_timestamp()
                 FROM iot_devices d JOIN fields f ON f.field_id=d.field_id AND f.tenant_id=d.tenant_id
                WHERE d.tenant_id=$1::uuid AND f.field_id=$2 AND d.device_id=$3
                  AND d.type='weather_station'
                  AND d.created_at<=($4::date::timestamp AT TIME ZONE 'UTC')
               ON CONFLICT (station_id,obs_date) DO NOTHING RETURNING id""",
            *scope,
            *values,
        )
        if created is not None:
            return {"status": "created", "id": created}
        previous = await conn.fetchrow(
            """SELECT w.id,w.tmin_c,w.tmax_c,w.rainfall_mm,w.solar_rad_mj
                 FROM weather_observations w
                 JOIN iot_devices d ON d.tenant_id=w.tenant_id AND d.field_id=w.field_id
                       AND d.device_id=w.station_id
                 JOIN fields f ON f.tenant_id=w.tenant_id AND f.field_id=w.field_id
                WHERE w.tenant_id=$1::uuid AND w.field_id=$2 AND w.station_id=$3 AND w.obs_date=$4
                  AND w.source='station_daily_v1' AND d.type='weather_station'
                  AND d.created_at<=(w.obs_date::timestamp AT TIME ZONE 'UTC')""",
            *scope,
        )
        if previous is None or tuple(previous)[1:] != values:
            raise ArchiveRejected("station_not_bound_or_daily_conflict")
        return {"status": "duplicate", "id": previous["id"]}


async def _run(path, signature_path):
    import asyncpg

    conn = await asyncpg.connect(os.environ["STATION_DATABASE_URL"], timeout=8, command_timeout=10)
    try:
        return await import_station_archive(conn, path, signature_path)
    finally:
        await conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Import a signed station_daily_v1 or station_daily_pm_v1 UTC export"
    )
    parser.add_argument("report", type=Path)
    parser.add_argument("signature", type=Path)
    args = parser.parse_args()
    try:
        receipt = asyncio.run(_run(args.report, args.signature))
    except ModuleNotFoundError as exc:
        message = (
            "install services/weather-service/requirements-station.txt"
            if exc.name == "asyncpg"
            else "station_archive_unavailable"
        )
        print(message, file=sys.stderr)
        return 1
    except ArchiveRejected as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception:
        # A DSN, file path, DB diagnostic or driver exception may contain secrets.
        print("station_archive_unavailable", file=sys.stderr)
        return 1
    print(json.dumps(receipt))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
