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

import asyncio
import json as _json
import os
import time
import uuid as _uuid

import httpx
from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.idempotency import take_lock
from api.platform_runtime import require_permission, tenant_connection
from api.setting_models import SettingRequest, checked_setting
from shared.agronomy.agronomic_settings import (
    AGRONOMIC_SETTINGS,
    STORED,
    AgronomicSetting,
    SettingRefused,
    checked_value,
    stored_key,
    stored_value,
)

router = APIRouter()


def _refused(status: int, code: str, message_ar: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message_ar": message_ar})


@router.put("/api/v1/settings")
async def upsert_setting(
    req: SettingRequest,
    user: UserSchema = Depends(require_permission(Permission.SETTINGS_MANAGE)),
):
    """يحفظ/يحدّث إعداداً (upsert idempotent لكلّ مستأجر+نطاق+مفتاح).

    An agronomic setting (ADR-0064) is one farm's: a number within its limits and who decided it;
    ``{}`` unsets it. ``expected_version`` is the version it was read with.
    """
    try:
        if req.agronomic:
            value = checked_value(AGRONOMIC_SETTINGS[req.key], req.value)
        else:
            value = checked_setting(req.scope, req.key, req.value)
    except SettingRefused as exc:
        raise _refused(422, exc.code, exc.message_ar) from exc
    if req.agronomic and (req.farm_id is None or req.expected_version is None):
        raise _refused(
            422, "setting_needs_farm_and_version", "حدّد المزرعة وإصدار القيمة التي قرأتها."
        )
    if not req.agronomic and (req.farm_id is not None or req.expected_version is not None):
        raise _refused(422, "setting_is_not_per_farm", "هذا الإعداد للشركة كلّها لا لمزرعة.")

    async with tenant_connection(user) as conn:
        if req.agronomic:
            await _authorize_farm(conn, user, req.farm_id, Permission.SETTINGS_MANAGE)
            return await _save_farm_setting(conn, user, req, value)
        row = await conn.fetchrow(
            """INSERT INTO settings
                (setting_id, tenant_id, scope, key, value, updated_by)
               VALUES ($1, $2::uuid, $3, $4, $5::jsonb, $6)
               ON CONFLICT (tenant_id, scope, key) DO UPDATE
                 SET value = EXCLUDED.value, updated_by = EXCLUDED.updated_by
               RETURNING setting_id, scope, key""",
            "set_" + _uuid.uuid4().hex[:12],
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


async def _authorize_farm(conn, user, farm_id: str, permission: Permission) -> None:
    """404 for a farm that is not there and for one the caller has no such right on: the answer
    does not say which. The scope is the server's (ADR-0053), whatever the enforcement switch."""
    await require_server_farm_scope(conn, user)
    if not (
        farm_id.isprintable()
        and allowed_on_server_farm(user, permission, farm_id)
        and await conn.fetchval(
            "SELECT 1 FROM farms WHERE tenant_id = $1::uuid AND farm_id = $2",
            str(user.tenant_id),
            farm_id,
        )
    ):
        raise _refused(404, "farm_not_found_for_tenant", "لا توجد مزرعة بهذا الرقم ضمن صلاحيّتك.")


_SETTING_OF = {setting.code: setting for setting in AGRONOMIC_SETTINGS.values()}


def _changes_of(farm_id: str) -> str:
    """What the keys of the farm's changes begin with; ``<code>:<version>`` follows."""
    return f"{STORED}r:{farm_id}:"


def _change(row, farm_id: str) -> dict | None:
    """One kept change. Its key says of what and which, so a row that somebody spoilt hides neither
    itself nor the others. ``None`` for a farm whose id begins with this one's and a colon."""
    code, _, version = row["key"].removeprefix(_changes_of(farm_id)).rpartition(":")
    if (setting := _SETTING_OF.get(code)) is None or not version.isdecimal():
        return None
    kept, spoilt = _json_value(row["value"]), {"problem": "setting_stored_value_invalid"}
    kept = kept if isinstance(kept, dict) else {}
    return {
        "key": setting.key,
        "version": int(version),
        "unit_ar": setting.unit_ar,
        "changed_by": row["updated_by"],
        "changed_at": row["created_at"],
    } | {
        side: kept[side] if isinstance(kept.get(side), dict) else spoilt
        for side in ("previous", "new")
    }


def _shown(setting: AgronomicSetting, farm_id: str, stored) -> tuple[dict, str | None]:
    """The value and what is wrong with it. One that its readers refuse is never shown as unset."""
    if stored is None:
        return {}, None
    try:
        return stored_value(setting, farm_id, stored), None
    except ValueError:
        return {}, "setting_stored_value_invalid"


async def _save_farm_setting(conn, user, req: SettingRequest, value: dict) -> dict:
    """One change: the value, and beside it a row of its own with what was there. Both or neither."""
    setting, tenant, actor = AGRONOMIC_SETTINGS[req.key], str(user.tenant_id), str(user.user_id)
    key = stored_key(req.farm_id, setting)
    await take_lock(
        conn, "SELECT pg_advisory_xact_lock(hashtextextended($1, 64))", f"{tenant}:{key}"
    )
    # The keys of the changes count the versions, so what somebody spoilt can still be replaced. No
    # code is a number, so a number after this one's colon is a version of this farm's setting.
    changes = f"{_changes_of(req.farm_id)}{setting.code}:"
    kept = await conn.fetch(
        "SELECT key FROM settings"
        " WHERE tenant_id = $1::uuid AND scope = 'farm' AND starts_with(key, $2)",
        tenant,
        changes,
    )
    numbers = [row["key"].removeprefix(changes) for row in kept]
    version = max((int(number) for number in numbers if number.isdecimal()), default=0)
    if req.expected_version != version:
        raise _refused(
            409, "setting_changed_meanwhile", "تغيّرت القيمة بعد أن قرأتها. أعد فتحها ثم احفظ."
        )
    stored = await conn.fetchval(
        "SELECT value FROM settings WHERE tenant_id = $1::uuid AND scope = 'farm' AND key = $2",
        tenant,
        key,
    )
    previous, problem = _shown(setting, req.farm_id, stored)
    answer = {"scope": "farm", "key": req.key, "farm_id": req.farm_id}
    if previous == value and problem is None:
        return {**answer, "version": version, "message_ar": "لم تتغيّر القيمة"}
    version += 1
    change = {
        "farm_id": req.farm_id,
        "version": version,
        "previous": {"problem": problem} if problem else previous,
        "new": value,
    }
    for name, row in (
        (f"{changes}{version}", change),
        (key, {"farm_id": req.farm_id, "version": version, "value": value}),
    ):
        await conn.execute(
            """INSERT INTO settings (setting_id, tenant_id, scope, key, value, updated_by)
               VALUES ($1, $2::uuid, 'farm', $3, $4::jsonb, $5)
               ON CONFLICT (tenant_id, scope, key) DO UPDATE
                 SET value = EXCLUDED.value, updated_by = EXCLUDED.updated_by""",
            "set_" + _uuid.uuid4().hex,
            tenant,
            name,
            _json.dumps(row, allow_nan=False, ensure_ascii=False),
            actor,
        )
    return {**answer, "version": version, "message_ar": "حُفِظ الإعداد"}


def _json_value(raw):
    return _json.loads(raw) if isinstance(raw, str) else raw


async def _farm_settings(conn, user, farm_id: str) -> dict:
    """Every agronomic setting of the farm, set or not, and its last changes. In one statement: a
    save between two would pair a value with the version of the next one."""
    kept_of = _changes_of(farm_id)
    rows = await conn.fetch(
        "SELECT key, value, updated_by, created_at FROM settings"
        " WHERE tenant_id = $1::uuid AND scope = 'farm'"
        "   AND (key = ANY($2::text[]) OR starts_with(key, $3))"
        " ORDER BY created_at DESC, key",
        str(user.tenant_id),
        [stored_key(farm_id, setting) for setting in AGRONOMIC_SETTINGS.values()],
        kept_of,
    )
    changes = [row for row in rows if row["key"].startswith(kept_of)]
    history = [change for row in changes if (change := _change(row, farm_id))]
    versions: dict[str, int] = {}
    for change in history:
        versions[change["key"]] = max(change["version"], versions.get(change["key"], 0))
    stored, items = {row["key"]: row["value"] for row in rows}, []
    for key, setting in AGRONOMIC_SETTINGS.items():
        value, problem = _shown(setting, farm_id, stored.get(stored_key(farm_id, setting)))
        items.append(
            {
                "scope": "farm",
                "key": key,
                "label_ar": setting.label_ar,
                "unit_ar": setting.unit_ar,
                "minimum": setting.minimum,
                "maximum": setting.maximum,
                "used_by_ar": setting.used_by_ar,
                "value": value.get("value"),
                "decided_by": value.get("decided_by"),
                "problem": problem,
                "version": versions.get(key, 0),
            }
        )
    return {
        "farm_id": farm_id,
        "can_manage": allowed_on_server_farm(user, Permission.SETTINGS_MANAGE, farm_id),
        "settings": items,
        "history": history[:100],
    }


@router.get("/api/v1/settings")
async def list_settings(
    scope: str | None = None,
    farm_id: str | None = None,
    user: UserSchema = Depends(require_permission(Permission.SETTINGS_VIEW)),
    view: str | None = None,
):
    """إعدادات المستأجر (مُرشَّحة اختياريّاً بالنطاق).

    ``farm_id``: the agronomic settings of that farm alone, with unit, limits and history
    (ADR-0064). Without it they are not listed: not everybody who reads the list has that farm.
    """
    if view is not None:
        if view != "service-health" or scope is not None or farm_id is not None:
            raise HTTPException(422, "invalid_settings_view")
        return JSONResponse(
            await service_health_snapshot(), headers={"Cache-Control": "private, no-store"}
        )
    async with tenant_connection(user) as conn:
        if farm_id is not None:
            await _authorize_farm(conn, user, farm_id, Permission.SETTINGS_VIEW)
            return await _farm_settings(conn, user, farm_id)
        rows = await conn.fetch(
            "SELECT setting_id, scope, key, value, updated_by FROM settings"
            " WHERE ($1::text IS NULL OR scope = $1) AND NOT starts_with(key, $2)"
            " ORDER BY scope, key",
            scope or None,
            STORED,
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


# Service cards are a read-only settings view. Never forward a user credential or host.
# Public card name -> expected readiness owner, deployment setting, internal default.
AUTH_SERVICE_PROBE = ("auth", "AUTH_SERVICE_URL", "http://sahool-auth:8000")
INDICATORS_SERVICE_PROBE = (
    "indicators-service",
    "INDICATORS_SERVICE_URL",
    "http://sahool-indicators-service:8000",
)
VEGETATION_SERVICE_PROBE = (
    "vegetation-analysis-service",
    "VEGETATION_SERVICE_URL",
    "http://sahool-vegetation-analysis:8000",
)
WEATHER_SERVICE_PROBE = (
    "weather-service",
    "WEATHER_SERVICE_URL",
    "http://sahool-weather-service:8000",
)
SOIL_SERVICE_PROBE = ("soil-service", "SOIL_SERVICE_URL", "http://sahool-soil-service:8000")
NOTIFICATION_AGENT_PROBE = (
    "notification-agent",
    "NOTIFICATION_AGENT_URL",
    "http://sahool-notification-agent:8123",
)
SUPERVISOR_PROBE = ("supervisor-agent", "SAHOOL_SUPERVISOR_READINESS_FEED", "")
PROBES = {
    "supervisor-agent": SUPERVISOR_PROBE,
    "auth-service": AUTH_SERVICE_PROBE,
    "indicators-service": INDICATORS_SERVICE_PROBE,
    "vegetation-service": VEGETATION_SERVICE_PROBE,
    "weather-service": WEATHER_SERVICE_PROBE,
    "soil-service": SOIL_SERVICE_PROBE,
    "notification-agent": NOTIFICATION_AGENT_PROBE,
}


def _base(probe: tuple[str, str, str]) -> str:
    return os.getenv(probe[1], probe[2]).rstrip("/")


def _request(client: httpx.AsyncClient, name: str):
    # Keep each host and path pair visible to the cross-service contract guard.
    if name == "supervisor-agent":
        return client.get(f"{_base(SUPERVISOR_PROBE)}/readyz")
    if name == "auth-service":
        return client.get(f"{_base(AUTH_SERVICE_PROBE)}/readyz")
    if name == "indicators-service":
        return client.get(f"{_base(INDICATORS_SERVICE_PROBE)}/readyz")
    if name == "vegetation-service":
        return client.get(f"{_base(VEGETATION_SERVICE_PROBE)}/readyz")
    if name == "weather-service":
        return client.get(f"{_base(WEATHER_SERVICE_PROBE)}/readyz")
    if name == "soil-service":
        return client.get(f"{_base(SOIL_SERVICE_PROBE)}/readyz")
    if name == "notification-agent":
        return client.get(f"{_base(NOTIFICATION_AGENT_PROBE)}/readyz")
    raise KeyError(name)


def _verdict(response: httpx.Response, expected: str) -> str:
    if response.status_code in (401, 403):
        return "forbidden"
    if response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return "unknown"
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("service") != expected:
        return "unknown"
    if payload.get("component", expected) != expected:
        return "unknown"
    if response.status_code == 200 and payload.get("status") == "ready":
        return "ok" if payload.get("ready", True) is True else "unknown"
    if response.status_code >= 500 or payload.get("status") in (
        "degraded",
        "not_ready",
        "unhealthy",
    ):
        return "error"
    return "unknown"


async def _probe(client: httpx.AsyncClient, name: str) -> dict:
    # Query an independent observer only. The supervisor already calls the platform.
    if name == "supervisor-agent" and not _base(SUPERVISOR_PROBE).strip():
        return {"name": name, "status": "unknown", "latency": None}
    owner = PROBES[name][0]
    started = time.monotonic()
    try:
        response = await asyncio.wait_for(_request(client, name), timeout=3)
        status = _verdict(response, owner)
    except (TimeoutError, httpx.ConnectError, httpx.TimeoutException):
        status = "error"
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError):
        status = "unknown"
    return {"name": name, "status": status, "latency": int((time.monotonic() - started) * 1000)}


async def service_health_snapshot() -> dict:
    async with httpx.AsyncClient(timeout=2.5, follow_redirects=False, trust_env=False) as client:
        cards = await asyncio.gather(*(_probe(client, name) for name in PROBES))
    return {"component": "service-health", "services": cards}
