"""Shared lab rows for live tests. The caller owns the RLS connection and rollback."""

import json
import uuid
from datetime import UTC, datetime, timedelta


async def seed_sample(admin, *, tenant, field, status, sampled_on, results):
    sid = f"g9-{uuid.uuid4().hex[:12]}"
    await admin.execute(
        """INSERT INTO lab_samples (sample_id, tenant_id, field_id, kind, latitude, longitude,
                                    sampled_on, depth_cm_from, depth_cm_to, status, created_by)
           VALUES ($1, $2::uuid, $3, 'soil', 15.3, 44.2, $4, 0, 30, $5, 'seed')""",
        sid,
        tenant,
        field,
        sampled_on,
        status,
    )
    ids = {}
    for analyte, value, unit, method, quality in results:
        rid = str(uuid.uuid4())
        approved_at = datetime.now(UTC) - timedelta(days=1) if quality == "approved" else None
        await admin.execute(
            """INSERT INTO soil_lab_results (result_id, tenant_id, sample_id, analyte, value_json,
                                             unit, method_code, quality_status, observed_at,
                                             approved_by, approved_at)
               VALUES ($1::uuid, $2::uuid, $3, $4, $5::jsonb, $6, $7, $8, $9, $10, $11)""",
            rid,
            tenant,
            sid,
            analyte,
            json.dumps(value),
            unit,
            method,
            quality,
            datetime.now(UTC) - timedelta(days=2),
            "reviewer-1" if approved_at else None,
            approved_at,
        )
        ids[analyte] = rid
    return sid, ids
