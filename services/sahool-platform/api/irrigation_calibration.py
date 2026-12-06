"""Expert activation of a saved RAW fraction for one field, season and stage."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Literal
from uuid import UUID

from core.season_phenology import resolve_crop_id
from fastapi import HTTPException
from pydantic import BaseModel, Field

from api.calibration import normalize_region
from api.calibration_evidence_review import evidence_digest
from api.calibration_ingest import validate_region_calibration
from api.field_context import _season_stage


class IrrigationCalibrationRequest(BaseModel):
    raw_fraction: float | None = Field(default=None, ge=0.30, le=0.70, allow_inf_nan=False)
    valid_until: datetime | None = None
    review_id: UUID | None = None
    evidence_ref: str | None = Field(default=None, min_length=1, max_length=512)
    evidence_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    action: Literal["activate", "revoke"]


async def irrigation_calibration_scope(conn, tenant_id, field_id, season, crop, stage):
    if not season or not crop or not stage:
        return None
    row = await conn.fetchrow(
        """SELECT f.gov, s.crops, s.sowing_date, s.cultivar
           FROM fields f
           JOIN seasons s ON s.field_id=f.field_id AND s.tenant_id=f.tenant_id AND s.status='active'
           WHERE f.tenant_id=$1::uuid AND f.field_id=$2 AND s.season_id=$3""",
        tenant_id,
        field_id,
        str(season["season_id"]),
    )
    region, known = normalize_region(row["gov"] if row else None)
    if not known:
        return None
    crops = row["crops"]
    if isinstance(crops, str):
        crops = json.loads(crops)
    crop_id = resolve_crop_id(crop)
    sowing = row["sowing_date"]
    if (
        not crop_id
        or not isinstance(crops, list)
        or len(crops) != 1
        or resolve_crop_id(crops[0]) != crop_id
        or sowing is None
        or _season_stage(crop, (date.today() - sowing).days) != stage
    ):
        return None
    return {
        "field_id": field_id,
        "season_id": str(season["season_id"]),
        "crop": crop_id,
        "cultivar": row["cultivar"],
        "stage": stage,
        "region": region,
    }


_LATEST_SQL = """
SELECT audit_id, action, new_values, actor
FROM calibration_audit
WHERE tenant_id=$1::uuid AND region=$2
  AND action IN ('irrigation_raw_activated', 'irrigation_raw_revoked')
  AND new_values->>'field_id'=$3 AND new_values @> $4::jsonb
ORDER BY created_at DESC, audit_id DESC LIMIT 1
"""


async def resolve_irrigation_calibration(conn, tenant_id, scope, *, now):
    if scope is None:
        return None
    row = await conn.fetchrow(
        _LATEST_SQL, tenant_id, scope["region"], scope["field_id"], json.dumps(scope)
    )
    if not row or row["action"] != "irrigation_raw_activated":
        return None
    values = row["new_values"]
    if isinstance(values, str):
        values = json.loads(values)
    if datetime.fromisoformat(values["valid_until"]) <= now:
        return None
    return {**values, "version": str(row["audit_id"]), "approved_by": row["actor"]}


async def record_irrigation_calibration(conn, tenant_id, actor, scope, req, *, now=None):
    if scope is None:
        raise HTTPException(409, detail="irrigation_calibration_scope_unavailable")
    now = now or datetime.now(UTC)
    reference = (req.evidence_ref or "").strip()
    if req.review_id is None:
        if not reference or not req.evidence_sha256:
            raise HTTPException(422, detail="calibration_evidence_reference_required")
    elif (
        req.action != "activate" or reference or req.evidence_sha256 or req.raw_fraction is not None
    ):
        raise HTTPException(422, detail="calibration_review_activation_requires_review_only")
    values = {**scope, "evidence_ref": reference, "evidence_sha256": req.evidence_sha256}
    # Serialize activation and revocation inside this field's scope.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"irrigation-calibration:{tenant_id}:{scope['field_id']}",
    )
    if req.action == "activate":
        if req.valid_until is None or req.valid_until.utcoffset() is None or req.valid_until <= now:
            raise HTTPException(422, detail="calibration_validity_required")
        saved = await conn.fetchrow(
            """SELECT override_values, source_ar FROM calibration_override
               WHERE tenant_id=$1::uuid AND region=$2 AND validated FOR SHARE""",
            tenant_id,
            scope["region"],
        )
        draft = saved["override_values"] if saved else {}
        if isinstance(draft, str):
            draft = json.loads(draft)
        fraction = req.raw_fraction
        if req.review_id is not None:
            receipt = await conn.fetchval(
                """SELECT new_values FROM calibration_audit
                   WHERE tenant_id=$1::uuid AND region=$2 AND action='stress_cohort_consumed'
                     AND new_values->>'review_id'=$3""",
                tenant_id,
                scope["region"],
                str(req.review_id),
            )
            if isinstance(receipt, str):
                receipt = json.loads(receipt)
            if not receipt or receipt.get("override_digest") != evidence_digest(draft):
                raise HTTPException(409, detail="calibration_review_draft_mismatch")
            review_until = datetime.fromisoformat(receipt["valid_until"])
            if req.valid_until > review_until:
                raise HTTPException(409, detail="calibration_activation_exceeds_review_validity")
            fraction = draft.get("raw_fraction")
            values.update(
                review_id=str(req.review_id),
                evidence_ref=str(req.review_id),
                evidence_sha256=receipt["cohort_digest"],
                adaptation_decision_id=receipt["decision_id"],
            )
        verdict = validate_region_calibration(
            scope["region"],
            {"raw_fraction": draft.get("raw_fraction")},
            source_ar=saved["source_ar"] if saved else None,
        )
        if not verdict["validated"] or verdict["accepted"].get("raw_fraction") != fraction:
            raise HTTPException(409, detail="calibration_saved_value_changed")
        values.update(raw_fraction=fraction, valid_until=req.valid_until.isoformat())
        action = "irrigation_raw_activated"
    else:
        action = "irrigation_raw_revoked"
    latest = await conn.fetchrow(
        _LATEST_SQL, tenant_id, scope["region"], scope["field_id"], json.dumps(scope)
    )
    if latest and latest["action"] == action:
        previous = latest["new_values"]
        if isinstance(previous, str):
            previous = json.loads(previous)
        if previous == values:
            return {"version": str(latest["audit_id"]), "action": req.action, **values}
    version = await conn.fetchval(
        """INSERT INTO calibration_audit
           (tenant_id, region, action, new_values, source_ar, actor, created_at)
           VALUES ($1::uuid,$2,$3,$4::jsonb,$5,$6,clock_timestamp()) RETURNING audit_id""",
        tenant_id,
        scope["region"],
        action,
        json.dumps(values),
        values["evidence_ref"],
        actor,
    )
    return {"version": str(version), "action": req.action, **values}
