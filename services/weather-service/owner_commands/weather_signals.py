"""The weather-service owns replacement, scope, ordering and expiry of field signals."""

from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING

from shared.owner_calls import owner_db

if TYPE_CHECKING:
    from asyncpg import Connection

SCHEMA = "field_grid_hourly.v1"


async def lock_field(conn: Connection, tenant: str, field: str) -> None:
    # A separate statement gives the next statement a fresh snapshot after contention.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        json.dumps(["weather_signals", tenant, field]),
    )


async def replace(
    conn: Connection,
    tenant: str,
    field: str,
    signals: list[dict],
    ttl_hours: int,
    *,
    issuance: datetime | None,
    evidence: dict | None,
) -> int:
    """Serialize concurrent workers. A verified revision replaces its entire previous set."""
    types = [s["signal_type"] for s in signals]
    if (
        len(set(types)) != len(types)
        or ttl_hours < 1
        or any((str(s["tenant_id"]), s["field_id"]) != (tenant, field) for s in signals)
    ):
        raise ValueError("invalid_signal_batch")
    async with conn.transaction():
        await lock_field(conn, tenant, field)
        if evidence is not None:
            if evidence["schema"] != SCHEMA or issuance is None:
                raise ValueError("forecast_evidence_missing")
            # A worker can be holding the previous read after a newer import. The
            # import takes the same advisory lock. Never publish through a changed
            # field boundary, even when that field identifier is unchanged.
            latest = await conn.fetchrow(
                """SELECT o.time, o.forecast_evidence=CAST($3 AS jsonb) AS same_source,
                          o.time > clock_timestamp() - INTERVAL '1 hour'
                          AND encode(sha256(convert_to(f.geometry::text,'UTF8')), 'hex')=$4 AS fresh
                   FROM field_weather_overlay o LEFT JOIN fields f
                     ON f.tenant_id=o.tenant_id AND f.field_id=o.field_id
                   WHERE o.tenant_id=$1::uuid AND o.field_id=$2 AND o.time<=clock_timestamp()
                   ORDER BY o.time DESC LIMIT 1""",
                tenant,
                field,
                json.dumps(evidence),
                evidence["geometry_sha256"],
            )
            if not latest or latest["time"] != issuance or not latest["same_source"]:
                return 0
            await owner_db(conn).execute(
                """DELETE FROM weather_signals
                   WHERE tenant_id=$1 AND field_id=$2 AND payload->>'overlay_source'=$3
                     AND valid_until>clock_timestamp()""",
                tenant,
                field,
                SCHEMA,
            )
            if not latest["fresh"]:
                return 0
        else:
            # Compatibility for explicitly evaluated in-process records. Unknown
            # persisted legacy rows are never converted into evaluated records.
            await owner_db(conn).execute(
                """DELETE FROM weather_signals
                   WHERE tenant_id=$1 AND field_id=$2 AND signal_type = ANY($3::text[])
                     AND time > NOW() - INTERVAL '1 hour'
                     AND payload->>'overlay_source' IS DISTINCT FROM $4""",
                tenant,
                field,
                types,
                SCHEMA,
            )
        for record in signals:
            payload = dict(record["payload"])
            if evidence is not None:
                payload.update(overlay_source=SCHEMA, forecast=evidence)
            await owner_db(conn).execute(
                """INSERT INTO weather_signals
                   (tenant_id,field_id,signal_type,confidence_score,time,valid_until,payload)
                   VALUES ($1,$2,$3,$4,coalesce($5::timestamptz,now()),
                          least(now()+make_interval(hours=>$6::int),
                                $5::timestamptz+INTERVAL '1 hour'), CAST($7 AS jsonb))""",
                tenant,
                field,
                record["signal_type"],
                record["confidence_score"],
                issuance,
                ttl_hours,
                json.dumps(payload, allow_nan=False),
            )
    return len(signals)
