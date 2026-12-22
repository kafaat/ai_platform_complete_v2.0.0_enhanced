"""WAT-11: record an observed irrigation water quality sample (see api.water_quality_samples)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

from core.authorization import Permission, has_permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException

from api import water_quality_samples as wq
from api.command_store import CommandStore
from api.idempotency import _idem_key, _idempotent, model_digest
from api.platform_runtime import (
    _db_unavailable,
    get_pool,
    require_permission,
    tenant_connection,
)

router = APIRouter()


@router.post("/api/v1/irrigation/water-sources/{source_id}/quality-samples", status_code=201)
async def record_water_quality_sample(
    source_id: str,
    req: wq.WaterQualitySampleRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.IRRIGATION_MANAGE)),
):
    """Append one observed sample to a water source of the caller's tenant. A decision-grade
    sample also needs DECISION_APPROVE, a laboratory and a report reference."""
    try:
        uuid.UUID(source_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="water source not found") from None
    if req.quality in wq.DECISION_GRADE_QUALITIES and not has_permission(
        user, Permission.DECISION_APPROVE
    ):
        raise HTTPException(
            status_code=403,
            detail={"error": "water_quality_decision_grade_needs_decision_approve"},
        )
    problem = wq.sample_problem(req, datetime.now(UTC))
    if problem is not None:
        raise HTTPException(status_code=422, detail={"error": problem})
    columns = wq.observed_columns(req)
    import asyncpg

    try:
        async with tenant_connection(user) as conn:

            async def _work():
                if await conn.fetchval(wq.SOURCE_VISIBLE_SQL, source_id) is None:
                    raise HTTPException(status_code=404, detail="water source not found")
                row = await conn.fetchrow(
                    wq.insert_sql(columns),
                    str(user.tenant_id),
                    source_id,
                    req.sampled_at,
                    req.quality,
                    req.laboratory,
                    json.dumps(wq.evidence(req, str(user.user_id))),
                    *[getattr(req, name) for name in columns],
                )
                return {
                    "sample_id": str(row["id"]),
                    "water_source_id": str(row["water_source_id"]),
                    "sampled_at": row["sampled_at"].isoformat(),
                    "quality": row["quality"],
                    "laboratory": row["laboratory"],
                    "decision_grade": row["quality"] in wq.DECISION_GRADE_QUALITIES,
                    "observed": columns,
                    "created_at": row["created_at"].isoformat(),
                }

            if idem:
                return await _idempotent(
                    CommandStore(get_pool(), conn=conn),
                    idem,
                    _work,
                    command_type="water_quality_sample.record",
                    actor_id=str(user.user_id),
                    tenant_id=str(user.tenant_id),
                    payload={"water_source_id": source_id},
                    request_digest=model_digest(req),
                )
            return await _work()
    except HTTPException:
        raise
    except asyncpg.UndefinedColumnError as exc:
        # v312 (ion columns) not applied on this database: only a sample with ions is refused.
        raise HTTPException(
            status_code=503, detail={"error": "water_quality_ion_columns_not_migrated"}
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("تسجيل عيّنة جودة المياه", exc) from exc
