#!/usr/bin/env python3
"""Backfill legacy soil_readings/device_telemetry into soil_observations.

soil_readings keys are derived from the immutable legacy row identity; device_telemetry
keys reuse v337 measurement_key or the legacy device/property/recorded_at identity so
a backfill after live ingestion does not count a forwarded reading twice. The script is
restart-safe, tenant-scoped, batchable and records checkpoints in v157.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
from dataclasses import dataclass
from datetime import UTC
from uuid import UUID

import asyncpg


@dataclass
class Stats:
    scanned: int = 0
    inserted: int = 0
    # RECONCILIATION-CURSOR-SKIPS-ROWS-THAT-BECOME-ELIGIBLE-01: separate counters, not
    # one. `scanned - inserted` cannot tell a row that was written down from a row that
    # vanished, and that is exactly the difference this slice exists to make visible.
    deferred: int = 0
    reexamined: int = 0
    resolved: int = 0
    conflicts: int = 0  # a second value at one instant: kept as sent, never an observation


SOIL_READING_PROPERTIES = (
    ("soil_moisture", "moisture_pct", "%"),
    ("soil_temperature", "temperature_c", "degC"),
    ("ph", "ph", "pH"),
    ("ec", "ec_ds_m", "dS/m"),
    ("nitrogen", "nitrogen_mg_kg", "mg/kg"),
    ("phosphorus", "phosphorus_mg_kg", "mg/kg"),
    ("potassium", "potassium_mg_kg", "mg/kg"),
    ("organic_matter", "organic_matter_pct", "%"),
)
# JSONB-PARAMETER-TYPE-UNDETERMINABLE-ON-LIVE-PG-01. `jsonb_build_object` takes
# `anyelement`, so a bare `$n` inside it has no inferable type and PostgreSQL refuses
# to PREPARE the statement: `IndeterminateDatatypeError: could not determine data type
# of parameter`. Both arms carried this since the script was written, and nothing
# caught it because nothing runs this script against a live database — the gap record
# says so in as many words: no worker, no scheduler, no workflow calls it. The offline
# witness could not catch it either: its connection double never PREPAREs anything.
# Found by the live acceptance added for RECONCILIATION-CURSOR-SKIPS-ROWS-THAT-BECOME-
# ELIGIBLE-01, on the first run that reached a real server. The `::bigint` cast is the
# whole fix; the legacy ids are BIGSERIAL in both source tables.
TELEMETRY_MAP = {
    "soil_moisture": ("soil_moisture", "%"),
    "soil_temperature": ("soil_temperature", "degC"),
    "soil_temp": ("soil_temperature", "degC"),
    "soil_ec": ("ec", "dS/m"),
    "soil_ph": ("ph", "pH"),
}


async def _set_tenant(conn, tenant_id: str) -> None:
    await conn.execute("SELECT set_config('app.current_tenant', $1, false)", tenant_id)


# ── RECONCILIATION-CURSOR-SKIPS-ROWS-THAT-BECOME-ELIGIBLE-01 ────────────────────
# `last_source_id` is a single high-water mark over a FILTERED stream. Every row the
# scan or the loop skips for a reason that can later disappear — a device with no
# field, a sensor type with no mapping — is passed by the mark as soon as any later
# eligible row in the same batch raises it, and no round returns to it.
#
# The mark is not the thing to fix. One that refuses to pass an unresolved row stalls
# the whole backfill on the first sensor type nobody will ever map: progress becomes
# impossible, which is the defect class closed in #1026. So the mark keeps advancing
# and what it passed is written down, with its reason, and re-examined on every run.
DEFERRAL_REASONS = ("device_field_unbound", "device_not_registered", "sensor_type_unmapped")


async def _defer(conn, source: str, tenant_id: str, source_id: int, reason: str) -> None:
    """Record a passed-over row, or note that it was examined again and still is not
    processable. `examinations` is the honest counter: a deferral seen fifty times with
    the same reason is an operator signal, not a silent retry."""
    if reason not in DEFERRAL_REASONS:  # the CHECK in v231 says the same thing in SQL
        raise ValueError(f"unknown deferral reason {reason!r}")
    await conn.execute(
        """INSERT INTO soil_reconciliation_deferrals(source_name,tenant_id,source_id,reason)
           VALUES ($1,$2::uuid,$3,$4)
           ON CONFLICT (source_name,tenant_id,source_id) DO UPDATE SET
             reason=EXCLUDED.reason,
             last_examined_at=NOW(),
             examinations=soil_reconciliation_deferrals.examinations+1""",
        source,
        tenant_id,
        source_id,
        reason,
    )


async def _resolve_deferral(conn, source: str, tenant_id: str, source_id: int) -> None:
    """Mark a deferral processed. The row is KEPT — deleting it would make a clean
    table mean both "nothing was ever deferred" and "everything was quietly dropped"."""
    await conn.execute(
        """UPDATE soil_reconciliation_deferrals
           SET resolved_at=NOW(), last_examined_at=NOW(),
               examinations=examinations+1
           WHERE source_name=$1 AND tenant_id=$2::uuid AND source_id=$3
             AND resolved_at IS NULL""",
        source,
        tenant_id,
        source_id,
    )


async def _open_deferrals(conn, source: str, tenant_id: str, limit: int) -> list[int]:
    rows = await conn.fetch(
        """SELECT source_id FROM soil_reconciliation_deferrals
           WHERE source_name=$1 AND tenant_id=$2::uuid AND resolved_at IS NULL
           ORDER BY source_id LIMIT $3""",
        source,
        tenant_id,
        limit,
    )
    return [row["source_id"] for row in rows]


async def reconcile_soil_readings(conn, tenant_id: str, batch: int) -> Stats:
    await _set_tenant(conn, tenant_id)
    checkpoint = (
        await conn.fetchval(
            "SELECT COALESCE(last_source_id,0) FROM soil_reconciliation_checkpoints WHERE source_name='soil_readings' AND tenant_id=$1::uuid",
            tenant_id,
        )
        or 0
    )
    rows = await conn.fetch(
        """SELECT id, field_id, sensor_id, depth_cm, moisture_pct, temperature_c, ph,
                  ec_ds_m, nitrogen_mg_kg, phosphorus_mg_kg, potassium_mg_kg,
                  organic_matter_pct, quality, recorded_at
           FROM soil_readings
           WHERE tenant_id=$1::uuid AND id>$2
           ORDER BY id LIMIT $3""",
        tenant_id,
        checkpoint,
        batch,
    )
    stats = Stats(scanned=len(rows))
    last_id = checkpoint
    fields: set[str] = set()
    for row in rows:
        last_id = max(last_id, row["id"])
        fields.add(row["field_id"])
        for prop, column, unit in SOIL_READING_PROPERTIES:
            value = row[column]
            if value is None:
                continue
            result = await conn.execute(
                """INSERT INTO soil_observations(
                       observation_id, contract_version, tenant_id, field_id, property,
                       value_json, unit, depth_from_cm, depth_to_cm, observed_at, received_at,
                       source_type, source_id, procedure_id, quality_status, quality_flags,
                       confidence, idempotency_key, provenance)
                   VALUES ($1,'soil-observation.v1',$2::uuid,$3,$4,to_jsonb($5::numeric),$6,
                           0,$7,$8,$8,'sensor',$9,'legacy_soil_readings_backfill',$10,'[]'::jsonb,
                           0.65,$11,jsonb_build_object('legacy_table','soil_readings','legacy_id',$12::bigint))
                   ON CONFLICT (tenant_id,idempotency_key) DO NOTHING""",
                f"obs_legacy_sr_{row['id']}_{prop}",
                tenant_id,
                row["field_id"],
                prop,
                value,
                unit,
                float(row["depth_cm"] or 30),
                row["recorded_at"],
                row["sensor_id"],
                "accepted" if row["quality"] == "good" else "suspect",
                f"soil_readings:{row['id']}:{prop}",
                row["id"],
            )
            stats.inserted += int(result.endswith("1"))
    for field_id in fields:
        await conn.execute(
            """INSERT INTO soil_profile_projection_jobs(tenant_id,field_id,reason)
               VALUES($1::uuid,$2,'historical_reconciliation')
               ON CONFLICT(tenant_id,field_id) WHERE status IN ('pending','running','retry')
               DO UPDATE SET available_at=NOW(), updated_at=NOW()""",
            tenant_id,
            field_id,
        )
    await conn.execute(
        """INSERT INTO soil_reconciliation_checkpoints(source_name,tenant_id,last_source_id,rows_scanned,rows_inserted,last_run_at)
           VALUES ('soil_readings',$1::uuid,$2,$3,$4,NOW())
           ON CONFLICT(source_name,tenant_id) DO UPDATE SET
             last_source_id=EXCLUDED.last_source_id,
             rows_scanned=soil_reconciliation_checkpoints.rows_scanned+EXCLUDED.rows_scanned,
             rows_inserted=soil_reconciliation_checkpoints.rows_inserted+EXCLUDED.rows_inserted,
             last_run_at=NOW(), last_error=NULL, updated_at=NOW()""",
        tenant_id,
        last_id,
        stats.scanned,
        stats.inserted,
    )
    return stats


# The eligibility predicate that used to live in the WHERE clause (`d.field_id IS NOT
# NULL`) is gone, and the JOIN is now LEFT: a row must be SEEN to be recorded, and an
# INNER JOIN hides telemetry whose device was never registered at all. Both passes read
# the same shape so one row-level model decides eligibility, not two.
_TELEMETRY_COLUMNS = """SELECT t.telemetry_id,t.device_id,t.sensor_type,t.value,t.unit,t.recorded_at,t.received_at,
                  d.device_id AS joined_device_id,
                  COALESCE(to_jsonb(t)->>'field_id', d.field_id) AS field_id,
                  to_jsonb(t)->>'measurement_key' AS measurement_key
           FROM device_telemetry t LEFT JOIN iot_devices d ON d.device_id=t.device_id"""


def live_bridge_idempotency_key(device_id: str, property_name: str, observed_at) -> str:
    """The key the live platform bridge gives this reading, so a backfill does not re-add it.

    Mirrors ``services/sahool-platform/api/soil_evidence_bridge.py::idempotency_key`` for a
    legacy depth-less reading. v337 keys are reused directly from the raw row.
    The old ``device_telemetry:<id>:<prop>`` key never matched the live key, so running the
    backfill after live ingestion wrote every forwarded reading a second time. Parity is
    pinned by ``tests_v9/test_telemetry_backfill_key_parity.py``; a mirror rather than an
    import because this operator script must not depend on the platform package or httpx.
    """
    raw = f"{device_id}|{property_name}|{observed_at.astimezone(UTC).isoformat()}"
    return f"dev_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:48]}"


async def _process_telemetry_row(
    conn, tenant_id: str, row, stats: Stats, fields: set
) -> str | None:
    """Insert the observation, or return the reason this row is not processable yet.

    One function for both passes. Two copies of this decision would drift, and the
    forward scan and the re-examination would then disagree about what "eligible"
    means — the failure mode that makes a ledger worse than no ledger.
    """
    if row["joined_device_id"] is None:
        return "device_not_registered"
    if row["field_id"] is None:
        return "device_field_unbound"
    if (row["measurement_key"] or "").startswith("dup_"):
        # soil_evidence_bridge.conflict_key: a second value for a reading already recorded. It
        # never becomes an observation, so it waits for nothing: counted, not deferred.
        stats.conflicts += 1
        return None
    mapping = TELEMETRY_MAP.get(row["sensor_type"])
    if not mapping:
        return "sensor_type_unmapped"
    prop, default_unit = mapping
    fields.add(row["field_id"])
    result = await conn.execute(
        """INSERT INTO soil_observations(
               observation_id,contract_version,tenant_id,field_id,property,value_json,unit,
               depth_from_cm,depth_to_cm,observed_at,received_at,source_type,source_id,
               procedure_id,quality_status,quality_flags,confidence,idempotency_key,provenance,
               calibration_id)
           SELECT $1,'soil-observation.v1',$2::uuid,$3,$4,to_jsonb($5::numeric),$6,
                  COALESCE((raw->>'depth_from_cm')::numeric,0),
                  COALESCE((raw->>'depth_to_cm')::numeric,30),$7,$8,
                  'sensor',$9,'device_telemetry_backfill','suspect',
                  CASE WHEN raw->>'depth_from_cm' IS NULL
                       THEN '["depth_unknown","calibration_unknown"]'::jsonb
                       ELSE '["calibration_unknown"]'::jsonb END,
                  0.60,COALESCE(raw->>'measurement_key',$10),
                  jsonb_strip_nulls(jsonb_build_object(
                      'legacy_table','device_telemetry','legacy_id',$11::bigint,
                      'channel_id',raw->>'channel_id','message_id',raw->>'message_id',
                      'recorded_at_declared',raw->'recorded_at_declared')),
                  raw->>'calibration_id'
           FROM (SELECT to_jsonb(t) AS raw FROM device_telemetry t
                 WHERE t.tenant_id=$2::uuid AND t.telemetry_id=$11::bigint) source
           ON CONFLICT DO NOTHING""",
        f"obs_legacy_dt_{row['telemetry_id']}_{prop}",
        tenant_id,
        row["field_id"],
        prop,
        row["value"],
        row["unit"] or default_unit,
        row["recorded_at"],
        row["received_at"],
        row["device_id"],
        live_bridge_idempotency_key(row["device_id"], prop, row["recorded_at"]),
        row["telemetry_id"],
    )
    stats.inserted += int(result.endswith("1"))
    return None


async def reconcile_device_telemetry(conn, tenant_id: str, batch: int) -> Stats:
    await _set_tenant(conn, tenant_id)
    checkpoint = (
        await conn.fetchval(
            "SELECT COALESCE(last_source_id,0) FROM soil_reconciliation_checkpoints WHERE source_name='device_telemetry' AND tenant_id=$1::uuid",
            tenant_id,
        )
        or 0
    )
    stats = Stats()
    fields: set[str] = set()

    # ── Pass A: re-examine what earlier runs passed over ────────────────────────
    # Before scanning forward, ask whether the reasons recorded earlier have gone. This
    # is the whole point of the ledger: the cursor may pass an unresolved row, but only
    # because something else remembers it.
    deferred_ids = await _open_deferrals(conn, "device_telemetry", tenant_id, batch)
    if deferred_ids:
        for row in await conn.fetch(
            f"""{_TELEMETRY_COLUMNS}
           WHERE t.tenant_id=$1::uuid AND t.telemetry_id = ANY($2::bigint[])
           ORDER BY t.telemetry_id""",
            tenant_id,
            deferred_ids,
        ):
            stats.reexamined += 1
            reason = await _process_telemetry_row(conn, tenant_id, row, stats, fields)
            if reason is None:
                await _resolve_deferral(conn, "device_telemetry", tenant_id, row["telemetry_id"])
                stats.resolved += 1
            else:
                await _defer(conn, "device_telemetry", tenant_id, row["telemetry_id"], reason)

    # ── Pass B: scan forward ────────────────────────────────────────────────────
    rows = await conn.fetch(
        f"""{_TELEMETRY_COLUMNS}
           WHERE t.tenant_id=$1::uuid AND t.telemetry_id>$2
           ORDER BY t.telemetry_id LIMIT $3""",
        tenant_id,
        checkpoint,
        batch,
    )
    stats.scanned = len(rows)
    last_id = checkpoint
    for row in rows:
        last_id = max(last_id, row["telemetry_id"])
        reason = await _process_telemetry_row(conn, tenant_id, row, stats, fields)
        if reason is not None:
            await _defer(conn, "device_telemetry", tenant_id, row["telemetry_id"], reason)
            stats.deferred += 1
    for field_id in fields:
        await conn.execute(
            """INSERT INTO soil_profile_projection_jobs(tenant_id,field_id,reason)
               VALUES($1::uuid,$2,'historical_reconciliation')
               ON CONFLICT(tenant_id,field_id) WHERE status IN ('pending','running','retry')
               DO UPDATE SET available_at=NOW(), updated_at=NOW()""",
            tenant_id,
            field_id,
        )
    await conn.execute(
        """INSERT INTO soil_reconciliation_checkpoints(source_name,tenant_id,last_source_id,rows_scanned,rows_inserted,last_run_at)
           VALUES ('device_telemetry',$1::uuid,$2,$3,$4,NOW())
           ON CONFLICT(source_name,tenant_id) DO UPDATE SET
             last_source_id=EXCLUDED.last_source_id,
             rows_scanned=soil_reconciliation_checkpoints.rows_scanned+EXCLUDED.rows_scanned,
             rows_inserted=soil_reconciliation_checkpoints.rows_inserted+EXCLUDED.rows_inserted,
             last_run_at=NOW(), last_error=NULL, updated_at=NOW()""",
        tenant_id,
        last_id,
        stats.scanned,
        stats.inserted,
    )
    return stats


async def reconcile_batch(conn, tenant_id: str, batch: int) -> tuple[Stats, Stats]:
    """One atomic batch, one owner job per tenant, no cursor races across processes."""
    tenant = str(UUID(tenant_id))
    if not 1 <= batch <= 10000:
        raise ValueError("invalid_reconciliation_batch")
    async with conn.transaction():
        if not await conn.fetchval(
            """SELECT NOT EXISTS (
                   SELECT FROM pg_roles WHERE rolname IN (current_user, session_user)
                   AND (rolsuper OR rolbypassrls))
               AND row_security_active('public.soil_observations'::regclass)
               AND row_security_active('public.soil_reconciliation_checkpoints'::regclass)
               AND row_security_active('public.soil_profile_projection_jobs'::regclass)
               AND row_security_active('public.soil_reconciliation_deferrals'::regclass)"""
        ):
            raise PermissionError("restricted_soil_job_role_required")
        if not await conn.fetchval(
            "SELECT pg_try_advisory_xact_lock(hashtextextended('soil-reconcile:' || $1::text, 0))",
            tenant,
        ):
            raise RuntimeError("tenant_reconciliation_in_progress")
        old_tenant = await conn.fetchval("SELECT current_setting('app.current_tenant', true)")
        readings = await reconcile_soil_readings(conn, tenant, batch)
        telemetry = await reconcile_device_telemetry(conn, tenant, batch)
        await _set_tenant(conn, old_tenant or "")
        return readings, telemetry


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--batch", type=int, default=1000)
    args = ap.parse_args()
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise SystemExit("DATABASE_URL required")
    conn = await asyncpg.connect(dsn, statement_cache_size=0)
    try:
        sr, dt = await reconcile_batch(conn, args.tenant, args.batch)
        print({"soil_readings": sr.__dict__, "device_telemetry": dt.__dict__})
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
