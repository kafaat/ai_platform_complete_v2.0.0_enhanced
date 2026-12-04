"""Tenant-scoped audit and optional quarantine of provably mislinked raster assets."""

from __future__ import annotations

from uuid import UUID

# Scope first, then compare embedded proof. Both dry run and apply return the two
# field identifiers within the current tenant, not URIs or the underlying payload.
_SELECT = """
    SELECT id, field_id, provenance #>> '{observation_payload,field_id}' AS payload_field_id,
           scene_id, index_name, acquisition_date::text AS day
    FROM raster_assets
    WHERE tenant_id=$1::uuid AND asset_status='ready' AND id>$2
      AND id IS NOT NULL AND provenance #>> '{observation_payload,tenant_id}' = tenant_id::text
      AND NULLIF(provenance #>> '{observation_payload,field_id}', '') IS NOT NULL
      AND field_id <> provenance #>> '{observation_payload,field_id}'
    ORDER BY id LIMIT $3
"""


async def audit(
    conn, tenant: UUID, *, after_id: int = 0, limit: int = 100, quarantine: bool = False
):
    if not 1 <= limit <= 1000 or after_id < 0:
        raise ValueError("limit must be 1..1000 and after-id nonnegative")
    async with conn.transaction(readonly=not quarantine):
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
        # Do not skip locked rows: a caller paginating by id could otherwise miss them.
        rows = await conn.fetch(
            _SELECT + (" FOR UPDATE" if quarantine else ""), tenant, after_id, limit
        )
        changes = 0
        if quarantine and rows:
            changed = await conn.fetch(
                """UPDATE raster_assets SET asset_status='stale'
                   WHERE tenant_id=$1::uuid AND id=ANY($2::bigint[]) AND asset_status='ready'
                   RETURNING id""",
                tenant,
                [r["id"] for r in rows],
            )
            changes = len(changed)
            if changes != len(rows):
                raise RuntimeError("field ownership quarantine incomplete; rolling back")
    return {
        "tenant": str(tenant),
        "mode": "quarantine" if quarantine else "audit",
        "matched": len(rows),
        "quarantined": changes,
        "next_after_id": rows[-1]["id"] if rows else None,
        "rows": [dict(r) for r in rows],
    }
