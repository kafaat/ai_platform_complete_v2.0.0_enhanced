"""Durable canonical soil evidence and snapshot persistence."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from jsonb_values import decode_observation_row

from shared.contracts.soil import SoilObservation, SoilProfileSnapshot
from shared.contracts.soil.observation import LAB_EC_PROPERTIES_BY_METHOD, PLATFORM_LAB_PROCEDURE

logger = logging.getLogger(__name__)


class SoilIngestConflict(ValueError):
    """An ingest key already identifies a different or incomplete measurement."""


async def ingest_retry_ids(
    conn, observations: list[SoilObservation], base_key: str, *, check_observed_at: bool
) -> list[str] | None:
    """Check the complete property set and semantic payload, ignoring generated IDs."""
    properties = (
        "soil_temperature",
        "soil_moisture",
        "ph",
        "ec",
        "nitrogen",
        "phosphorus",
        "potassium",
    )
    rows = await conn.fetch(
        """
        SELECT observation_id, idempotency_key, field_id, property, value_json, unit,
               depth_from_cm, depth_to_cm, observed_at, source_type, source_id
        FROM soil_observations
        WHERE tenant_id=$1::uuid AND idempotency_key = ANY($2::text[])
        """,
        observations[0].tenant_id,
        [f"{base_key}:{name}" for name in properties],
    )
    if not rows:
        return None
    # Rows are unique by key, not by property: a canonical observation may hold
    # "<base>:ph" with another property, and must not answer this retry.
    by_key = {row["idempotency_key"]: row for row in rows}
    if set(by_key) != {item.idempotency_key for item in observations}:
        raise SoilIngestConflict("soil_ingest_idempotency_conflict")
    ids = []
    for item in observations:
        row = by_key[item.idempotency_key]
        if not stored_observation_matches(row, item, check_observed_at=check_observed_at):
            raise SoilIngestConflict("soil_ingest_idempotency_conflict")
        ids.append(row["observation_id"])
    return ids


def _as_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


#: What an operation did, not what the soil is: such a row enters no soil profile.
SEED_PLACEMENT_PROPERTY = "sowing_depth"


def stored_observation_matches(
    row, item: SoilObservation, *, check_observed_at: bool = True
) -> bool:
    """Whether a stored row is the same measurement as ``item`` (generated IDs ignored).

    Pure so that both the wide-ingest retry path and the canonical duplicate path decide
    "same reading" with one rule: property, field, value, unit, depth, source and (when
    asked) observed_at.
    """
    value = row["value_json"]
    value = json.loads(value) if isinstance(value, str) else value

    # PostgreSQL's existing depth columns are NUMERIC(8,2): compare both bounds at that
    # precision, so a fractional depth (e.g. a SoilGrids 7.125 cm start) still matches.
    # A float depth is bound by asyncpg as its exact binary value, and PostgreSQL rounds
    # that value: 15.995 is 15.99499999... and is stored as 15.99. Decimal(depth) is that
    # same exact value; Decimal(str(depth)) would round the text "15.995" to 16.00 instead
    # (measured on PostgreSQL 16.15 for 5.005, 2.675, 0.015, 15.995 and 1.005). A Decimal
    # read back from the column passes through unchanged.
    def column(depth) -> Decimal:
        return Decimal(depth).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)

    return not (
        row["property"] != item.property
        or row["field_id"] != item.field_id
        or value != item.value
        or row["unit"] != item.unit
        or column(row["depth_from_cm"]) != column(item.depth_from_cm)
        or column(row["depth_to_cm"]) != column(item.depth_to_cm)
        or row["source_type"] != item.source_type.value
        or row["source_id"] != item.source_id
        or (check_observed_at and _as_utc(row["observed_at"]) != _as_utc(item.observed_at))
    )


def is_legacy_lab_publication(row) -> bool:
    """A lab row the platform published before it sent the lab's own measurement time.

    Those rows carry the publish instant as ``observed_at``; the platform's workflow marks
    every newer lab publication with ``observed_at_source``. Only for such a legacy row may a
    replay of the same value under the same key differ in ``observed_at``.
    """
    provenance = row.get("provenance") if hasattr(row, "get") else None
    provenance = json.loads(provenance) if isinstance(provenance, str) else provenance
    return (
        row.get("source_type") == "laboratory"
        and isinstance(provenance, dict)
        and provenance.get("workflow_status") == "published"
        and "observed_at_source" not in provenance
    )


async def load_observation_by_key(pool, tenant_id: str, idempotency_key: str):
    """The stored row an idempotency key already names in this tenant, or ``None``."""
    async with tenant_transaction(pool, tenant_id) as conn:
        return await conn.fetchrow(
            """
            SELECT observation_id, idempotency_key, field_id, property, value_json, unit,
                   depth_from_cm, depth_to_cm, observed_at, source_type, source_id, provenance
            FROM soil_observations
            WHERE tenant_id=$1::uuid AND idempotency_key=$2
            """,
            tenant_id,
            idempotency_key,
        )


async def _tenant_tx(conn, tenant_id: str):
    tx = conn.transaction()
    await tx.start()
    await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
    return tx


@asynccontextmanager
async def tenant_transaction(pool, tenant_id: str):
    """One RLS-scoped transaction; also rolls back on cancellation/context failure."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            yield conn


async def persist_observation(pool, observation: SoilObservation) -> bool:
    async with tenant_transaction(pool, observation.tenant_id) as conn:
        return await persist_observation_in_transaction(conn, observation)


async def persist_observation_in_transaction(conn, observation: SoilObservation) -> bool:
    """Append evidence and its projection job using the caller's tenant transaction."""
    result = await conn.execute(
        """
        INSERT INTO soil_observations (
            observation_id, contract_version, tenant_id, field_id, zone_id,
            property, value_json, unit, depth_from_cm, depth_to_cm,
            observed_at, received_at, source_type, source_id, procedure_id,
            calibration_id, quality_status, quality_flags, confidence,
            idempotency_key, provenance
        ) VALUES (
            $1,$2,$3::uuid,$4,$5,$6,$7::jsonb,$8,$9,$10,$11,$12,$13,$14,$15,
            $16,$17,$18::jsonb,$19,$20,$21::jsonb
        )
        ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
        """,
        observation.observation_id,
        observation.contract_version,
        observation.tenant_id,
        observation.field_id,
        observation.zone_id,
        observation.property,
        json.dumps(observation.value),
        observation.unit,
        observation.depth_from_cm,
        observation.depth_to_cm,
        observation.observed_at,
        observation.received_at,
        observation.source_type.value,
        observation.source_id,
        observation.procedure_id,
        observation.calibration_id,
        observation.quality_status.value,
        json.dumps(observation.quality_flags),
        observation.confidence,
        observation.idempotency_key,
        json.dumps(observation.provenance),
    )
    if result.endswith("1"):
        if observation.supersedes_observation_id:
            linked = await conn.fetchval(
                """
                INSERT INTO soil_observation_supersessions (
                    tenant_id, superseded_observation_id, replacement_observation_id, reason
                )
                SELECT $1::uuid, old.observation_id, new.observation_id, $4
                FROM soil_observations old
                JOIN soil_observations new ON new.observation_id = $3
                WHERE old.observation_id = $2
                  AND old.tenant_id = $1::uuid AND new.tenant_id = $1::uuid
                  AND old.field_id = new.field_id
                  AND (
                    (old.property = new.property
                     AND old.procedure_id IS DISTINCT FROM $6::text
                     AND new.procedure_id IS DISTINCT FROM $6::text)
                    OR (
                      old.source_type = 'laboratory' AND new.source_type = 'laboratory'
                      AND old.procedure_id = $6 AND new.procedure_id = $6
                      AND old.source_id = new.source_id
                      AND (
                        old.property = new.property
                        OR (
                          (old.property = ANY($5::text[]) OR old.property = 'electrical_conductivity')
                          AND new.property = ANY($5::text[])
                          AND old.unit = 'dS/m' AND new.unit = 'dS/m'
                        )
                        -- Publications from before the canonical vocabulary.
                        OR (old.property = 'texture_class' AND new.property = 'texture')
                      )
                    )
                  )
                  -- A seed's band is how far one hole was dug: the correction digs its own.
                  AND (new.property = $7 OR (
                    old.depth_from_cm = new.depth_from_cm
                    AND old.depth_to_cm = new.depth_to_cm
                  ))
                ON CONFLICT (tenant_id, superseded_observation_id) DO NOTHING
                RETURNING replacement_observation_id
                """,
                observation.tenant_id,
                observation.supersedes_observation_id,
                observation.observation_id,
                observation.supersession_reason,
                list(LAB_EC_PROPERTIES_BY_METHOD.values()),
                PLATFORM_LAB_PROCEDURE,
                SEED_PLACEMENT_PROPERTY,
            )
            if linked is None:
                raise SoilIngestConflict(
                    "soil_observation_supersession_target_invalid_or_already_replaced"
                )
        if observation.property == SEED_PLACEMENT_PROPERTY:
            return True
        import projection_jobs

        await projection_jobs.enqueue(
            conn,
            tenant_id=observation.tenant_id,
            field_id=observation.field_id,
            reason="observation_superseded"
            if observation.supersedes_observation_id
            else "observation_ingested",
        )
    return result.endswith("1")


async def list_observations(
    pool,
    *,
    tenant_id: str,
    field_id: str,
    property_name: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    async with pool.acquire() as conn:
        tx = await _tenant_tx(conn, tenant_id)
        try:
            rows = await conn.fetch(
                """
                SELECT o.observation_id, o.contract_version, o.tenant_id::text, o.field_id, o.zone_id,
                       o.property, o.value_json::text AS value_json, o.unit, o.depth_from_cm, o.depth_to_cm,
                       o.observed_at, o.received_at, o.source_type, o.source_id, o.procedure_id,
                       o.calibration_id, o.quality_status, o.quality_flags::text AS quality_flags, o.confidence,
                       o.idempotency_key, o.provenance::text AS provenance,
                       s.replacement_observation_id IS NOT NULL AS is_superseded,
                       s.replacement_observation_id AS superseded_by_observation_id
                FROM soil_observations o
                LEFT JOIN soil_observation_supersessions s
                  ON s.tenant_id=o.tenant_id AND s.superseded_observation_id=o.observation_id
                WHERE o.tenant_id = $1::uuid AND o.field_id = $2
                  AND ($3::text IS NULL OR o.property = $3)
                ORDER BY o.observed_at DESC, o.received_at DESC
                LIMIT $4
                """,
                tenant_id,
                field_id,
                property_name,
                limit,
            )
            await tx.commit()
            return [decode_observation_row(row) for row in rows]
        except Exception:
            await tx.rollback()
            raise


async def persist_snapshot(pool, snapshot: SoilProfileSnapshot) -> bool:
    payload = snapshot.model_dump(mode="json")
    async with pool.acquire() as conn:
        tx = await _tenant_tx(conn, str(snapshot.tenant_id))
        try:
            result = await conn.execute(
                """
                INSERT INTO soil_profile_snapshots (
                    profile_id, profile_hash, contract_version, tenant_id, field_id, zone_id,
                    effective_at, data_available_at, status, evidence_level,
                    completeness_score, quality_passed, executable,
                    selection_policy_version, snapshot
                ) VALUES ($1,$2,$3,$4::uuid,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15::jsonb)
                ON CONFLICT (profile_hash) DO NOTHING
                """,
                snapshot.profile_id,
                snapshot.profile_hash,
                snapshot.contract_version,
                snapshot.tenant_id,
                snapshot.field_id,
                snapshot.zone_id,
                snapshot.effective_at,
                snapshot.data_available_at,
                snapshot.status.value,
                snapshot.evidence_level.value,
                snapshot.completeness_score,
                snapshot.quality_gate.passed,
                snapshot.quality_gate.executable,
                snapshot.selection_policy_version,
                json.dumps(payload),
            )
            await tx.commit()
            return result.endswith("1")
        except Exception:
            await tx.rollback()
            raise


async def get_current_snapshot(pool, *, tenant_id: str, field_id: str) -> dict[str, Any] | None:
    async with pool.acquire() as conn:
        tx = await _tenant_tx(conn, tenant_id)
        try:
            row = await conn.fetchrow(
                """
                SELECT s.snapshot
                FROM soil_profile_current c
                JOIN soil_profile_snapshots s
                  ON s.tenant_id=c.tenant_id AND s.profile_id=c.current_profile_id
                WHERE c.tenant_id=$1::uuid AND c.field_id=$2
                """,
                tenant_id,
                field_id,
            )
            await tx.commit()
            if not row:
                return None
            raw = row["snapshot"]
            return json.loads(raw) if isinstance(raw, str) else dict(raw)
        except Exception:
            await tx.rollback()
            raise


async def get_snapshot_history(
    pool, *, tenant_id: str, field_id: str, limit: int = 50
) -> list[dict[str, Any]]:
    async with pool.acquire() as conn:
        tx = await _tenant_tx(conn, tenant_id)
        try:
            rows = await conn.fetch(
                """
                SELECT snapshot
                FROM soil_profile_snapshots
                WHERE tenant_id=$1::uuid AND field_id=$2
                ORDER BY effective_at DESC, created_at DESC
                LIMIT $3
                """,
                tenant_id,
                field_id,
                limit,
            )
            await tx.commit()
            return [
                json.loads(r["snapshot"]) if isinstance(r["snapshot"], str) else dict(r["snapshot"])
                for r in rows
            ]
        except Exception:
            await tx.rollback()
            raise


async def _accepted_difference(conn, tenant_id: str, field_id: str) -> float | None:
    """What the farm accepts between two moisture sensors of one depth (ADR-0064). ``None``, any
    difference is a dispute, also when it cannot be read: no reading waits for a setting."""
    from shared.agronomy.agronomic_settings import SENSOR_DIFFERENCE, read_settings

    try:
        found = await read_settings(conn, tenant_id, field_id, [SENSOR_DIFFERENCE])
        return found.get(SENSOR_DIFFERENCE)
    except Exception as exc:  # noqa: BLE001 — the strict rule holds, and the log says why
        logger.warning("accepted sensor difference not read: %s", type(exc).__name__)
        return None


async def rebuild_snapshot_locked(pool, *, tenant_id: str, field_id: str) -> SoilProfileSnapshot:
    """Persist a projection under a per-tenant/field lock in its own transaction."""
    async with tenant_transaction(pool, tenant_id) as conn:
        return await rebuild_snapshot_in_transaction(conn, tenant_id=tenant_id, field_id=field_id)


async def rebuild_snapshot_in_transaction(
    conn, *, tenant_id: str, field_id: str
) -> SoilProfileSnapshot:
    """Compose and update the current pointer without committing the caller's writes."""
    import profile_composer

    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"soil-profile:{tenant_id}:{field_id}",
    )
    # Laboratory readings have a page of their own: a sensor's rows of a few months filled the
    # one page and an older laboratory reading, a critical salinity too, left the profile.
    rows = await conn.fetch(
        """
        WITH page AS (
            (SELECT * FROM soil_observations
             WHERE tenant_id=$1::uuid AND field_id=$2 AND source_type='laboratory'
             ORDER BY observed_at DESC, received_at DESC LIMIT 5000)
            UNION ALL
            (SELECT * FROM soil_observations
             WHERE tenant_id=$1::uuid AND field_id=$2 AND source_type<>'laboratory'
               AND property<>$3
             ORDER BY observed_at DESC, received_at DESC LIMIT 5000)
        )
        SELECT o.observation_id, o.contract_version, o.tenant_id::text, o.field_id, o.zone_id,
               o.property, o.value_json::text AS value_json, o.unit, o.depth_from_cm, o.depth_to_cm,
               o.observed_at, o.received_at, o.source_type, o.source_id, o.procedure_id,
               o.calibration_id, o.quality_status, o.quality_flags::text AS quality_flags, o.confidence,
               o.idempotency_key, o.provenance::text AS provenance,
               (s.replacement_observation_id IS NOT NULL) AS is_superseded,
               s.replacement_observation_id AS superseded_by_observation_id
        FROM page o
        LEFT JOIN soil_observation_supersessions s
          ON s.tenant_id=o.tenant_id AND s.superseded_observation_id=o.observation_id
        ORDER BY o.observed_at DESC, o.received_at DESC
        """,
        tenant_id,
        field_id,
        SEED_PLACEMENT_PROPERTY,
    )
    snapshot = profile_composer.compose_snapshot(
        tenant_id=tenant_id,
        field_id=field_id,
        observations=[decode_observation_row(r) for r in rows],
        accepted_difference=await _accepted_difference(conn, tenant_id, field_id),
    )
    payload = snapshot.model_dump(mode="json")
    persisted = await conn.fetchval(
        """
        INSERT INTO soil_profile_snapshots (
            profile_id, profile_hash, contract_version, tenant_id, field_id, zone_id,
            effective_at, data_available_at, status, evidence_level,
            completeness_score, quality_passed, executable,
            selection_policy_version, snapshot
        ) VALUES ($1,$2,$3,$4::uuid,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15::jsonb)
        ON CONFLICT (profile_hash) DO NOTHING
        RETURNING snapshot
        """,
        snapshot.profile_id,
        snapshot.profile_hash,
        snapshot.contract_version,
        snapshot.tenant_id,
        snapshot.field_id,
        snapshot.zone_id,
        snapshot.effective_at,
        snapshot.data_available_at,
        snapshot.status.value,
        snapshot.evidence_level.value,
        snapshot.completeness_score,
        snapshot.quality_gate.passed,
        snapshot.quality_gate.executable,
        snapshot.selection_policy_version,
        json.dumps(payload),
    )
    if persisted is None:
        persisted = await conn.fetchval(
            """
            SELECT snapshot
            FROM soil_profile_snapshots
            WHERE tenant_id=$1::uuid AND field_id=$2 AND profile_hash=$3
            """,
            tenant_id,
            field_id,
            snapshot.profile_hash,
        )
    if persisted is None:
        raise RuntimeError("soil_snapshot_persist_or_load_failed")
    # JSONB decodes as str without a registered codec; normalise before use.
    record = json.loads(persisted) if isinstance(persisted, str) else dict(persisted)
    persisted_profile_id = record.get("profile_id")
    await conn.execute(
        """
        INSERT INTO soil_profile_current (
            tenant_id, field_id, current_profile_id, projected_at, projection_reason
        ) VALUES ($1::uuid,$2,$3,now(),'rebuild')
        ON CONFLICT (tenant_id, field_id) DO UPDATE SET
            current_profile_id=EXCLUDED.current_profile_id,
            projected_at=EXCLUDED.projected_at,
            projection_reason=EXCLUDED.projection_reason
        """,
        tenant_id,
        field_id,
        persisted_profile_id,
    )
    current = SoilProfileSnapshot.model_validate(record)
    await _project_hydraulic_profile(conn, current)
    return current


async def _project_hydraulic_profile(conn, snapshot: SoilProfileSnapshot) -> None:
    """W1-04 (``soil-2``): keep the hydraulic profile in step with the current snapshot.

    Runs in the snapshot's own transaction, so the current pointer and its hydraulic
    projection commit together or not at all. A snapshot with no layers has nothing to
    project (the contract requires at least one layer): no profile is written, and the read
    side answers 404 (unavailable) rather than a profile describing nothing.
    """
    if not snapshot.layers:
        return
    import p1_products
    import p1_store

    await p1_store.project_hydraulic_in_transaction(
        conn, p1_products.build_hydraulic_profile(snapshot)
    )


async def canonical_sensor_readings(
    pool, *, tenant_id: str, field_id: str, limit: int = 100
) -> list[dict[str, Any]]:
    """Compatibility view built from the canonical observation store, not soil_readings."""
    rows = await list_observations(
        pool, tenant_id=tenant_id, field_id=field_id, limit=max(limit * 8, 100)
    )
    by_key: dict[tuple[str, Any], dict[str, Any]] = {}
    mapping = {
        "soil_temperature": "temperature",
        "soil_moisture": "moisture_pct",
        "ph": "ph_level",
        "ec": "ec_level",
        "electrical_conductivity": "ec_level",
        "nitrogen": "n_ppm",
        "phosphorus": "p_ppm",
        "potassium": "k_ppm",
    }
    for row in rows:
        target = mapping.get(row.get("property"))
        if not target or row.get("source_type") != "sensor" or row.get("is_superseded"):
            continue
        key = (row.get("source_id") or "unknown", row.get("observed_at"))
        item = by_key.setdefault(
            key,
            {
                "sensor_id": key[0],
                "recorded_at": key[1],
                "temperature": None,
                "moisture_pct": None,
                "ph_level": None,
                "ec_level": None,
                "n_ppm": None,
                "p_ppm": None,
                "k_ppm": None,
            },
        )
        item[target] = row.get("value_json")
    return sorted(by_key.values(), key=lambda x: x["recorded_at"], reverse=True)[:limit]


async def get_cutover_readiness(pool, *, tenant_id: str) -> dict[str, Any]:
    """Return tenant-scoped readiness for enabling strict soil consumers.

    The denominator is every field that has canonical soil evidence. This avoids claiming
    readiness for unrelated fields while still preventing strict cutover when evidence exists
    but no current governed profile was built.
    """
    async with pool.acquire() as conn:
        tx = await _tenant_tx(conn, tenant_id)
        try:
            tables = await conn.fetchrow(
                """
                SELECT
                  to_regclass('public.soil_observations') IS NOT NULL AS observations_ready,
                  to_regclass('public.soil_profile_snapshots') IS NOT NULL AS profiles_ready
                """
            )
            if not tables or not tables["observations_ready"] or not tables["profiles_ready"]:
                await tx.commit()
                return {
                    "schema_ready": False,
                    "can_enable_strict_soil": False,
                    "reason": "soil_schema_not_applied",
                    "fields_total": 0,
                    "profiles_ready": 0,
                    "profiles_missing": 0,
                    "invalid_profiles": 0,
                    "coverage_pct": 0.0,
                }

            row = await conn.fetchrow(
                """
                WITH evidence_fields AS (
                    SELECT DISTINCT field_id
                    FROM soil_observations
                    WHERE tenant_id=$1::uuid AND property<>$2
                ), current_profiles AS (
                    SELECT c.field_id, s.quality_passed, s.profile_hash,
                           s.snapshot->>'contract_version' AS payload_contract_version
                    FROM soil_profile_current c
                    JOIN soil_profile_snapshots s
                      ON s.tenant_id=c.tenant_id AND s.profile_id=c.current_profile_id
                    WHERE c.tenant_id=$1::uuid
                )
                SELECT
                    (SELECT count(*) FROM evidence_fields) AS fields_total,
                    count(cp.field_id) AS profiles_ready,
                    count(*) FILTER (
                        WHERE cp.field_id IS NOT NULL AND (
                            cp.quality_passed IS NOT TRUE
                            OR cp.profile_hash !~ '^[0-9a-f]{64}$'
                            OR cp.payload_contract_version IS DISTINCT FROM 'soil-profile.v1'
                        )
                    ) AS invalid_profiles
                FROM evidence_fields ef
                LEFT JOIN current_profiles cp USING (field_id)
                """,
                tenant_id,
                SEED_PLACEMENT_PROPERTY,
            )
            await tx.commit()
            total = int(row["fields_total"] or 0)
            ready = int(row["profiles_ready"] or 0)
            invalid = int(row["invalid_profiles"] or 0)
            missing = max(total - ready, 0)
            coverage = round((ready / total * 100.0), 2) if total else 0.0
            can_enable = total > 0 and missing == 0 and invalid == 0
            return {
                "schema_ready": True,
                "can_enable_strict_soil": can_enable,
                "reason": "ready"
                if can_enable
                else ("no_soil_evidence" if total == 0 else "profiles_incomplete_or_invalid"),
                "fields_total": total,
                "profiles_ready": ready,
                "profiles_missing": missing,
                "invalid_profiles": invalid,
                "coverage_pct": coverage,
            }
        except Exception:
            await tx.rollback()
            raise
