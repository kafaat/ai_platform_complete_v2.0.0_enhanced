"""Agriai model registry and serving queue. The caller holds the tenant transaction."""

import json
from typing import Any
from uuid import UUID

from shared.owner_calls import owner_db


def _json(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, default=str)


async def register(conn, model: dict) -> None:
    """v118 catalog keys globally identify one model, not one per tenant."""
    result = await owner_db(conn).execute(
        """
        INSERT INTO model_registry_version
            (model_id, name, task, version, status, metrics, training_feature_sets)
        VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7::jsonb)
        ON CONFLICT (name, task, version) DO UPDATE SET
            status = EXCLUDED.status,
            metrics = EXCLUDED.metrics,
            training_feature_sets = EXCLUDED.training_feature_sets
        WHERE model_registry_version.model_id=EXCLUDED.model_id
        """,
        str(model.get("model_id")),
        str(model.get("name")),
        str(model.get("task")),
        str(model.get("version")),
        str(model.get("status", "candidate")),
        _json(model.get("metrics")),
        _json(model.get("training_feature_sets", [])),
    )
    if result == "INSERT 0 0":
        raise ValueError("model_version_identity_conflict")


async def stage_alias(
    conn, tenant: UUID, alias: str, model_id: str, previous_id: str | None, promotion_id: str
) -> None:
    """An exact resend cannot erase an external acknowledgement."""
    await owner_db(conn).execute(
        """INSERT INTO model_serving_aliases_runtime AS a
            (tenant_id, alias, model_id, previous_model_id, promotion_id, status)
            VALUES ($1,$2,$3,$4,$5,'pending_external_ack')
            ON CONFLICT (tenant_id, alias) DO UPDATE SET
                model_id=EXCLUDED.model_id, previous_model_id=EXCLUDED.previous_model_id,
                promotion_id=EXCLUDED.promotion_id, status='pending_external_ack', updated_at=now()
            WHERE a.promotion_id IS DISTINCT FROM EXCLUDED.promotion_id""",
        tenant,
        alias,
        model_id,
        previous_id,
        promotion_id,
    )


async def request_promotion(conn, tenant: UUID, serving: dict) -> None:
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"model-serving-alias:{tenant}:{serving['alias']}",
    )
    inserted_promotion = await owner_db(conn).fetchval(
        """
        INSERT INTO model_promotion_history_runtime
            (tenant_id, promotion_id, alias, decision, target_model_id, previous_model_id, challenger_model_id, metric_delta, reasons, rollback_target_model_id)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9::jsonb,$10)
        ON CONFLICT (tenant_id, promotion_id) DO NOTHING
        RETURNING promotion_id
        """,
        tenant,
        str(serving.get("promotion_id")),
        str(serving.get("alias")),
        str(serving.get("decision")),
        serving.get("target_model_id"),
        serving.get("previous_model_id"),
        serving.get("challenger_model_id"),
        _json(serving.get("metric_delta", {})),
        _json(serving.get("reasons", [])),
        serving.get("rollback_target_model_id"),
    )
    if inserted_promotion is None and not await conn.fetchval(
        """SELECT EXISTS(SELECT FROM model_promotion_history_runtime
            WHERE tenant_id=$1 AND promotion_id=$2 AND alias=$3 AND decision=$4
              AND target_model_id IS NOT DISTINCT FROM $5 AND previous_model_id IS NOT DISTINCT FROM $6
              AND challenger_model_id IS NOT DISTINCT FROM $7)""",
        tenant,
        str(serving["promotion_id"]),
        str(serving["alias"]),
        str(serving["decision"]),
        serving.get("target_model_id"),
        serving.get("previous_model_id"),
        serving.get("challenger_model_id"),
    ):
        raise ValueError("promotion_identity_conflict")
    # A promote recorded before the decision joined the promotion identity has an
    # older id, so its resend inserts again. That older id is exactly
    # `legacy_promotion_id` (same alias, pair and policy, no decision): a promote row
    # under it is this promotion, and the alias must not move a second time. Any other
    # earlier promote (another policy, another pair) is a different promotion.
    legacy_id = serving.get("legacy_promotion_id")
    already_promoted = (
        inserted_promotion is not None
        and serving.get("decision") == "promote"
        and bool(legacy_id)
        and legacy_id != serving.get("promotion_id")
        and await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM model_promotion_history_runtime
                WHERE tenant_id = $1 AND promotion_id = $2 AND decision = 'promote'
            )
            """,
            tenant,
            str(legacy_id),
        )
    )
    if already_promoted:
        # The history table is also the model worker's queue (it claims
        # status='pending', v288). Left pending, this replay row would be claimed as
        # newer than the promotion the alias points to, republished, and the alias
        # reset to pending_external_ack (Devin on #1772). Close it as the replay it is.
        await owner_db(conn).execute(
            """
            UPDATE model_promotion_history_runtime
               SET status = 'skipped', status_reason = $3
             WHERE tenant_id = $1 AND promotion_id = $2 AND status = 'pending'
            """,
            tenant,
            str(serving.get("promotion_id")),
            f"replay_of:{legacy_id}",
        )
    if (
        inserted_promotion is not None
        and not already_promoted
        and serving.get("decision") == "promote"
        and serving.get("target_model_id")
    ):
        # F-D04: a promote decision is a request, not serving. The alias waits as
        # pending_external_ack until an acknowledgement from the serving backend is
        # recorded; it never becomes active here (v108's column default was 'active').
        # Only a new promotion may point the alias at its candidate. An exact
        # resend must preserve an acknowledgement or a newer promotion already
        # recorded for this alias. The history insert serializes concurrent resends.
        await stage_alias(
            conn,
            tenant,
            str(serving.get("alias")),
            str(serving.get("target_model_id")),
            serving.get("previous_model_id"),
            str(serving.get("promotion_id")),
        )


async def plan_rollback(conn, tenant: UUID, rollback: dict) -> None:
    result = await owner_db(conn).execute(
        """
        INSERT INTO model_rollback_history_runtime
            (tenant_id, rollback_id, alias, from_model_id, to_model_id, reason, status)
        VALUES ($1,$2,$3,$4,$5,$6,$7)
        ON CONFLICT (tenant_id, rollback_id) DO NOTHING
        """,
        tenant,
        str(rollback.get("rollback_id")),
        str(rollback.get("alias")),
        str(rollback.get("from_model_id")),
        str(rollback.get("to_model_id")),
        str(rollback.get("reason")),
        str(rollback.get("status", "planned")),
    )

    if result == "INSERT 0 0" and not await conn.fetchval(
        """SELECT EXISTS(SELECT FROM model_rollback_history_runtime
           WHERE tenant_id=$1 AND rollback_id=$2 AND alias=$3 AND from_model_id=$4 AND to_model_id=$5)""",
        tenant,
        str(rollback["rollback_id"]),
        str(rollback["alias"]),
        str(rollback["from_model_id"]),
        str(rollback["to_model_id"]),
    ):
        raise ValueError("rollback_identity_conflict")


class Promotions:
    @staticmethod
    async def reclaim_expired(conn) -> None:
        await owner_db(conn).execute(
            """UPDATE model_promotion_history_runtime
               SET claim_token=NULL, claimed_by=NULL, lease_until=NULL
               WHERE claim_token IS NOT NULL AND lease_until < now()"""
        )

    @staticmethod
    async def claim_batch(conn, worker: str, lease: int, size: int) -> list:
        return await owner_db(conn).fetch(
            """WITH claimed AS (
                SELECT id FROM model_promotion_history_runtime
                WHERE status='pending' AND claim_token IS NULL
                ORDER BY created_at
                LIMIT $3 FOR UPDATE SKIP LOCKED
            )
            UPDATE model_promotion_history_runtime AS t
               SET claim_token=gen_random_uuid(), claimed_by=$1,lease_until=now()+make_interval(secs=>$2)
              FROM claimed WHERE t.id=claimed.id
            RETURNING t.id,t.tenant_id,t.promotion_id,t.alias,t.decision,t.target_model_id,t.previous_model_id,t.created_at, t.claim_token""",
            worker,
            float(lease),
            size,
        )

    @staticmethod
    async def finalize_claim(conn, row, status: str, reason: str | None) -> bool:
        result = await owner_db(conn).execute(
            """UPDATE model_promotion_history_runtime
               SET status=$1,status_reason=$5, claim_token=NULL, claimed_by=NULL, lease_until=NULL
               WHERE id=$2 AND tenant_id=$3 AND claim_token=$4""",
            status,
            row["id"],
            row["tenant_id"],
            row["claim_token"],
            reason,
        )
        return result == "UPDATE 1"


class Rollbacks:
    @staticmethod
    async def reclaim_expired(conn) -> None:
        await owner_db(conn).execute(
            """UPDATE model_rollback_history_runtime
               SET claim_token=NULL, claimed_by=NULL, lease_until=NULL
               WHERE claim_token IS NOT NULL AND lease_until < now()"""
        )

    @staticmethod
    async def claim_batch(conn, worker: str, lease: int, size: int) -> list:
        return await owner_db(conn).fetch(
            """WITH claimed AS (
                SELECT id FROM model_rollback_history_runtime
                WHERE status IN ('planned','pending') AND claim_token IS NULL
                ORDER BY created_at
                LIMIT $3 FOR UPDATE SKIP LOCKED
            )
            UPDATE model_rollback_history_runtime AS t
               SET claim_token=gen_random_uuid(), claimed_by=$1,lease_until=now()+make_interval(secs=>$2)
              FROM claimed WHERE t.id=claimed.id
            RETURNING t.id,t.tenant_id,t.rollback_id,t.alias,t.to_model_id,t.status,t.created_at, t.claim_token""",
            worker,
            float(lease),
            size,
        )

    @staticmethod
    async def finalize_claim(conn, row, status: str) -> bool:
        result = await owner_db(conn).execute(
            """UPDATE model_rollback_history_runtime
               SET status=$1, claim_token=NULL, claimed_by=NULL, lease_until=NULL
               WHERE id=$2 AND tenant_id=$3 AND claim_token=$4""",
            status,
            row["id"],
            row["tenant_id"],
            row["claim_token"],
        )
        return result == "UPDATE 1"
