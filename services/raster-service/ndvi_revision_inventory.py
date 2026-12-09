"""List historical CDSE NDVI products for one tenant; never modifies or queues a product.

Example: SAHOOL_RASTER_AUDIT_DATABASE_URL=... python ndvi_revision_inventory.py --tenant UUID
Use the returned next_after_id with --after-id to continue. Supply --field for a single parcel.
The presence of a signed candidate alone does not establish that the reader accepted it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from uuid import UUID

SQL = """
WITH page AS (
  SELECT id, field_id, tenant_id, scene_id, acquisition_date, geometry_revision,
         field_geometry_hash, algorithm_version, qa_mask_version, asset_status, index_name,
         valid_pixel_ratio, cog_uri, provenance
  FROM raster_assets
  WHERE tenant_id=$1 AND index_name='ndvi'
    AND (provenance->>'provider'='cdse' OR scene_id LIKE 'cdse:%')
    AND id>$2 AND ($3::text IS NULL OR field_id=$3)
  ORDER BY id LIMIT $4
)
SELECT a.id, a.field_id, a.scene_id, a.acquisition_date::text AS observation_day,
       a.geometry_revision, a.algorithm_version, a.asset_status,
       CASE
         WHEN (a.provenance #>> '{observation_payload,field_id}') IS NOT NULL AND
              (a.provenance #>> '{observation_payload,field_id}') <> a.field_id THEN 'ownership_contradiction_review'
         WHEN a.algorithm_version=$6 THEN CASE WHEN /*SERVEABLE*/ THEN 'signed_receipt_eligible'
                                              ELSE 'signed_not_eligible_review' END
         WHEN a.algorithm_version IS DISTINCT FROM $5 THEN 'unknown_version_review'
         WHEN NOT (/*SERVEABLE*/) THEN 'superseded_by_validated_signed'
         WHEN (a.geometry_revision IS NULL AND a.field_geometry_hash IS NULL) OR a.scene_id IS NULL
              OR a.acquisition_date IS NULL OR a.qa_mask_version IS NULL THEN 'incomplete_lineage_review'
         WHEN EXISTS (
             SELECT 1 FROM raster_assets s
             WHERE s.tenant_id=a.tenant_id AND s.field_id=a.field_id AND s.index_name='ndvi'
               AND s.scene_id=a.scene_id AND s.acquisition_date=a.acquisition_date
               AND s.geometry_revision IS NOT DISTINCT FROM a.geometry_revision
               AND s.field_geometry_hash IS NOT DISTINCT FROM a.field_geometry_hash AND s.qa_mask_version=a.qa_mask_version
               AND s.provenance->>'provider'='cdse' AND s.algorithm_version=$6
         ) THEN 'signed_candidate_check_serving_receipt'
         WHEN a.asset_status='ready' THEN 'legacy_ready_review_for_reprocessing'
         ELSE 'legacy_not_ready_review'
       END AS action
FROM page a ORDER BY a.id
"""


async def inventory(connection, tenant: UUID, *, field=None, after_id=0, limit=200):
    from ndvi_revision import LEGACY_NATIVE, SIGNED_NATIVE, serveable_sql

    if not 1 <= limit <= 1000 or not 0 <= after_id <= 2**63 - 1:
        raise ValueError("limit must be 1..1000 and after-id a nonnegative bigint")
    async with connection.transaction(readonly=True):
        await connection.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
        # One snapshot, bounded page plus one row to distinguish last page from a full page.
        rows = await connection.fetch(
            SQL.replace("/*SERVEABLE*/", serveable_sql()),
            tenant,
            after_id,
            field,
            limit + 1,
            LEGACY_NATIVE,
            SIGNED_NATIVE,
        )
    return {
        "tenant": str(tenant),
        "rows": [dict(row) for row in rows[:limit]],
        "next_after_id": rows[limit - 1]["id"] if len(rows) > limit else None,
    }


async def _main(args):
    import asyncpg

    dsn = os.environ.get("SAHOOL_RASTER_AUDIT_DATABASE_URL")
    if not dsn:
        raise SystemExit(
            "Set SAHOOL_RASTER_AUDIT_DATABASE_URL to a restricted read-only connection"
        )
    conn = await asyncpg.connect(dsn, timeout=10, command_timeout=30)
    try:
        print(
            json.dumps(
                await inventory(
                    conn, args.tenant, field=args.field, after_id=args.after_id, limit=args.limit
                ),
                ensure_ascii=False,
            )
        )
    finally:
        await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", type=UUID, required=True)
    parser.add_argument("--field")
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--limit", type=int, default=200)
    asyncio.run(_main(parser.parse_args()))
