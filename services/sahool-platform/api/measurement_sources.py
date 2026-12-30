"""Optional, local owner projections. Never treat a telemetry heartbeat as a measurement."""

import json
from datetime import UTC, datetime, time, timedelta

from core.canonical_field_state import _digest
from core.measurement_catalog import DERIVED_CODES, validate_reading

from api.optional_evidence import read_optional
from api.persisted_canonical_repositories import decode_jsonb
from api.soil_telemetry import UNIT_VWC_PCT, pick_latest_soil_moisture
from api.weather_automation import _CELL_LOCATION_BASIS, WEATHER_TTL_SECONDS, WeatherAutomation

_STATION = {"C1", "C4", "C5"}
_WEATHER = {"C2": "humidity_pct", "C3": "wind_speed_ms", "C6": "cloud_cover_pct"}
_SOIL = {"soil_moisture": "S1", "soil_temperature": "S2"}
AUTOMATIC_CODES = frozenset(_STATION | set(_WEATHER) | set(_SOIL.values()))


def effective_mode(code, mode, linked=False):
    # A manual-only channel never advertises an adapter, even on an older auto setting.
    if mode is None or mode == "auto":
        return "auto" if linked or code in AUTOMATIC_CODES or code in DERIVED_CODES else "manual"
    return mode


async def optional_source(conn, name, limitations, reader, *args):
    """A rolling schema deployment can lack an extension. Do not swallow permission errors."""
    try:
        return await read_optional(conn, name, limitations, reader, *args)
    except Exception as exc:
        if getattr(exc, "sqlstate", None) not in {"42P01", "42703"}:
            raise
        limitations.append(name + "_unavailable")
        return None


def checked(code, values, observed_at, now, ref, source):
    try:
        values = validate_reading(
            code, values, observed_at, now, ref, allow_derived=source == "derived"
        )
    except (ValueError, TypeError, ArithmeticError) as exc:
        return {"status": "stale" if str(exc) == "stale_reading" else "invalid"}
    return {
        "status": "available",
        "source": source,
        "values": values,
        "observed_at": observed_at.astimezone(UTC).isoformat(),
        "source_ref": ref,
    }


async def _daily_station(conn, inputs, now, pins=None):
    # The daily row must be complete (closed UTC day), not a single instantaneous sample.
    # station_daily_v1 reports signed UTC daily MJ/m². Legacy station rows have no unit proof.
    # Stations can report disjoint subsets. Select per channel, keeping both
    # temperatures from one report and one station. Do not sum co-located gauges.
    rows = await conn.fetch(
        """SELECT DISTINCT ON (ch.code) ch.code, w.id, w.obs_date, w.tmin_c, w.tmax_c,
                  w.rainfall_mm, w.solar_rad_mj
             FROM weather_observations w
             JOIN iot_devices d ON d.tenant_id=w.tenant_id AND d.field_id=w.field_id
                   AND d.type='weather_station' AND d.device_id=w.station_id
             CROSS JOIN LATERAL (VALUES
                 ('C1', w.tmin_c IS NOT NULL AND w.tmax_c IS NOT NULL),
                 ('C4', w.solar_rad_mj IS NOT NULL),
                 ('C5', w.rainfall_mm IS NOT NULL)) ch(code, present)
            WHERE w.tenant_id=$1::uuid AND w.field_id=$2 AND w.source IN ('station_daily_v1','station_daily_pm_v1')
              AND (NOT ($5::jsonb ? ch.code) OR w.station_id=($5::jsonb->ch.code->>'device_id'))
              AND ch.present AND w.obs_date < $3::date AND w.created_at <= $4
              AND d.created_at <= (w.obs_date::timestamp AT TIME ZONE 'UTC')
              AND w.created_at >= ((w.obs_date+1)::timestamp AT TIME ZONE 'UTC')
            ORDER BY ch.code, w.obs_date DESC, w.created_at DESC, w.id DESC""",
        inputs.scope.tenant_id,
        inputs.scope.field_id,
        now.astimezone(UTC).date(),
        now,
        json.dumps(pins or {}),
    )
    out = {}
    for row in rows:
        code = row["code"]
        at = datetime.combine(row["obs_date"] + timedelta(days=1), time.min, UTC)
        ref = f"weather_observations:{row['id']}"
        if code == "C1":
            values = {"min": float(row["tmin_c"]), "max": float(row["tmax_c"])}
        else:
            values = {"value": float(row["rainfall_mm" if code == "C5" else "solar_rad_mj"])}
        out[code] = checked(code, values, at, now, ref, "auto")
    return out


async def _weather(conn, inputs, now):
    if inputs.lat is None or inputs.lon is None:
        return {}
    row = await conn.fetchrow(
        """SELECT c.data_json, c.fetched_at
             FROM weather_automation_locations l
             JOIN weather_automation_cache c USING (location_key)
            WHERE l.field_id=$1 AND l.location_key=$2
              AND (l.registered_at IS NULL OR c.fetched_at>=l.registered_at)
              AND c.fetched_at <= $3 LIMIT 1""",
        inputs.scope.field_id,
        WeatherAutomation._key_str(inputs.lat, inputs.lon),
        now,
    )
    if not row:
        return {}
    invalid = {code: {"status": "invalid"} for code in _WEATHER}
    try:
        data = decode_jsonb(row["data_json"], {})
        if (
            not isinstance(data, dict)
            or data.get("source") != "weather-service"
            or data.get("location_basis") != _CELL_LOCATION_BASIS
            or data.get("quality_status") != "validated"
            or not isinstance(data.get("canonical_state_id"), str)
            or not data["canonical_state_id"].strip()
            or data.get("limitations")
            or not isinstance(data.get("missing_fields", []), list)
        ):
            return invalid
        at = datetime.fromisoformat(data["observed_at"])
        if at.utcoffset() is None or at > now:
            return invalid
        if (now - min(at, row["fetched_at"])).total_seconds() > WEATHER_TTL_SECONDS:
            return {code: {"status": "stale"} for code in _WEATHER}
    except (ValueError, TypeError, KeyError, OverflowError):
        return invalid
    ref = "weather:" + _digest(data["canonical_state_id"])
    return {
        code: checked(code, {"value": data[key]}, at, now, ref, "auto")
        for code, key in _WEATHER.items()
        if data.get(key) is not None and key not in data.get("missing_fields", [])
    }


async def _soil(conn, inputs, now, pins=None):
    rows = await conn.fetch(
        """SELECT DISTINCT ON (o.property) o.property, o.observation_id, o.observed_at,
                  o.value_json, o.unit, o.source_id, o.calibration_id, o.quality_status,
                  o.quality_flags='[]'::jsonb AS clean,
                  o.provenance->>'observed_at_source' AS timing,
                  o.provenance->>'ingest_path' AS ingest_path
             FROM soil_observations o
            WHERE o.tenant_id=$1::uuid AND o.field_id=$2 AND o.source_type='sensor' AND o.zone_id IS NULL
              AND o.property IN ('soil_temperature','soil_moisture') AND o.received_at<=$3
              AND (NOT ($4::jsonb ? o.property) OR
                (o.source_id=($4::jsonb->o.property->>'device_id')
                 AND o.calibration_id=($4::jsonb->o.property->>'certificate')
                 AND o.depth_from_cm=($4::jsonb->o.property->>'depth_from_cm')::numeric
                 AND o.depth_to_cm=($4::jsonb->o.property->>'depth_to_cm')::numeric))
              AND NOT EXISTS (SELECT 1 FROM soil_observation_supersessions s
                 WHERE s.tenant_id=o.tenant_id AND s.superseded_observation_id=o.observation_id)
            ORDER BY o.property, o.observed_at DESC, o.observation_id DESC""",
        inputs.scope.tenant_id,
        inputs.scope.field_id,
        now,
        json.dumps({prop: pins[k] for prop, k in _SOIL.items() if pins and k in pins}),
    )
    out = {}
    for row in rows:
        code = _SOIL[row["property"]]
        out[code] = {"status": "invalid"}
        if (
            row["quality_status"] != "accepted"
            or not row["clean"]
            or not all(
                str(row[k] or "").strip() for k in ("source_id", "calibration_id", "observation_id")
            )
            or row["ingest_path"] == "platform.devices.telemetry"
            or row["timing"] == "server_receipt"
        ):
            continue
        try:
            value = decode_jsonb(row["value_json"], None)
            if type(value) not in (float, int):
                continue
            if code == "S1":
                reading = pick_latest_soil_moisture(
                    [
                        {
                            "value": value,
                            "recorded_at": row["observed_at"],
                            "unit": row["unit"],
                            "device_id": row["source_id"],
                        }
                    ]
                )
                if not reading or reading.unit_kind != UNIT_VWC_PCT:
                    continue
                value = reading.value_pct
            elif row["unit"] not in ("degC", "°C"):
                continue
            out[code] = checked(
                code,
                {"value": value},
                row["observed_at"],
                now,
                "soil:" + _digest(str(row["observation_id"])),
                "auto",
            )
        except (ValueError, TypeError, ArithmeticError):
            continue
    return out


async def automatic_readings(conn, inputs, now, requested, limitations, pins=None):
    result = {}
    for codes, reader, source in (
        (_STATION, _daily_station, "station"),
        (set(_WEATHER), _weather, "weather_cell"),
        (set(_SOIL.values()), _soil, "soil_probes"),
    ):
        wanted = codes.intersection(requested)
        if not wanted:
            continue
        args = (inputs, now, pins) if pins and reader in (_daily_station, _soil) else (inputs, now)
        rows = await optional_source(conn, source, limitations, reader, *args)
        if rows is None:
            result.update({code: {"status": "unavailable"} for code in wanted})
        else:
            result.update({k: v for k, v in rows.items() if k in wanted})
    return result
