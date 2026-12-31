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
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.field_aggregate_ports import fields as field_commands
from api.idempotency import take_lock
from api.platform_runtime import require_permission, tenant_connection
from api.setting_models import (
    FarmTimezoneRequest,
    SettingRequest,
    ValveRuleRequest,
    checked_setting,
)
from shared import valve_rules
from shared.actuation_killswitch import is_safe_direction
from shared.agronomy.agronomic_settings import (
    AGRONOMIC_SETTINGS,
    STORED,
    AgronomicSetting,
    SettingRefused,
    checked_value,
    stored_key,
    stored_value,
)
from shared.farm_clock import farm_zone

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


# ─── Valve rules and the clock they are read on (ADR-0068) ───────
# A rule is on the farm of its field; one that names no field, on the farm of the field its valve is
# registered in, which is the only field it can run for.
_RULES = """
    SELECT r.rule_id, r.name, r.enabled, r.trigger_sensor, r.trigger_operator, r.trigger_threshold,
           r.action_device, r.action_command, r.max_daily_runs, r.cooldown_sec, r.last_triggered,
           r.time_window_start, r.time_window_end, r.days_of_week,
           to_jsonb(r) ->> 'time_basis' AS time_basis,  -- absent before v338
           x.field_id, x.name AS field_name, d.name AS device_name
      FROM automation_rules r
      LEFT JOIN iot_devices d ON d.device_id = r.action_device AND d.tenant_id = r.tenant_id
      LEFT JOIN fields x
        ON x.field_id = COALESCE(r.field_id, d.field_id) AND x.tenant_id = r.tenant_id
"""


async def _farm_rules(conn, tenant: str, farm_id: str) -> tuple[str | None, list[dict]]:
    zone = await conn.fetchval(
        "SELECT timezone FROM farms WHERE tenant_id = $1::uuid AND farm_id = $2", tenant, farm_id
    )
    rows = await conn.fetch(
        _RULES + " WHERE r.tenant_id = $1::uuid AND x.farm_id = $2"
        " ORDER BY x.name, r.action_device, r.created_at, r.rule_id",
        tenant,
        farm_id,
    )
    return zone, [dict(row) for row in rows]


async def _keep_change(conn, user, farm_id: str, subject: str, previous: dict, new: dict) -> None:
    """Who, when, before and after, in a row of ``settings`` of its own. Under the farm's lock, in
    the transaction of the change."""
    kept = await conn.fetch(
        "SELECT key FROM settings"
        " WHERE tenant_id = $1::uuid AND scope = 'farm' AND starts_with(key, $2)",
        str(user.tenant_id),
        subject,
    )
    numbers = [row["key"].removeprefix(subject) for row in kept]
    written = max((int(number) for number in numbers if number.isdecimal()), default=0)
    await conn.execute(
        "INSERT INTO settings (setting_id, tenant_id, scope, key, value, updated_by)"
        " VALUES ($1, $2::uuid, 'farm', $3, $4::jsonb, $5)",
        "set_" + _uuid.uuid4().hex,
        str(user.tenant_id),
        f"{subject}{written + 1}",
        _json.dumps(
            {"farm_id": farm_id, "previous": previous, "new": new}, default=str, ensure_ascii=False
        ),
        str(user.user_id),
    )


#: What the keys of the changes begin with: ``fs1t:<farm>:<n>`` and ``fs1v:<rule>:<n>``.
_ZONE_CHANGES, _RULE_CHANGES = f"{STORED}t:", f"{STORED}v:"


#: How long a save may wait, run a statement, or stand still with its locks held: actuator-service
#: notes the runs of the same rules.
_SAVE_LIMITS = """
    SET LOCAL lock_timeout = '2s';
    SET LOCAL statement_timeout = '5s';
    SET LOCAL idle_in_transaction_session_timeout = '5s'
"""


@asynccontextmanager
async def _one_writer(user, farm_id: str):
    """The transaction of one save. The hours of a rule are saved against the farm's clock, so the
    saves of a farm wait for each other. ``take_lock`` would end the limits after the first lock."""
    try:
        async with tenant_connection(user) as conn:
            await conn.execute(_SAVE_LIMITS)
            await _authorize_farm(conn, user, farm_id, Permission.SETTINGS_MANAGE)
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 68))",
                f"{user.tenant_id}:{farm_id}",
            )
            yield conn
    except Exception as exc:
        # lock_not_available, query_canceled
        if getattr(exc, "sqlstate", None) not in ("55P03", "57014"):
            raise
        raise _refused(
            503,
            "write_in_progress",
            "طلب آخر يكتب على هذه المزرعة الآن. لم يُحفَظ شيء، أعد المحاولة.",
        ) from None


def _the_rule(rules: list[dict], wanted) -> dict:
    """404 for a rule that is not on the farm."""
    rule = next((rule for rule in rules if rule["rule_id"] == wanted), None)
    if rule is None:
        raise _refused(404, "valve_rule_not_found", "لا توجد قاعدة بهذا الرقم في هذه المزرعة.")
    return rule


@router.get("/api/v1/farms/{farm_id}/valve-rules")
async def list_valve_rules(
    farm_id: str,
    user: UserSchema = Depends(require_permission(Permission.SETTINGS_VIEW)),
):
    """قواعد صمامات المزرعة: ساعاتها على توقيت المزرعة وعلى UTC، وما يراجعه صاحبها، وآخر التغييرات."""
    tenant, now = str(user.tenant_id), datetime.now(UTC)
    async with tenant_connection(user) as conn:
        await _authorize_farm(conn, user, farm_id, Permission.SETTINGS_VIEW)
        zone_name, rules = await _farm_rules(conn, tenant, farm_id)
        changes = await conn.fetch(
            "SELECT key, value, updated_by, created_at FROM settings"
            " WHERE tenant_id = $1::uuid AND scope = 'farm'"
            "   AND ((starts_with(key, $2) AND substr(key, length($2) + 1) !~ ':')"
            "     OR (starts_with(key, $3) AND split_part(key, ':', 2) = ANY($4::text[])))"
            " ORDER BY created_at DESC, key LIMIT 100",
            tenant,
            f"{_ZONE_CHANGES}{farm_id}:",
            _RULE_CHANGES,
            [str(rule["rule_id"]) for rule in rules],
        )
        # On no farm: no field, or a valve that is not registered in one. Such a rule never runs.
        # Only who has every farm may be told.
        unplaced = None
        if user.farm_access_all:
            unplaced = await conn.fetchval(
                f"SELECT count(*) FROM ({_RULES} WHERE r.tenant_id = $1::uuid AND x.farm_id IS NULL"
                ") AS unplaced",
                tenant,
            )
    zone = farm_zone(zone_name)
    return {
        "farm_id": farm_id,
        "can_manage": allowed_on_server_farm(user, Permission.SETTINGS_MANAGE, farm_id),
        "timezone": zone_name,
        "timezone_valid": zone is not None,
        "utc_offset_minutes": zone and valve_rules.offset_of(zone, now).total_seconds() / 60,
        "clocks_move": zone and valve_rules.moves_its_clocks(zone, now),
        "rules": [valve_rules.shown_rule(rule, rules, zone_name, now) for rule in rules],
        "rules_version": valve_rules.rules_version_of(rules, zone_name, now),
        "rules_without_farm": unplaced,
        "history": [
            {
                "rule_id": key.split(":")[1]
                if (key := row["key"]).startswith(_RULE_CHANGES)
                else None,
                "previous": kept.get("previous"),
                "new": kept.get("new"),
                "changed_by": row["updated_by"],
                "changed_at": row["created_at"],
            }
            for row in changes
            if isinstance(kept := _json_value(row["value"]), dict)
        ],
    }


@router.put("/api/v1/farms/{farm_id}/timezone")
async def set_farm_timezone(
    farm_id: str,
    req: FarmTimezoneRequest,
    user: UserSchema = Depends(require_permission(Permission.SETTINGS_MANAGE)),
):
    """يحدّد توقيت مزرعة قائمة. الساعات المكتوبة لقواعدها تبقى أرقامها وتتحرّك معه أوقاتها."""
    try:
        name = req.checked()
    except SettingRefused as exc:
        raise _refused(422, exc.code, exc.message_ar) from exc
    tenant, now = str(user.tenant_id), datetime.now(UTC)
    async with _one_writer(user, farm_id) as conn:
        zone_name, rules = await _farm_rules(conn, tenant, farm_id)
        if zone_name == req.expected_timezone and req.expected_rules != (
            valve_rules.rules_version_of(rules, zone_name, now)
        ):
            raise _refused(
                409,
                "valve_rules_changed_meanwhile",
                "تغيّرت قواعد تتحرّك مع توقيت المزرعة بعد أن قرأتها. راجعها ثم احفظ.",
            )
        saved = await field_commands.set_farm_timezone(
            conn,
            farm_id=farm_id,
            tenant_id=tenant,
            timezone=name,
            seen=req.expected_timezone,
        )
        if not saved:
            raise _refused(
                409,
                "farm_timezone_changed_meanwhile",
                "تغيّر توقيت المزرعة بعد أن قرأته. راجعه ثم احفظ.",
            )
        if changed := name != req.expected_timezone:
            before, after = {"timezone": req.expected_timezone}, {"timezone": name}
            await _keep_change(conn, user, farm_id, f"{_ZONE_CHANGES}{farm_id}:", before, after)
    return {
        "farm_id": farm_id,
        "timezone": name,
        "message_ar": "حُفِظ توقيت المزرعة" if changed else "لم يتغيّر توقيت المزرعة",
    }


@router.patch("/api/v1/farms/{farm_id}/valve-rules/{rule_id}")
async def update_valve_rule(
    farm_id: str,
    rule_id: str,
    req: ValveRuleRequest,
    user: UserSchema = Depends(require_permission(Permission.SETTINGS_MANAGE)),
):
    """يعدّل ساعات قاعدة فتح وأيّامها وحدّها ومهلتها، أو يحوّل قاعدة قديمة إلى توقيت المزرعة. الإغلاق
    لا يُقيَّد، ومدّة الفتح القصوى والإيقاف الطارئ لا يُعدَّلان من هنا."""
    tenant, now, asked = str(user.tenant_id), datetime.now(UTC), req.asked()
    async with _one_writer(user, farm_id) as conn:
        try:
            wanted = _uuid.UUID(rule_id)
        except ValueError:
            wanted = None
        # Before any lock: a rule of another farm is not touched, and one that closes never waits.
        rule = _the_rule((await _farm_rules(conn, tenant, farm_id))[1], wanted)
        if is_safe_direction(rule["action_command"]):
            raise _refused(422, *valve_rules.CLOSE_IS_NEVER_LIMITED)
        # The run that the actuator is writing down is waited for: a conversion reads it. Not FOR
        # UPDATE: device_commands_log names the rule, and a queued command would wait for this save.
        await conn.execute(
            "SELECT 1 FROM automation_rules WHERE tenant_id = $1::uuid AND rule_id = $2"
            " FOR NO KEY UPDATE",
            tenant,
            wanted,
        )
        zone_name, rules = await _farm_rules(conn, tenant, farm_id)
        rule = _the_rule(rules, wanted)
        if req.expected_version != valve_rules.version_of(rule, zone_name, now):
            raise _refused(
                409,
                "valve_rule_changed_meanwhile",
                "تغيّرت القاعدة أو توقيت المزرعة بعد أن قرأتها. راجعها ثم احفظ.",
            )
        try:
            if converts := "convert" in asked:
                if len(asked) > 1:
                    raise SettingRefused(
                        "rule_conversion_alone", "يُحوَّل التوقيت وحده، ثم تُعدَّل القيم."
                    )
                values = valve_rules.checked_conversion(
                    rule, req.convert, farm_zone(zone_name), now
                )
            else:
                values = valve_rules.checked_edit(rule, asked)
        except SettingRefused as exc:
            raise _refused(422, exc.code, exc.message_ar) from exc
        ran = values.pop("last_reset_date", None)
        if converts:
            values |= {"time_basis": valve_rules.FARM, "timezone": zone_name}
        before = {name: rule[name] for name in values if name in rule}
        if changed := before != values:
            new = {name: rule[name] for name in valve_rules.EDITABLE} | values
            row = [new[name] for name in valve_rules.EDITABLE]
            if converts:
                # The day of the last run becomes the farm's, so that a limit of one a day holds.
                await conn.execute(
                    """UPDATE automation_rules
                          SET time_basis = 'farm_local', time_window_start = $3,
                              time_window_end = $4, days_of_week = $5, last_reset_date = $6
                        WHERE tenant_id = $1::uuid AND rule_id = $2""",
                    tenant,
                    wanted,
                    *row[:3],
                    ran,
                )
            else:
                await conn.execute(
                    """UPDATE automation_rules
                          SET time_window_start = $3, time_window_end = $4, days_of_week = $5,
                              max_daily_runs = $6, cooldown_sec = $7
                        WHERE tenant_id = $1::uuid AND rule_id = $2""",
                    tenant,
                    wanted,
                    *row,
                )
            await _keep_change(conn, user, farm_id, f"{_RULE_CHANGES}{wanted}:", before, values)
    return {
        "farm_id": farm_id,
        "rule_id": str(wanted),
        "message_ar": "حُفِظت القاعدة" if changed else "لم تتغيّر القاعدة",
    }


# Service cards are a read-only settings view. Never forward a user credential or host.
# Public card name -> expected readiness owner, deployment setting, internal default.
PROBES = {
    "auth-service": ("auth", "AUTH_SERVICE_URL", "http://sahool-auth:8000"),
    "indicators-service": (
        "indicators-service",
        "INDICATORS_SERVICE_URL",
        "http://sahool-indicators-service:8000",
    ),
    "vegetation-service": (
        "vegetation-analysis-service",
        "VEGETATION_SERVICE_URL",
        "http://sahool-vegetation-analysis:8000",
    ),
    "weather-service": (
        "weather-service",
        "WEATHER_SERVICE_URL",
        "http://sahool-weather-service:8000",
    ),
    "soil-service": ("soil-service", "SOIL_SERVICE_URL", "http://sahool-soil-service:8000"),
    "supervisor-agent": (
        "supervisor-agent",
        # This agent calls the platform. Query only a separate, deployment-owned
        # readiness observer, never the agent's business API as a dependency.
        "SAHOOL_SUPERVISOR_READINESS_FEED",
        "",
    ),
    "notification-agent": (
        "notification-agent",
        "NOTIFICATION_AGENT_URL",
        "http://sahool-notification-agent:8123",
    ),
}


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
    owner, setting, _ = PROBES[name]
    base = os.getenv(setting, PROBES[name][2]).rstrip("/")
    if not base:
        return {"name": name, "status": "unknown", "latency": None}
    started = time.monotonic()
    try:
        response = await asyncio.wait_for(client.get(f"{base}/readyz"), timeout=3)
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
