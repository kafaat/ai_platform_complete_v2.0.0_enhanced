"""Agriai decision persistence within the caller's scoped outbox transaction."""

import json
from datetime import datetime
from typing import Any

from shared.owner_calls import owner_db


async def create_policy(
    conn,
    *,
    tenant: str,
    policy_id: str,
    actor: str,
    name: str,
    scope: dict,
    effect: dict,
    priority: int,
    enabled: bool,
):
    await owner_db(conn).execute(
        """INSERT INTO decision_policies
            (policy_id, tenant_id, name, scope, effect, priority, enabled, created_by)
           VALUES ($1,$2::uuid,$3,$4::jsonb,$5::jsonb,$6,$7,$8)""",
        policy_id,
        tenant,
        name,
        json.dumps(scope),
        json.dumps(effect),
        priority,
        enabled,
        actor,
    )
    return await conn.fetchrow(
        "SELECT * FROM decision_policies WHERE policy_id = $1 AND tenant_id = $2::uuid",
        policy_id,
        tenant,
    )


def _jsonb(data: Any) -> str:
    return json.dumps(data or {}, ensure_ascii=False, default=str)


async def issue(
    conn,
    *,
    tenant: str,
    rec_id: str,
    farm_id: str | None,
    field_id: str | None,
    crop: str | None,
    delivered: bool,
    reason_ar: str | None,
    recommendation: Any,
    cross_reference: Any,
    provenance: Any,
    issued_at: datetime | None,
    transaction_time: bool = False,
) -> None:
    """Weather plans use DB transaction time. Missing engine stamps remain unknown."""
    await owner_db(conn).execute(
        """INSERT INTO recommendations
            (rec_id, tenant_id, farm_id, field_id, crop, delivered,
             reason_ar, recommendation, cross_reference, provenance, issued_at)
           VALUES ($1, $2::uuid, $3, $4, $5, $6, $7,
                   $8::jsonb, $9::jsonb, $10::jsonb,
                   CASE WHEN $12::boolean THEN now() ELSE $11::timestamptz END)""",
        rec_id,
        tenant,
        farm_id,
        field_id,
        crop,
        delivered,
        reason_ar,
        _jsonb(recommendation),
        _jsonb(cross_reference),
        _jsonb(provenance),
        issued_at,
        transaction_time,
    )
