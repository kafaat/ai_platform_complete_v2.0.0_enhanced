"""Optional, local owner projections. Never treat a telemetry heartbeat as a measurement."""

from datetime import UTC, datetime, time, timedelta

from core.canonical_field_state import _digest
from core.measurement_catalog import validate_reading

from api.optional_evidence import read_optional
from api.persisted_canonical_repositories import decode_jsonb
from api.soil_telemetry import UNIT_VWC_PCT, pick_latest_soil_moisture
from api.weather_automation import _CELL_LOCATION_BASIS, WEATHER_TTL_SECONDS, WeatherAutomation

_STATION = {"C1", "C4", "C5"}
_WEATHER = {"C2": "humidity_pct", "C3": "wind_speed_ms", "C6": "cloud_cover_pct"}
_SOIL = {"soil_moisture": "S1", "soil_temperature": "S2"}
AUTOMATIC_CODES = frozenset(_STATION | set(_WEATHER) | set(_SOIL.values()))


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


async def _daily_station(conn, inputs, now):
    # The daily row must be complete (closed UTC day), not a single instantaneous sample.
    # Never convert an unqualified MJ reading or a W/m² reading to daily MJ/m².
    row = await conn.fetchrow(
        """SELECT w.id, w.obs_date, w.tmin_c, w.tmax_c, w.rainfall_mm, w.solar_rad_mj,
                  d.metadata->>'solar_rad_unit' AS radiation_unit
             FROM weather_observations w
             JOIN iot_devices d ON d.tenant_id=w.tenant_id AND d.field_id=w.field_id
                   AND d.type='weather_station' AND d.device_id=w.station_id
            WHERE w.tenant_id=$1::uuid AND w.field_id=$2 AND w.source='station'
              AND w.obs_date < $3::date AND w.created_at <= $4
              AND d.created_at <= (w.obs_date::timestamp AT TIME ZONE 'UTC')
              AND w.created_at >= ((w.obs_date+1)::timestamp AT TIME ZONE 'UTC')
            ORDER BY w.obs_date DESC, w.created_at DESC, w.id DESC LIMIT 1""",
        inputs.scope.tenant_id,
        inputs.scope.field_id,
        now.astimezone(UTC).date(),
        now,
    )
    if not row:
        return {}
    at = datetime.combine(row["obs_date"] + timedelta(days=1), time.min, UTC)
    ref = f"weather_observations:{row['id']}"
    out = {}
    if row["tmin_c"] is not None and row["tmax_c"] is not None:
        out["C1"] = checked(
            "C1", {"min": float(row["tmin_c"]), "max": float(row["tmax_c"])}, at, now, ref, "auto"
        )
    for code, column in (("C5", "rainfall_mm"), ("C4", "solar_rad_mj")):
        if row[column] is not None:
            if code == "C4" and row["radiation_unit"] not in ("MJ/m2", "MJ/m²"):
                out[code] = {"status": "invalid"}
                continue
            out[code] = checked(code, {"value": float(row[column])}, at, now, ref, "auto")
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


async def _soil(conn, inputs, now):
    rows = await conn.fetch(
        """SELECT DISTINCT ON (o.property) o.property, o.observation_id, o.observed_at,
                  o.value_json, o.unit, o.source_id, o.calibration_id, o.quality_status,
                  o.quality_flags='[]'::jsonb AS clean,
                  o.provenance->>'observed_at_source' AS timing,
                  o.provenance->>'ingest_path' AS ingest_path
             FROM soil_observations o
            WHERE o.tenant_id=$1::uuid AND o.field_id=$2 AND o.source_type='sensor' AND o.zone_id IS NULL
              AND o.property IN ('soil_temperature','soil_moisture') AND o.received_at<=$3
              AND NOT EXISTS (SELECT 1 FROM soil_observation_supersessions s
                 WHERE s.tenant_id=o.tenant_id AND s.superseded_observation_id=o.observation_id)
            ORDER BY o.property, o.observed_at DESC, o.observation_id DESC""",
        inputs.scope.tenant_id,
        inputs.scope.field_id,
        now,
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


async def automatic_readings(conn, inputs, now, requested, limitations):
    result = {}
    for codes, reader, source in (
        (_STATION, _daily_station, "station"),
        (set(_WEATHER), _weather, "weather_cell"),
        (set(_SOIL.values()), _soil, "soil_probes"),
    ):
        wanted = codes.intersection(requested)
        if not wanted:
            continue
        rows = await optional_source(conn, source, limitations, reader, inputs, now)
        if rows is None:
            result.update({code: {"status": "unavailable"} for code in wanted})
        else:
            result.update({k: v for k, v in rows.items() if k in wanted})
    return result
