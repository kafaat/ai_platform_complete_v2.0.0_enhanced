from __future__ import annotations

import json
from datetime import datetime

from p4_measurements import load_measurements

_EVIDENCE = {
    "soil_execution_records": ("execution_id", {"decision_id", "action_type", "profile_hash"}),
    "soil_verification_records": ("verification_id", {"execution_id"}),
    "soil_outcome_records": ("outcome_id", {"execution_id", "verification_id"}),
}
_PRODUCTS = {
    "soil_regional_calibrations": (
        "calibration_id",
        {"governorate", "crop", "product_type", "status"},
    ),
    "soil_production_certifications": (
        "certification_id",
        {"release_ref", "environment", "certified"},
    ),
    "soil_learning_datasets": ("dataset_id", {"name", "version", "eligible_for_training"}),
    "soil_runtime_certification_runs": (
        "run_id",
        {"release_ref", "environment", "status", "manifest_sha256"},
    ),
}


def _validate_write(policy, table, id_column, extra):
    spec = policy.get(table)
    if spec is None or spec[0] != id_column or not spec[1].issuperset(extra):
        raise ValueError("unsupported_soil_write")


async def save(
    pool,
    *,
    table: str,
    id_column: str,
    record_id: str,
    tenant_id: str,
    field_id: str,
    payload: dict,
    extra: dict | None = None,
    insert_only: bool = False,
):
    """Upsert a product row; with ``insert_only`` an existing id is left as it is and None is
    returned, so the first writer wins in one statement (no check-then-write race)."""
    extra = extra or {}
    _validate_write(_PRODUCTS, table, id_column, extra)
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            cols = [id_column, "tenant_id", "field_id"] + list(extra) + ["payload"]
            vals = (
                [record_id, tenant_id, field_id]
                + list(extra.values())
                + [json.dumps(payload, default=str)]
            )
            ph = ",".join(f"${i}" for i in range(1, len(vals) + 1))
            conflict = "DO NOTHING" if insert_only else "DO UPDATE SET payload=EXCLUDED.payload"
            sql = f"INSERT INTO {table} ({','.join(cols)}) VALUES ({ph}) ON CONFLICT ({id_column}) {conflict} RETURNING payload"
            row = await conn.fetchrow(sql, *vals)
            if row is None:
                return None
            return json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]


class P4EvidenceWriteConflict(ValueError):
    """An existing P4 identity cannot be reused for different evidence."""


async def _check_execution(conn, tenant_id, field_id, record_id, extra, payload, approval):
    from execution_authority import _matches
    from p4_governance import POLICIES, evaluate_action

    from shared.contracts.soil.p4 import SoilExecutionRecord
    from shared.contracts.soil.profile import SoilProfileSnapshot
    from shared.contracts.soil.use_policy import validate_soil_use

    record = SoilExecutionRecord.model_validate(payload)
    if (
        (record.tenant_id, record.field_id, record.execution_id) != (tenant_id, field_id, record_id)
        or any(getattr(record, key) != value for key, value in extra.items())
        or record.action_type not in POLICIES
        or POLICIES[record.action_type].approval_requirement != "none"
        or not _matches(record, approval)
    ):
        raise P4EvidenceWriteConflict("execution approval mismatch")
    # Keep the pointer stable from policy evaluation through the immutable insert.
    raw = await conn.fetchval(
        """SELECT s.snapshot FROM soil_profile_current c
           JOIN soil_profile_snapshots s ON s.tenant_id=c.tenant_id
            AND s.profile_id=c.current_profile_id AND s.field_id=c.field_id
           WHERE c.tenant_id=$1::uuid AND c.field_id=$2 AND s.profile_hash=$3
             AND s.quality_passed AND s.data_available_at <= clock_timestamp()
           FOR SHARE OF c, s""",
        tenant_id,
        field_id,
        record.profile_hash,
    )
    if raw is None:
        raise P4EvidenceWriteConflict("approved soil profile no longer current")
    profile = SoilProfileSnapshot.model_validate(json.loads(raw) if isinstance(raw, str) else raw)
    # Use the composer's decision-grade vocabulary. The original action still
    # carries its own policy checks and may itself have been explicitly blocked.
    canonical_use = {
        "crop_suitability": "crop_selection",
        "irrigation_guidance": "irrigation_schedule",
    }.get(record.action_type, record.action_type)
    if (
        profile.tenant_id != tenant_id
        or profile.field_id != field_id
        or profile.profile_hash != record.profile_hash
        or record.action_type in profile.blocked_use
        or not validate_soil_use(profile, canonical_use).allowed
        or not evaluate_action(profile.model_dump(mode="json"), record.action_type).allowed
        or not _matches(record, approval)
    ):
        raise P4EvidenceWriteConflict("soil policy or approval no longer valid")


async def insert_p4_evidence(
    pool,
    *,
    table: str,
    id_column: str,
    record_id: str,
    tenant_id: str,
    field_id: str,
    payload: dict,
    extra: dict,
    approval: dict | None = None,
):
    """Preserve execution, verification and outcome snapshots on exact replay only."""
    _validate_write(_EVIDENCE, table, id_column, extra)
    columns = [id_column, "tenant_id", "field_id", *extra, "payload"]
    values = [record_id, tenant_id, field_id, *extra.values(), json.dumps(payload)]
    placeholders = ",".join(f"${i}" for i in range(1, len(values))) + f",${len(values)}::jsonb"
    predicates = (
        " AND ".join(
            f"{column} IS NOT DISTINCT FROM ${i}" for i, column in enumerate(columns[:-1], 1)
        )
        + f" AND payload=${len(values)}::jsonb"
    )
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            if table == "soil_execution_records":
                await _check_execution(
                    conn, tenant_id, field_id, record_id, extra, payload, approval
                )
            # A global foreign key only establishes existence, not field or tenant ownership.
            # Lock parents in execution -> verification order within the write transaction.
            if table in {"soil_verification_records", "soil_outcome_records"}:
                execution_id = extra["execution_id"]
                if not await conn.fetchval(
                    """SELECT 1 FROM soil_execution_records
                       WHERE execution_id=$1 AND tenant_id=$2 AND field_id=$3
                         AND payload->>'execution_id'=$1 AND payload->>'tenant_id'=$2
                         AND payload->>'field_id'=$3 FOR SHARE""",
                    execution_id,
                    tenant_id,
                    field_id,
                ):
                    raise P4EvidenceWriteConflict("P4 execution reference unavailable")
                if table == "soil_outcome_records" and extra.get("verification_id") is not None:
                    if not await conn.fetchval(
                        """SELECT 1 FROM soil_verification_records
                           WHERE verification_id=$1 AND tenant_id=$2 AND field_id=$3
                             AND execution_id=$4 AND payload->>'verification_id'=$1
                             AND payload->>'tenant_id'=$2 AND payload->>'field_id'=$3
                             AND payload->>'execution_id'=$4 FOR SHARE""",
                        extra["verification_id"],
                        tenant_id,
                        field_id,
                        execution_id,
                    ):
                        raise P4EvidenceWriteConflict("P4 verification reference unavailable")
            row = await conn.fetchrow(
                f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders}) "
                "ON CONFLICT DO NOTHING RETURNING payload",
                *values,
            )
            if row is None:
                # Separate statement observes a concurrent winner at READ COMMITTED.
                # A conflict on the unique decision index also takes this path.
                row = await conn.fetchrow(
                    f"SELECT payload FROM {table} WHERE {predicates}", *values
                )
            if row is None:
                raise P4EvidenceWriteConflict("P4 evidence identity unavailable")
            return json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]


class ValidationWriteConflict(ValueError):
    """An existing validation identity cannot be used for different evidence."""


async def insert_field_validation(pool, *, payload: dict):
    """Create an immutable owner snapshot; only an exact replay is idempotent."""
    keys = (
        "validation_id",
        "tenant_id",
        "field_id",
        "governorate",
        "crop",
        "campaign_id",
        "accepted",
    )
    args = [payload[key] for key in keys] + [json.dumps(payload)]
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT set_config('app.current_tenant',$1,true)", payload["tenant_id"]
            )
            row = await conn.fetchrow(
                """INSERT INTO soil_field_validations
                   (validation_id, tenant_id, field_id, governorate, crop, campaign_id, accepted, payload)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb)
                   ON CONFLICT (validation_id) DO NOTHING RETURNING payload""",
                *args,
            )
            if row is None:
                # Separate statement at READ COMMITTED also sees a concurrent winner.
                # RLS and the explicit tenant predicate prevent cross-tenant readback.
                row = await conn.fetchrow(
                    """SELECT payload FROM soil_field_validations
                       WHERE validation_id=$1 AND tenant_id=$2 AND field_id=$3
                         AND governorate=$4 AND crop IS NOT DISTINCT FROM $5::text
                         AND campaign_id=$6 AND accepted=$7 AND payload=$8::jsonb""",
                    *args,
                )
            if row is None:
                raise ValidationWriteConflict("validation identity unavailable for this evidence")
            return json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]


async def get(pool, *, table: str, id_column: str, record_id: str, tenant_id: str):
    spec = _EVIDENCE.get(table) or _PRODUCTS.get(table)
    if spec is None or spec[0] != id_column:
        raise ValueError("unsupported_soil_read")
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            row = await conn.fetchrow(
                f"SELECT payload FROM {table} WHERE {id_column}=$1 AND tenant_id::text=$2",
                record_id,
                tenant_id,
            )
            if not row:
                return None
            return json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]


class ValidationSourceMismatch(ValueError):
    """The owner row and its stored validation payload disagree."""


async def get_field_validation(pool, *, validation_id: str, tenant_id: str):
    """Read the validation from the soil owner with explicit scope and metadata."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            row = await conn.fetchrow(
                """SELECT validation_id, tenant_id, field_id, governorate, crop,
                          campaign_id, accepted, payload
                   FROM soil_field_validations WHERE validation_id=$1 AND tenant_id=$2""",
                validation_id,
                tenant_id,
            )
            if row is None:
                return None
            payload = (
                json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]
            )
            keys = (
                "validation_id",
                "tenant_id",
                "field_id",
                "governorate",
                "crop",
                "campaign_id",
                "accepted",
            )
            if not isinstance(payload, dict) or any(
                key not in payload or payload[key] != row[key] for key in keys
            ):
                raise ValidationSourceMismatch("validation owner metadata mismatch")
            return payload


async def get_regional_calibration(pool, *, calibration_id: str, tenant_id: str):
    """Read the regional artifact from the owner, not the evaluating caller."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            row = await conn.fetchrow(
                """SELECT calibration_id, tenant_id, field_id, governorate, crop,
                          product_type, status, payload
                   FROM soil_regional_calibrations WHERE calibration_id=$1 AND tenant_id=$2""",
                calibration_id,
                tenant_id,
            )
            if row is None:
                return None
            try:
                payload = (
                    json.loads(row["payload"])
                    if isinstance(row["payload"], str)
                    else row["payload"]
                )
            except ValueError as exc:
                raise ValidationSourceMismatch("calibration payload invalid") from exc
            keys = ("calibration_id", "tenant_id", "governorate", "crop", "product_type", "status")
            if (
                row["field_id"] != "regional"
                or not isinstance(payload, dict)
                or any(key not in payload or payload[key] != row[key] for key in keys)
            ):
                raise ValidationSourceMismatch("calibration owner metadata mismatch")
            return payload


class LearningSourceMismatch(ValueError):
    """The owner learning record disagrees with its persisted lineage."""


async def save_learning_attribution(pool, *, payload: dict, outcome_snapshot: dict):
    """One attribution per owner outcome; preserve existing identity on exact replay.

    Lock the scoped outcome before looking for an attribution. All callers of
    this writer serialize on the same row, including when no attribution exists.
    Existing duplicates or conflicting legacy contents require explicit review.
    """
    tenant_id = payload["tenant_id"]
    field_id = payload["field_id"]
    execution_id = payload["execution_id"]
    outcome_id = payload["outcome_id"]
    content = {k: v for k, v in payload.items() if k not in {"learning_id", "created_at"}}
    async with pool.acquire() as conn:
        async with conn.transaction():
            # The read after acquiring a contended lock must observe the winner.
            await conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            owner = await conn.fetchrow(
                """SELECT payload=$5::jsonb AS unchanged FROM soil_outcome_records
                   WHERE outcome_id=$1 AND tenant_id=$2 AND field_id=$3 AND execution_id=$4
                   FOR UPDATE""",
                outcome_id,
                tenant_id,
                field_id,
                execution_id,
                json.dumps(outcome_snapshot),
            )
            if owner is None or not owner["unchanged"]:
                raise LearningSourceMismatch("learning outcome changed before persistence")
            rows = await conn.fetch(
                """SELECT learning_id, field_id, execution_id, profile_hash,
                          eligible_for_training, payload,
                          CASE WHEN jsonb_typeof(payload)='object' THEN
                            (payload-'learning_id'-'created_at')=$3::jsonb
                          ELSE false END AS same_content
                   FROM soil_learning_attributions
                   WHERE tenant_id=$1 AND outcome_id=$2 LIMIT 2""",
                tenant_id,
                outcome_id,
                json.dumps(content),
            )
            if len(rows) > 1:
                raise P4EvidenceWriteConflict("multiple historical learning attributions")
            if rows:
                row = rows[0]
                saved = (
                    json.loads(row["payload"])
                    if isinstance(row["payload"], str)
                    else row["payload"]
                )
                if (
                    not row["same_content"]
                    or not isinstance(saved, dict)
                    or saved.get("learning_id") != row["learning_id"]
                    or row["field_id"] != field_id
                    or row["execution_id"] != execution_id
                    or row["profile_hash"] != payload["source_profile_hash"]
                    or row["eligible_for_training"] != payload["eligible_for_training"]
                ):
                    raise P4EvidenceWriteConflict("historical learning attribution conflicts")
                try:
                    if datetime.fromisoformat(saved["created_at"]).utcoffset() is None:
                        raise ValueError("missing timestamp offset")
                except (KeyError, TypeError, ValueError) as exc:
                    raise P4EvidenceWriteConflict("historical learning timestamp invalid") from exc
                return saved
            row = await conn.fetchrow(
                """INSERT INTO soil_learning_attributions
                   (learning_id, tenant_id, field_id, outcome_id, execution_id,
                    profile_hash, eligible_for_training, payload)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb)
                   ON CONFLICT DO NOTHING RETURNING payload""",
                payload["learning_id"],
                tenant_id,
                field_id,
                outcome_id,
                execution_id,
                payload["source_profile_hash"],
                payload["eligible_for_training"],
                json.dumps(payload),
            )
            if row is None:
                raise P4EvidenceWriteConflict("learning attribution identity unavailable")
            return json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]


async def get_p4_learning_inputs(
    pool, *, tenant_id: str, field_id: str, execution_id: str, outcome_id: str
):
    """Resolve execution, outcome and its original profile in one owner read."""
    async with pool.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            row = await conn.fetchrow(
                """SELECT e.payload AS execution, o.payload AS outcome, p.snapshot AS profile,
                          v.payload AS verification, e.decision_id, e.action_type, e.profile_hash,
                          o.verification_id, p.profile_id, p.status, p.evidence_level
                   FROM soil_execution_records e
                   JOIN soil_outcome_records o ON o.execution_id=e.execution_id
                       AND o.tenant_id=e.tenant_id AND o.field_id=e.field_id
                   JOIN soil_profile_snapshots p ON p.profile_hash=e.profile_hash
                       AND p.tenant_id::text=e.tenant_id AND p.field_id=e.field_id
                   LEFT JOIN soil_verification_records v ON v.verification_id=o.verification_id
                       AND v.execution_id=e.execution_id AND v.tenant_id=e.tenant_id
                       AND v.field_id=e.field_id
                   WHERE e.tenant_id=$1 AND e.field_id=$2 AND e.execution_id=$3
                       AND o.outcome_id=$4""",
                tenant_id,
                field_id,
                execution_id,
                outcome_id,
            )
            if row is None:
                return None
            records = _decode_p4_learning_inputs(
                row,
                tenant_id=tenant_id,
                field_id=field_id,
                execution_id=execution_id,
                outcome_id=outcome_id,
            )
            records["observations"] = await load_measurements(
                conn, tenant_id, field_id, records.get("verification")
            )
            return records


def _decode_p4_learning_inputs(
    row, *, tenant_id: str, field_id: str, execution_id: str, outcome_id: str
):
    """Validate owner payload identities against the joined relational lineage."""
    scope = {"tenant_id": tenant_id, "field_id": field_id}
    identities = {
        "execution": {
            **scope,
            "execution_id": execution_id,
            "decision_id": row["decision_id"],
            "action_type": row["action_type"],
            "profile_hash": row["profile_hash"],
        },
        "outcome": {
            **scope,
            "outcome_id": outcome_id,
            "execution_id": execution_id,
            "verification_id": row["verification_id"],
        },
        "profile": {
            **scope,
            "profile_id": row["profile_id"],
            "profile_hash": row["profile_hash"],
            "status": row["status"],
            "evidence_level": row["evidence_level"],
        },
    }
    if row["verification_id"] is not None:
        identities["verification"] = {
            **scope,
            "execution_id": execution_id,
            "verification_id": row["verification_id"],
        }
    records = {}
    for name, metadata in identities.items():
        try:
            raw = row[name]
            record = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError as exc:
            raise LearningSourceMismatch("invalid P4 owner payload") from exc
        if not isinstance(record, dict) or any(
            key not in record or record[key] != value for key, value in metadata.items()
        ):
            raise LearningSourceMismatch("P4 owner lineage mismatch")
        records[name] = record
    return records


async def get_learning_attribution(pool, *, learning_id: str, tenant_id: str):
    """Read an owner attribution and its tenant/field-bound relational lineage."""
    async with pool.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            row = await conn.fetchrow(
                """SELECT l.learning_id, l.tenant_id, l.field_id, l.outcome_id,
                          l.execution_id, l.profile_hash AS source_profile_hash,
                          l.eligible_for_training, l.payload, e.action_type,
                          e.payload AS execution, o.payload AS outcome, p.snapshot AS profile,
                          v.payload AS verification, e.decision_id, e.profile_hash,
                          o.verification_id, p.profile_id, p.status, p.evidence_level,
                          (e.execution_id IS NOT NULL AND o.outcome_id IS NOT NULL
                           AND p.profile_id IS NOT NULL
                           AND (o.verification_id IS NULL OR v.verification_id IS NOT NULL)
                           AND NOT EXISTS (
                               SELECT 1 FROM soil_learning_attributions other
                               WHERE other.tenant_id=l.tenant_id AND other.outcome_id=l.outcome_id
                                 AND other.learning_id<>l.learning_id
                           )) AS lineage_valid
                   FROM soil_learning_attributions l
                   LEFT JOIN soil_execution_records e ON e.execution_id=l.execution_id
                       AND e.tenant_id=l.tenant_id AND e.field_id=l.field_id
                       AND e.profile_hash=l.profile_hash
                   LEFT JOIN soil_outcome_records o ON o.outcome_id=l.outcome_id
                       AND o.tenant_id=l.tenant_id AND o.field_id=l.field_id
                       AND o.execution_id=l.execution_id
                   LEFT JOIN soil_profile_snapshots p ON p.profile_hash=e.profile_hash
                       AND p.tenant_id::text=e.tenant_id AND p.field_id=e.field_id
                   LEFT JOIN soil_verification_records v ON v.verification_id=o.verification_id
                       AND v.tenant_id=l.tenant_id AND v.field_id=l.field_id
                       AND v.execution_id=l.execution_id
                   WHERE l.learning_id=$1 AND l.tenant_id=$2""",
                learning_id,
                tenant_id,
            )
            if row is not None:
                row = dict(row)
                row["observations"] = await load_measurements(
                    conn, tenant_id, row["field_id"], row["verification"]
                )
            return _replay_learning_attribution(row, tenant_id=tenant_id)


def _replay_learning_attribution(row, *, tenant_id: str) -> dict | None:
    """Validate stored learning against the owner snapshots from the same query."""
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]
    except ValueError as exc:
        raise LearningSourceMismatch("learning payload invalid") from exc
    keys = (
        "learning_id",
        "tenant_id",
        "field_id",
        "outcome_id",
        "execution_id",
        "source_profile_hash",
        "eligible_for_training",
        "action_type",
    )
    if (
        not row["lineage_valid"]
        or not isinstance(payload, dict)
        or any(key not in payload or payload[key] != row[key] for key in keys)
    ):
        raise LearningSourceMismatch("learning owner lineage mismatch")
    # Older attributions were written from caller-supplied features and labels.
    # Replay the existing P4 engine on the same statement's owner snapshots.
    # Never repair or silently replace a historical row during a P5 read.
    records = _decode_p4_learning_inputs(
        row,
        tenant_id=tenant_id,
        field_id=row["field_id"],
        execution_id=row["execution_id"],
        outcome_id=row["outcome_id"],
    )
    records["observations"] = row.get("observations", [])
    _verify_learning_content(payload, records)
    return payload


def _verify_learning_content(payload: dict, records: dict) -> None:
    """Reject attribution content that cannot be reproduced from its owner records."""
    from p4_governance import build_learning

    from shared.contracts.soil.p4 import (
        SoilExecutionRecord,
        SoilOutcomeRecord,
        SoilVerificationRecord,
    )
    from shared.contracts.soil.profile import SoilProfileSnapshot

    try:
        execution = SoilExecutionRecord.model_validate(records["execution"])
        outcome = SoilOutcomeRecord.model_validate(records["outcome"])
        profile = SoilProfileSnapshot.model_validate(records["profile"])
        verification = (
            SoilVerificationRecord.model_validate(records["verification"])
            if "verification" in records
            else None
        )
        if datetime.fromisoformat(payload["created_at"]).utcoffset() is None:
            raise ValueError("missing timestamp offset")
        expected = build_learning(
            outcome,
            execution,
            profile.model_dump(mode="json"),
            verification=verification,
            observations=records["observations"],
        )
        # The engine generates identity and time; they are not derived features.
        expected_content = expected.model_dump(mode="json", exclude={"learning_id", "created_at"})
        stored_content = {
            k: v for k, v in payload.items() if k not in {"learning_id", "created_at"}
        }
        if json.dumps(stored_content, sort_keys=True, allow_nan=False) != json.dumps(
            expected_content, sort_keys=True, allow_nan=False
        ):
            raise ValueError("learning content differs from owner replay")
    except (KeyError, TypeError, ValueError) as exc:
        raise LearningSourceMismatch("learning owner replay mismatch") from exc


async def list_field(pool, *, table: str, tenant_id: str, field_id: str, limit: int = 100):
    if table not in _EVIDENCE and table != "soil_learning_attributions":
        raise ValueError("unsupported_soil_field_read")
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant_id)
            rows = await conn.fetch(
                f"SELECT payload FROM {table} WHERE field_id=$1 AND tenant_id::text=$2 ORDER BY created_at DESC LIMIT $3",
                field_id,
                tenant_id,
                limit,
            )
            return [
                json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"]
                for r in rows
            ]
