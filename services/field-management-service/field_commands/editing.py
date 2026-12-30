"""Transactional editing sessions. Keep JSON decoding and row locks at the owner."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from shared.owner_calls import owner_db

if TYPE_CHECKING:
    import asyncpg


class UnavailableField(Exception):
    """Unknown ids and fields outside the caller's scope have the same reply."""


async def _require_field(conn: asyncpg.Connection, tenant_id: str, field_id: str) -> None:
    # v114 does not enforce a foreign key on sessions or locks.
    if not conn.is_in_transaction():
        raise RuntimeError("editing_requires_transaction")
    if not await owner_db(conn).fetchval(
        """
        SELECT 1 FROM fields WHERE field_id=$1 AND tenant_id=$2::uuid
          AND sc_field_writable(field_id) FOR SHARE
    """,
        field_id,
        tenant_id,
    ):
        raise UnavailableField


def _decoded(row, *keys: str) -> dict:
    values = dict(row)
    for key in keys:
        if isinstance(values[key], str):
            values[key] = json.loads(values[key])
    return values


async def has_active_lock(conn: asyncpg.Connection, tenant_id: str, field_id: str, user_id: str):
    """Keep the caller's live lock until the edit transaction finishes."""
    return await owner_db(conn).fetchval(
        "SELECT 1 AS held FROM geometry_locks WHERE tenant_id=$1::uuid AND field_id=$2 "
        "AND locked_by=$3::uuid AND expires_at>clock_timestamp() FOR UPDATE",
        tenant_id,
        field_id,
        user_id,
    )


async def apply_action(
    conn: asyncpg.Connection,
    *,
    tenant_id: str,
    field_id: str,
    user_id: str,
    action: str,
    event: dict | None,
) -> dict:
    from shared.gis.phase5_runtime import apply_undo_redo

    await _require_field(conn, tenant_id, field_id)
    # Serialize even two concurrent first pushes. A plain SELECT FOR UPDATE
    # cannot protect a row which has not been created yet.
    await owner_db(conn).execute(
        """
        INSERT INTO geometry_editing_sessions
            (tenant_id, field_id, user_id, viewport, enabled_layers, undo_stack, redo_stack)
        VALUES ($1::uuid, $2, $3::uuid, '{}'::jsonb, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb)
        ON CONFLICT (tenant_id,field_id,user_id) DO NOTHING
        """,
        tenant_id,
        field_id,
        user_id,
    )
    row = await owner_db(conn).fetchrow(
        """
        SELECT undo_stack,redo_stack FROM geometry_editing_sessions
        WHERE tenant_id=$1::uuid AND field_id=$2 AND user_id=$3::uuid FOR UPDATE
        """,
        tenant_id,
        field_id,
        user_id,
    )
    current = _decoded(row, "undo_stack", "redo_stack")
    if any(
        not isinstance(items, list) or not all(isinstance(event, dict) for event in items)
        for items in current.values()
    ):
        raise ValueError("invalid_stored_editing_history")
    updated = apply_undo_redo(current, action=action, event=event)
    saved = await owner_db(conn).fetchrow(
        """
        UPDATE geometry_editing_sessions
           SET undo_stack=$4::jsonb,redo_stack=$5::jsonb,updated_at=clock_timestamp()
         WHERE tenant_id=$1::uuid AND field_id=$2 AND user_id=$3::uuid
         RETURNING field_id, undo_stack, redo_stack, updated_at
        """,
        tenant_id,
        field_id,
        user_id,
        json.dumps(updated["undo_stack"]),
        json.dumps(updated["redo_stack"]),
    )
    return {
        **_decoded(saved, "undo_stack", "redo_stack"),
        "can_undo": updated["can_undo"],
        "can_redo": updated["can_redo"],
    }


async def save(
    conn: asyncpg.Connection,
    *,
    tenant_id: str,
    field_id: str,
    user_id: str,
    viewport: dict,
    enabled_layers: list[str],
    active_tool: str | None,
    undo_stack: list[dict] | None,
    redo_stack: list[dict] | None,
):
    await _require_field(conn, tenant_id, field_id)
    row = await owner_db(conn).fetchrow(
        """
                INSERT INTO geometry_editing_sessions
                    (tenant_id, field_id, user_id, viewport, enabled_layers, active_tool, undo_stack, redo_stack, updated_at)
                VALUES ($1::uuid, $2, $3::uuid, $4::jsonb, $5::jsonb, $6,
                        COALESCE($7::jsonb, '[]'::jsonb), COALESCE($8::jsonb, '[]'::jsonb), now())
                ON CONFLICT (tenant_id, field_id, user_id)
                DO UPDATE SET viewport = EXCLUDED.viewport,
                              enabled_layers = EXCLUDED.enabled_layers,
                              active_tool = EXCLUDED.active_tool,
                              undo_stack = COALESCE($7::jsonb, geometry_editing_sessions.undo_stack),
                              redo_stack = COALESCE($8::jsonb, geometry_editing_sessions.redo_stack),
                              updated_at = now()
                RETURNING id, field_id, viewport, enabled_layers, active_tool, undo_stack, redo_stack, updated_at
                """,
        tenant_id,
        field_id,
        user_id,
        json.dumps(viewport),
        json.dumps(enabled_layers),
        active_tool,
        json.dumps(undo_stack) if undo_stack is not None else None,
        json.dumps(redo_stack) if redo_stack is not None else None,
    )
    return _decoded(row, "viewport", "enabled_layers", "undo_stack", "redo_stack")


async def lock(
    conn: asyncpg.Connection,
    *,
    tenant_id: str,
    field_id: str,
    user_id: str,
    ttl_seconds: int,
    reason: str | None,
):
    if not 60 <= ttl_seconds <= 7200:
        raise ValueError("invalid_lock_ttl")
    await _require_field(conn, tenant_id, field_id)
    return await owner_db(conn).fetchrow(
        """
                INSERT INTO geometry_locks (tenant_id, field_id, locked_by, locked_at, expires_at, reason)
                VALUES ($1::uuid, $2, $3::uuid, now(), now() + ($4::int || ' seconds')::interval, $5)
                ON CONFLICT (tenant_id, field_id) DO UPDATE
                    SET locked_by = EXCLUDED.locked_by,
                        locked_at = now(),
                        expires_at = EXCLUDED.expires_at,
                        reason = EXCLUDED.reason
                  WHERE geometry_locks.expires_at < now() OR geometry_locks.locked_by = EXCLUDED.locked_by
                RETURNING field_id, locked_by, locked_at, expires_at, reason
                """,
        tenant_id,
        field_id,
        user_id,
        ttl_seconds,
        reason,
    )


async def unlock(
    conn: asyncpg.Connection,
    *,
    tenant_id: str,
    field_id: str,
    user_id: str,
):
    return await owner_db(conn).fetchval(
        """DELETE FROM geometry_locks WHERE tenant_id=$1::uuid AND field_id=$2 AND locked_by=$3::uuid
              AND EXISTS (SELECT FROM fields WHERE tenant_id=$1::uuid AND field_id=$2 AND sc_field_writable(field_id))
            RETURNING 1""",
        tenant_id,
        field_id,
        user_id,
    )
