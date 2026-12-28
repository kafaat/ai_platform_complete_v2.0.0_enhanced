"""Tenant settings and farm-scoped policies on the existing v28 routes."""

from __future__ import annotations

import json
import uuid

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException

from api import farm_settings as farm
from api.platform_runtime import require_permission, tenant_connection
from api.setting_models import SettingRequest

router = APIRouter()


@router.put("/api/v1/settings")
async def upsert_setting(
    req: SettingRequest,
    user: UserSchema = Depends(require_permission(Permission.SETTINGS_MANAGE)),
):
    """Replace one farm selector map with optimistic concurrency, or a legacy tenant value."""
    if req.key.startswith(farm.PREFIX):
        raise HTTPException(422, "reserved_setting_key")
    managed = req.scope == "farm" or req.key in farm.DEFINITIONS or req.farm_id is not None
    if not managed and req.expected_version is not None:
        raise HTTPException(422, "unexpected_setting_version")
    async with tenant_connection(user) as conn:
        if managed:
            return await farm.save_farm_setting(conn, user, req)
        row = await conn.fetchrow(
            """INSERT INTO settings
                (setting_id, tenant_id, scope, key, value, updated_by)
               VALUES ($1, $2::uuid, $3, $4, $5::jsonb, $6)
               ON CONFLICT (tenant_id, scope, key) DO UPDATE
                 SET value = EXCLUDED.value, updated_by = EXCLUDED.updated_by
               RETURNING setting_id, scope, key""",
            "set_" + uuid.uuid4().hex[:12],
            str(user.tenant_id),
            req.scope,
            req.key,
            json.dumps(req.value or {}, allow_nan=False),
            str(user.user_id),
        )
    return {**dict(row), "message_ar": "حُفِظ الإعداد"}


@router.get("/api/v1/settings")
async def list_settings(
    scope: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.SETTINGS_VIEW)),
    farm_id: str | None = None,
    history_key: str | None = None,
    version: int | None = None,
):
    """Farm policies require an explicit farm. Never leak managed rows into tenant listings."""
    if farm_id is not None and (
        scope != "farm" or not 1 <= len(farm_id) <= 50 or "\x00" in farm_id
    ):
        raise HTTPException(422, "invalid_settings_farm")
    history = history_key is not None or version is not None
    if history and (not farm_id or history_key not in farm.DEFINITIONS or version is None):
        raise HTTPException(422, "invalid_settings_revision")
    async with tenant_connection(user) as conn:
        if farm_id is not None:
            can_manage = await farm.authorize_farm(
                conn,
                user,
                farm_id,
                Permission.SETTINGS_MANAGE if history else Permission.SETTINGS_VIEW,
            )
            policies = await farm.read_farm_settings(conn, farm_id)
            if history:
                return [await farm.revision_at(conn, user, policies[history_key], version)]
            return [{**row, "can_manage": can_manage} for row in policies.values()]
        rows = await conn.fetch(
            """SELECT setting_id, scope, key, value, updated_by FROM settings
                 WHERE tenant_id=$1::uuid AND ($2::text IS NULL OR scope=$2)
                   AND key NOT LIKE 'fs1:%' ORDER BY scope,key""",
            str(user.tenant_id),
            scope,
        )
    return [{**dict(row), "value": farm.decode_object(row["value"])} for row in rows]
