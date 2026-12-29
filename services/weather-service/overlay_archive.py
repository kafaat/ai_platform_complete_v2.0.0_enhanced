"""Import one provider-signed hourly forecast for one provisioned field.

Offline CLI. Set PYTHONPATH=.:services/sahool-platform and install the station
importer's asyncpg dependency. See docs/runbooks/weather-overlay-evidence-ar.md.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import math
import os
import re
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from uuid import UUID

from core.weather_overlay_pipeline import build_overlay_record

owner = import_module("services.weather-service.owner_commands.weather_signals")

# Explicit provider units. Missing channels stay unknown. A temperature mean
# is not an extremum. Only an hourly maximum/minimum can count towards heat/frost.
_CHANNELS = {
    "tmin_c": ("temp_min", -90, 65),
    "tmax_c": ("temp_max", -90, 65),
    "tmean_c": ("temp_avg", -90, 65),
    "rh_pct": ("humidity", 0, 100),
    "wind_ms": ("wind_speed", 0, 150),
    "delta_t_c": ("delta_t", 0, 65),
    "rain_mm": ("precip_sum", 0, 500),
}
_BINDING = {"tenant_id", "field_id", "source", "model", "geometry_sha256", "cells"}
_ID = re.compile(r"[A-Za-z0-9._:/+-]{1,128}")


def _decode(raw: bytes):
    def strict(items):
        data = dict(items)
        if len(data) != len(items):
            raise ValueError("duplicate_key")
        return data

    return json.loads(raw.decode("utf-8"), object_pairs_hook=strict)


def _object(data, keys):
    if not isinstance(data, dict) or set(data) != keys:
        raise ValueError("unexpected_forecast_fields")


def _read(path: Path, limit: int):
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("forecast_input_size")
    return data


def verify(raw: bytes, signature: bytes, key: bytes, binding: dict, now: datetime):
    """The trusted binding is provisioned separately from the signed packet."""
    if not 32 <= len(key) <= 4096 or not hmac.compare_digest(
        hmac.new(key, raw, "sha256").hexdigest().encode("ascii"), signature.strip()
    ):
        raise ValueError("invalid_forecast_signature")
    data = _decode(raw)
    _object(binding, _BINDING)
    _object(data, _BINDING | {"schema", "issued_at", "rows"})
    if data["schema"] != owner.SCHEMA or any(data[k] != v for k, v in binding.items()):
        raise ValueError("forecast_binding_mismatch")
    cells = binding["cells"]
    if (
        not isinstance(cells, list)
        or not 1 <= len(cells) <= 128
        or not all(
            isinstance(s, str) and _ID.fullmatch(s)
            for s in [*cells, binding["source"], binding["model"]]
        )
        or sorted(set(cells)) != cells
        or str(UUID(binding["tenant_id"])) != binding["tenant_id"]
        or not 1 <= len(binding["field_id"].strip()) <= 50
        or not re.fullmatch("[a-f0-9]{64}", binding["geometry_sha256"])
    ):
        raise ValueError("invalid_forecast_binding")
    issued = datetime.fromisoformat(data["issued_at"])
    if issued.tzinfo is None or not now - timedelta(hours=1) < issued <= now:
        raise ValueError("stale_forecast")
    issued = issued.astimezone(UTC)
    start = issued.replace(minute=0, second=0, microsecond=0)
    if not isinstance(data["rows"], list) or not 1 <= len(data["rows"]) <= 24 * len(cells):
        raise ValueError("invalid_grid_size")
    grid = {}
    for row in data["rows"]:
        if not isinstance(row, dict) or set(row) - _CHANNELS.keys() != {"hour", "cell"}:
            raise ValueError("invalid_forecast_row")
        hour = datetime.fromisoformat(row["hour"])
        cell = row["cell"]
        if (
            hour.tzinfo is None
            or hour.utcoffset() != timedelta(0)
            or hour != hour.replace(minute=0, second=0, microsecond=0)
            or not start <= hour < start + timedelta(hours=24)
        ):
            raise ValueError("invalid_forecast_hour")
        if cell not in cells or cell in grid.setdefault(hour, {}):
            raise ValueError("unexpected_or_duplicate_cell")
        series = {}
        for field, (alias, low, high) in _CHANNELS.items():
            if field not in row:
                continue
            value = row[field]
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or not low <= value <= high
            ):
                raise ValueError("invalid_forecast_value")
            series[alias] = value
        values = [series[k] for k in ("temp_min", "temp_avg", "temp_max") if k in series]
        if values != sorted(values) or not series:
            raise ValueError("inconsistent_forecast_row")
        grid[hour][cell] = series

    # Each eligible metric must cover all configured cells for its hour.
    # Incomplete cells cannot be silently dropped from an hourly average.
    prepared = []
    for hour, readings in sorted(grid.items()):
        if len(readings) != len(cells):
            raise ValueError("incomplete_forecast_grid")
        observed = set.intersection(*(set(r) for r in readings.values()))
        for cell, series in readings.items():
            prepared.append({"hour": hour, "cell_key": cell, **{k: series[k] for k in observed}})
    full = set.intersection(*(set(r) for r in prepared))
    overlay = build_overlay_record(binding["field_id"], binding["tenant_id"], prepared)
    complete = set(grid) == {start + timedelta(hours=i) for i in range(24)}
    for channel, required in (
        ("spray_suitability_score", {"wind_speed", "delta_t", "precip_sum"}),
        ("trafficability_score", {"precip_sum"}),
        ("disease_risk_score", {"humidity", "temp_avg"}),
    ):
        if not complete or not required <= full:
            overlay[channel] = None
    if not (
        overlay["heat_evaluable_hours"]
        or overlay["frost_evaluable_hours"]
        or any(
            overlay[k] is not None
            for k in ("spray_suitability_score", "trafficability_score", "disease_risk_score")
        )
    ):
        raise ValueError("no_evaluable_channel")
    evidence = {
        **binding,
        "schema": owner.SCHEMA,
        "issued_at": issued.isoformat(),
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        **{
            k: overlay[k]
            for k in ("hours_evaluated", "heat_evaluable_hours", "frost_evaluable_hours")
        },
    }
    return issued, evidence, overlay


async def ingest(conn, raw: bytes, signature: bytes, key: bytes, binding: dict) -> dict:
    async with conn.transaction():
        tenant, field = binding["tenant_id"], binding["field_id"]
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await owner.lock_field(conn, tenant, field)
        issued, evidence, scores = verify(
            raw, signature, key, binding, await conn.fetchval("SELECT clock_timestamp()")
        )
        version = await conn.fetchval(
            """SELECT geometry_version FROM fields
               WHERE tenant_id=$1::uuid AND field_id=$2 AND row_security_active('field_weather_overlay'::regclass)
                AND row_security_active('fields'::regclass)
                AND jsonb_typeof(geometry)='object'
                AND geometry->>'type' IN ('Polygon','MultiPolygon')
                AND encode(sha256(convert_to(geometry::text,'UTF8')),'hex')=$3""",
            tenant,
            field,
            binding["geometry_sha256"],
        )
        if version is None:
            raise ValueError("invalid_forecast_scope")
        result = await conn.execute(
            """INSERT INTO field_weather_overlay
                (tenant_id,field_id,time,grid_cells_count,spray_suitability_score,
                 disease_risk_score,trafficability_score,heat_stress_hours,
                 frost_risk_hours,forecast_evidence,field_geometry_version)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,CAST($10 AS jsonb),$11)
               ON CONFLICT (tenant_id,field_id,time) DO NOTHING""",
            tenant,
            field,
            issued,
            len(binding["cells"]),
            scores["spray_suitability_score"],
            scores["disease_risk_score"],
            scores["trafficability_score"],
            scores["heat_stress_hours"],
            scores["frost_risk_hours"],
            json.dumps(evidence),
            version,
        )
        duplicate = result == "INSERT 0 0"
        if duplicate and not await conn.fetchval(
            """SELECT forecast_evidence=CAST($4 AS jsonb) AND field_geometry_version=$5 FROM field_weather_overlay
               WHERE tenant_id=$1 AND field_id=$2 AND time=$3""",
            tenant,
            field,
            issued,
            json.dumps(evidence),
            version,
        ):
            raise ValueError("conflicting_forecast_revision")
        return {
            "status": "duplicate" if duplicate else "inserted",
            "source_sha256": evidence["source_sha256"],
        }


async def _run(packet: Path, signature: Path):
    import asyncpg

    source = _decode(_read(Path(os.environ["OVERLAY_BINDING_FILE"]), 65536))
    secret = _read(Path(os.environ["OVERLAY_HMAC_KEY_FILE"]), 4096)
    raw, sig = _read(packet, 2_000_000), _read(signature, 128)
    conn = await asyncpg.connect(os.environ["OVERLAY_DATABASE_URL"], timeout=10, command_timeout=20)
    try:
        return await ingest(conn, raw, sig, secret, source)
    finally:
        await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packet", type=Path)
    parser.add_argument("signature", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(_run(args.packet, args.signature))))
    except ModuleNotFoundError as exc:
        if exc.name == "asyncpg":
            raise SystemExit("install services/weather-service/requirements-station.txt") from None
        raise SystemExit("forecast import refused (ModuleNotFoundError)") from None
    except Exception as exc:
        raise SystemExit(f"forecast import refused ({type(exc).__name__})") from None
