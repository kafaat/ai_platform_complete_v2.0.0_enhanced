"""Field-bound review of preliminary source measurements. Never grants irrigation."""

from __future__ import annotations

from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from api.canonical_well_capability import WaterQualitySampleRequest
from api.farm_scope import water_source_accessible, water_source_scopes
from api.idempotency import request_digest


class ReviewedWaterMeasurement(BaseModel):
    """An older server rejects the whole envelope instead of storing an unchecked sample."""

    model_config = ConfigDict(extra="forbid")
    field_id: str = Field(min_length=1, max_length=256)
    expected_scope_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    ec_unit: Literal["dS/m"]
    above_limit: StrictBool
    sample: WaterQualitySampleRequest


def _target(user, field_id, source_id, rows):
    first = rows[0]
    limit = first["maximum_allowed_ec_ds_m"]
    if limit is not None and (not limit.is_finite() or limit < 0):
        return None
    if not water_source_accessible(user, rows) or any(not r["field_name"] for r in rows):
        return None
    target = {
        "water_source_id": source_id,
        "name": first["name"],
        "source_type": first["source_type"],
        "maximum_allowed_ec_ds_m": str(limit) if limit is not None else None,
        "project_farm_id": first["project_farm"],
        "affected_fields": [
            {"field_id": r["field_id"], "name": r["field_name"], "farm_id": r["field_farm"]}
            for r in rows
        ],
    }
    target["scope_digest"] = request_digest(
        {
            "tenant": str(user.tenant_id),
            "actor": str(user.user_id),
            "field": field_id,
            "project": str(first["project_id"]),
            "target": target,
        }
    )
    return target


async def list_measurement_sources(conn, user, field_id):
    """Even with the rollout switch off, never offer an ungranted shared source."""
    groups = await water_source_scopes(conn, user, source_id=None, field_id=field_id)
    return {
        "field_id": field_id,
        "actor_id": str(user.user_id),
        "tenant_id": str(user.tenant_id),
        "sources": [
            target
            for source_id, rows in groups.items()
            if (target := _target(user, field_id, source_id, rows)) is not None
        ],
    }


async def require_reviewed_source(conn, user, source_id, review: ReviewedWaterMeasurement):
    groups = await water_source_scopes(conn, user, source_id=source_id, field_id=review.field_id)
    rows = groups.get(source_id)
    if rows and not water_source_accessible(user, rows):
        raise HTTPException(403, "water_source_farm_access_denied")
    target = _target(user, review.field_id, source_id, rows) if rows else None
    if not target or target["scope_digest"] != review.expected_scope_digest:
        raise HTTPException(409, "water_source_scope_changed")
    limit = rows[0]["maximum_allowed_ec_ds_m"]
    ec = review.sample.ec_ds_m
    if review.above_limit != (limit is not None and ec is not None and ec > limit):
        raise HTTPException(409, "water_source_risk_changed")
