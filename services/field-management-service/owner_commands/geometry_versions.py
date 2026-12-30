"""Append a historical geometry revision with its supplied validity timestamp."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from shared.owner_calls import owner_db

if TYPE_CHECKING:
    from asyncpg import Connection


async def append_version(
    conn: Connection,
    field_id: str,
    tenant_id: UUID | str | None,
    geometry: str,
    valid_from: str | None,
    reason: str | None,
) -> str | None:
    return await owner_db(conn).fetchval(
        """
        INSERT INTO field_geometry_versions (field_id, tenant_id, geometry, valid_from, reason)
        VALUES (
          $1, $2::uuid,
          ST_SetSRID(ST_GeomFromGeoJSON($3), 4326),
          COALESCE($4::text::timestamptz, now()),
          $5
        )
        RETURNING id::text
        """,
        field_id,
        tenant_id,
        geometry,
        valid_from,
        reason,
    )
