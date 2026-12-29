"""Owner commands for lifecycle creation and the v318 transition/event pair."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from shared.owner_calls import owner_db

if TYPE_CHECKING:
    import asyncpg


async def get_or_create(
    conn: asyncpg.Connection, tenant_id: str, field_id: str, season_id: str | None
):
    # field_lifecycle predates the varchar field and season keys. No FK on
    # either: a tenant-scoped lookup is necessary even when RLS is forced.
    if not await owner_db(conn).fetchval(
        """
        SELECT 1 FROM fields f WHERE f.field_id=$1 AND f.tenant_id=$2::uuid
          AND sc_field_writable(f.field_id)
          AND ($3::text IS NULL OR EXISTS(
            SELECT FROM seasons s WHERE s.tenant_id=f.tenant_id
                AND s.field_id=f.field_id AND s.season_id=$3))
        FOR SHARE
        """,
        field_id,
        tenant_id,
        season_id,
    ):
        return None
    # Both the v10 composite key and the v62 partial index are protected.
    inserted = await owner_db(conn).fetchrow(
        """
        INSERT INTO field_lifecycle (lifecycle_id,field_id,tenant_id,season_id,current_stage)
        VALUES ($1,$2,$3::uuid,$4::text,'CREATED')
        ON CONFLICT DO NOTHING RETURNING *
        """,
        uuid4(),
        field_id,
        tenant_id,
        season_id,
    )
    if inserted is not None:
        return inserted
    return await conn.fetchrow(
        """
        SELECT * FROM field_lifecycle
        WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id IS NOT DISTINCT FROM $3::text
        """,
        tenant_id,
        field_id,
        season_id,
    )


async def record_transition(
    conn: asyncpg.Connection,
    *,
    lifecycle_id: UUID,
    to_stage: str,
    changed_by: str,
    command_id: UUID | None,
    reason: str | None,
    occurred_at: datetime | None,
):
    """Use the database timestamp and transition ID in both the event and receipt."""
    return await owner_db(conn).fetchrow(
        """
        INSERT INTO field_lifecycle_transitions
            (transition_id, lifecycle_id, to_stage, changed_by, command_id, reason, occurred_at)
        VALUES ($1, $2, $3, $4, $5, $6, COALESCE($7::timestamptz, NOW()))
        RETURNING *
        """,
        uuid4(),
        lifecycle_id,
        to_stage,
        changed_by,
        command_id,
        reason,
        occurred_at,
    )
