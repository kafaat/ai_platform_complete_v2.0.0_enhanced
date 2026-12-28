"""api/routers/settings.py — إعدادات المستأجِر (Settings)
==========================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

سلوك محفوظ بالكامل: مسارات/أذونات/مخرجات/مخطّط OpenAPI مطابقة تماماً لما كان
في ``main.py`` — نُقلت الدالّتان حرفيّاً مع تغيير ``@app`` إلى ``@router``.

الاعتماديّات المشتركة (التبعيات/النماذج/المساعِدات) تبقى مُعرَّفة في ``api.main``
وتُستورَد من هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات الاختبارات.
لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط (بعد
تعريف كلّ التبعيات/النماذج)، فيُحلّ الاستيراد.
"""

from __future__ import annotations

import json as _json
import uuid as _uuid

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException

from api.platform_runtime import require_permission, tenant_connection
from api.setting_models import SettingRequest, checked_setting
from shared.agronomy.agronomic_settings import (
    AGRONOMIC_SETTINGS,
    SETTINGS_SQL,
    SettingRefused,
    described,
    stored_number,
)

router = APIRouter()


@router.put("/api/v1/settings")
async def upsert_setting(
    req: SettingRequest,
    user: UserSchema = Depends(require_permission(Permission.SETTINGS_MANAGE)),
):
    """يحفظ/يحدّث إعداداً (upsert idempotent لكلّ مستأجر+نطاق+مفتاح).

    An agronomic setting (ADR-0064) is a number within its limits and who decided it; ``{}`` unsets
    it. It is saved only where its previous value is kept too (v339).
    """
    try:
        value = checked_setting(req.scope, req.key, req.value)
    except SettingRefused as exc:
        raise HTTPException(422, {"code": exc.code, "message_ar": exc.message_ar}) from exc

    setting_id = "set_" + _uuid.uuid4().hex[:12]
    async with tenant_connection(user) as conn:
        if (req.scope, req.key) in AGRONOMIC_SETTINGS and not await _history_kept(conn):
            raise HTTPException(
                503,
                {
                    "code": "settings_history_unavailable",
                    "message_ar": "لم تُحفظ القيمة: سجلّ تغيّرات الإعدادات غير مفعّل بعد.",
                },
            )
        row = await conn.fetchrow(
            """INSERT INTO settings
                (setting_id, tenant_id, scope, key, value, updated_by)
               VALUES ($1, $2::uuid, $3, $4, $5::jsonb, $6)
               ON CONFLICT (tenant_id, scope, key) DO UPDATE
                 SET value = EXCLUDED.value, updated_by = EXCLUDED.updated_by
               RETURNING setting_id, scope, key""",
            setting_id,
            str(user.tenant_id),
            req.scope,
            req.key,
            value,
            str(user.user_id),
        )
    return {
        "setting_id": row["setting_id"],
        "scope": row["scope"],
        "key": row["key"],
        "message_ar": "حُفِظ الإعداد",
    }


async def _history_kept(conn) -> bool:
    return bool(
        await conn.fetchval(
            "SELECT EXISTS (SELECT FROM pg_trigger WHERE tgname = 'settings_keep_history'"
            " AND tgrelid = 'public.settings'::regclass AND tgenabled <> 'D')"
        )
    )


def _json_value(raw):
    return _json.loads(raw) if isinstance(raw, str) else raw


async def _agronomic_settings(conn, tenant_id: str) -> dict:
    """Every agronomic setting, set or not, and its last changes. A stored value that its readers
    refuse is shown as such, never as unset."""
    names = list(AGRONOMIC_SETTINGS)
    scopes, keys = [scope for scope, _ in names], [key for _, key in names]
    rows = await conn.fetch(SETTINGS_SQL, tenant_id, scopes, keys)
    stored = {(row["scope"], row["key"]): row["value"] for row in rows}
    items = []
    for name, setting in AGRONOMIC_SETTINGS.items():
        try:
            number, problem = stored_number(setting, stored.get(name)), None
        except ValueError:
            number, problem = None, "setting_stored_value_invalid"
        raw = _json_value(stored.get(name)) if number is not None else {}
        items.append(
            {**described(setting), "value": number, "problem": problem}
            | {"decided_by": raw.get("decided_by")}
        )
    kept, history = await _history_kept(conn), []
    if kept:
        history = await conn.fetch(
            "SELECT h.scope, h.key, h.previous_value, h.new_value, h.changed_by, h.changed_at"
            " FROM settings_history h"
            " JOIN unnest($2::text[], $3::text[]) AS asked(scope, key) USING (scope, key)"
            " WHERE h.tenant_id = $1::uuid ORDER BY h.change_seq DESC LIMIT 100",
            tenant_id,
            scopes,
            keys,
        )
    return {
        "settings": items,
        "history_kept": kept,
        "history": [
            {
                **{k: row[k] for k in ("scope", "key", "changed_by")},
                "previous": _json_value(row["previous_value"]),
                "new": _json_value(row["new_value"]),
                "changed_at": row["changed_at"].isoformat(),
            }
            for row in history
        ],
    }


@router.get("/api/v1/settings")
async def list_settings(
    scope: str | None = None,
    agronomic: bool = False,
    user: UserSchema = Depends(require_permission(Permission.SETTINGS_VIEW)),
):
    """إعدادات المستأجر (مُرشَّحة اختياريّاً بالنطاق).

    ``agronomic=true``: the agronomic settings alone, with unit, limits and history (ADR-0064).
    """
    async with tenant_connection(user) as conn:
        if agronomic:
            return await _agronomic_settings(conn, str(user.tenant_id))
        if scope:
            rows = await conn.fetch(
                "SELECT setting_id, scope, key, value, updated_by "
                "FROM settings WHERE scope = $1 ORDER BY key",
                scope,
            )
        else:
            rows = await conn.fetch(
                "SELECT setting_id, scope, key, value, updated_by FROM settings ORDER BY scope, key"
            )
    return [
        {
            "setting_id": r["setting_id"],
            "scope": r["scope"],
            "key": r["key"],
            "value": v if isinstance(v := _json_value(r["value"]), dict) else {},
            "updated_by": r["updated_by"],
        }
        for r in rows
    ]
