"""The weather-service owns replacement, scope, ordering and expiry of field signals."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid4, uuid5

from shared.owner_calls import owner_db

if TYPE_CHECKING:
    from asyncpg import Connection

SCHEMA = "field_grid_hourly.v1"


# Check again after taking the per-field lock. A newer issue may have arrived
# while this batch waited, including one that produces no signal at all.
_LATEST_ISSUE_SQL = (
    "SELECT o.time, o.forecast_evidence, o.field_geometry_version, o.forecast_source, "
    "o.field_geometry_version = f.geometry_version AS same_boundary "
    "FROM field_weather_overlay o LEFT JOIN fields f "
    "ON f.tenant_id=o.tenant_id AND f.field_id=o.field_id "
    "WHERE o.tenant_id = $1 AND o.field_id = $2 "
    "AND o.time <= statement_timestamp() AND o.time > statement_timestamp() - INTERVAL '1 hour' "
    "ORDER BY o.time DESC LIMIT 1"
)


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
    overlay: dict | None = None,
    reader: Connection | None = None,
    cleanup_before: datetime | None = None,
) -> int | None:
    """Replace one field under a lock. A stale reader cannot retire a newer issue."""
    if (
        len({s["signal_type"] for s in signals}) != len(signals)
        or ttl_hours < 1
        or any((str(s["tenant_id"]), s["field_id"]) != (tenant, field) for s in signals)
        or (cleanup_before is not None and (signals or issuance or evidence))
    ):
        raise ValueError("invalid_signal_batch")
    if evidence is not None:
        if evidence["schema"] != SCHEMA or issuance is None:
            raise ValueError("forecast_evidence_missing")
        # The import has already verified the geometry digest. Compare its
        # database version under the same field lock without granting the
        # scheduler access to the polygon or giving writer roles read access.
        reader = conn if reader is None else reader
    overlay = overlay or {}
    issued, tenant_id, field_id = issuance, tenant, field
    types = [s["signal_type"] for s in signals]
    # An issue is immutable for one field boundary. A new boundary is a new
    # event but cannot extend the original forecast horizon.
    if issued is not None:
        if issued.tzinfo is None:
            raise ValueError("weather issue time must have a time zone")
        issue_key = [
            tenant_id,
            field_id,
            issued.astimezone(UTC).isoformat(),
            overlay.get("forecast_source"),
        ]
        if overlay.get("field_geometry_version") is not None:
            issue_key.append(overlay["field_geometry_version"])
        ids = [
            uuid5(
                NAMESPACE_URL,
                "urn:sahool:weather:" + json.dumps([*issue_key, kind], separators=(",", ":")),
            )
            for kind in types
        ]
    else:
        # Older callers without issue metadata retain replacement semantics.
        ids = [uuid4() for _ in types]
    version = overlay.get("field_geometry_version")
    invalid = False
    async with conn.transaction():
        await lock_field(conn, tenant, field)
        if issued is not None:
            if reader is not None:
                async with reader.transaction():
                    await reader.execute(
                        "SELECT set_config('app.current_tenant', $1, true)", tenant
                    )
                    latest = await reader.fetchrow(_LATEST_ISSUE_SQL, tenant, field)
                if not latest or latest["time"] != issued:
                    return 0 if evidence is not None else None
                source = latest["forecast_evidence"]
                if isinstance(source, str):
                    source = json.loads(source)
                if (
                    source != evidence
                    or latest["field_geometry_version"] != version
                    or latest["forecast_source"] != overlay.get("forecast_source")
                ):
                    return 0 if evidence is not None else None
                invalid = latest["same_boundary"] is not True
            elif not await conn.fetchval(
                "SELECT $1::timestamptz <= statement_timestamp() AND "
                "$1 > statement_timestamp() - INTERVAL '1 hour'",
                issued,
            ):
                return 0
        if evidence is not None:
            await owner_db(conn).execute(
                """DELETE FROM weather_signals
                   WHERE tenant_id=$1 AND field_id=$2 AND payload->>'overlay_source'=$3
                     AND valid_until>clock_timestamp() AND id <> ALL($4::uuid[])""",
                tenant,
                field,
                SCHEMA,
                [] if invalid else ids,
            )
        else:
            # Keep warnings with unknown denominators only on the same boundary.
            unknown = [
                kind
                for kind, metric in (
                    ("frost_imminent", "frost_evaluable_hours"),
                    ("heat_stress", "heat_evaluable_hours"),
                )
                if not invalid and issued is not None and (overlay.get(metric) or 0) <= 0
            ]
            await owner_db(conn).execute(
                """DELETE FROM weather_signals WHERE tenant_id = $1 AND field_id = $2
                AND payload->>'producer' = 'weather-signal-engine'
                AND valid_until > statement_timestamp() AND id <> ALL($4::uuid[])
                AND NOT (signal_type = ANY($7::text[]) AND
                (payload->>'field_geometry_version') IS NOT DISTINCT FROM $8::text)
                AND ($5::boolean OR (payload->>'forecast_issued_at' IS NULL
                AND signal_type = ANY($3::text[])))
                AND ($6::timestamptz IS NULL OR (payload->>'forecast_issued_at')::timestamptz <= $6)""",
                tenant,
                field,
                types,
                [] if invalid else ids,
                issued is not None or cleanup_before is not None,
                cleanup_before,
                unknown,
                str(version) if version is not None else None,
            )
        if invalid:
            return 0 if evidence is not None else None
        for record, signal_id in zip(signals, ids, strict=True):
            payload = dict(record["payload"])
            if evidence is not None:
                payload.update(overlay_source=SCHEMA, forecast=evidence)
            else:
                payload["producer"] = "weather-signal-engine"
            if issued is not None:
                payload["forecast_issued_at"] = issued.astimezone(UTC).isoformat()
                payload["forecast_source"] = overlay.get("forecast_source")
                payload["field_geometry_version"] = version
            await owner_db(conn).execute(
                """INSERT INTO weather_signals
                   (tenant_id,field_id,signal_type,confidence_score,time,valid_until,payload,id)
                   VALUES ($1,$2,$3,$4,now(),
                           coalesce($5::timestamptz,now())+make_interval(hours=>$6::int),
                           CAST($7 AS jsonb),$8)
                   ON CONFLICT (id) DO NOTHING""",
                tenant,
                field,
                record["signal_type"],
                record["confidence_score"],
                issuance,
                1 if evidence is not None else ttl_hours,
                json.dumps(payload, allow_nan=False),
                signal_id,
            )
    return len(signals)
