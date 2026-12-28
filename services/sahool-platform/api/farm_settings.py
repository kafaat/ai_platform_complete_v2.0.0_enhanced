"""Versioned farm settings in v28. Public requests never supply physical keys.

The actor and change id can go through the existing farm event stream. Before/after
values must not: readers of a tenant's event feed need not have this farm's grant.
Only the managed path can append or see those private revisions.
"""

from __future__ import annotations

import json
import math
from uuid import uuid4

from core.authorization import Permission
from fastapi import HTTPException

from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
from api.idempotency import take_lock
from shared.ai.advice_audit_receipt import ADVICE_MAX_AGE_HOURS

PREFIX = "fs1:"
_CODES = {
    "sensor_difference": "sensor",
    "advice_max_age_hours": "age",
    "irrigation_min_efficiency_pct": "eff",
    "ndvi_change": "ndvi",
}


def _definition(label, unit, selectors, maximum, *, exclusive=False, limits=None):
    return {
        "label_ar": label,
        "unit": unit,
        "selectors": list(selectors),
        "minimum": 1 if limits else 0,
        "maximum": maximum,
        "selector_maximum": dict(limits or {}),
        "minimum_exclusive": exclusive,
        "integer": limits is not None,
    }


DEFINITIONS = {
    "sensor_difference": _definition(
        "فرق قراءتي رطوبة التربة", "نقطة مئوية", ["soil_moisture"], 100
    ),
    "advice_max_age_hours": _definition(
        "أقصى عمر للمشورة",
        "ساعة",
        ADVICE_MAX_AGE_HOURS,
        max(ADVICE_MAX_AGE_HOURS.values()),
        limits=ADVICE_MAX_AGE_HOURS,
    ),
    "irrigation_min_efficiency_pct": _definition(
        "أدنى كفاءة للري",
        "٪",
        ["drip", "pivot", "flood", "sprinkler", "subsurface"],
        100,
        exclusive=True,
    ),
    "ndvi_change": _definition("التغير المطلق في مؤشر الغطاء النباتي", "فرق NDVI", ["absolute"], 2),
}


def valid_value(key: str, value: object) -> bool:
    """An empty object explicitly unsets all selectors. No coercion, NaN or booleans."""
    spec = DEFINITIONS[key]
    if not isinstance(value, dict) or value.keys() - set(spec["selectors"]):
        return False
    for name, number in value.items():
        if type(number) not in (int, float) or (spec["integer"] and type(number) is not int):
            return False
        upper = spec["selector_maximum"].get(name, spec["maximum"])
        if not spec["minimum"] <= number <= upper or not math.isfinite(number):
            return False
        if spec["minimum_exclusive"] and number == spec["minimum"]:
            return False
    return True


def decode_object(raw):
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HTTPException(503, "settings_value_unreadable")
    return data


def _storage_key(farm_id, key):
    # v19 farm_id <= 50, v28 key <= 80. The last component has no separator.
    return f"{PREFIX}{farm_id}:{_CODES[key]}"


async def authorize_farm(conn, user, farm_id: str, permission: Permission) -> bool:
    await require_server_farm_scope(conn, user)
    if not allowed_on_server_farm(user, permission, farm_id) or not await conn.fetchval(
        "SELECT 1 FROM farms WHERE tenant_id=$1::uuid AND farm_id=$2",
        str(user.tenant_id),
        farm_id,
    ):
        raise HTTPException(404, "farm_not_found_for_tenant")
    return allowed_on_server_farm(user, Permission.SETTINGS_MANAGE, farm_id)


async def read_farm_settings(conn, farm_id: str) -> dict[str, dict]:
    """Trusted farm from an authorised owner row, inside its tenant-scoped transaction."""
    names = {_storage_key(farm_id, k): k for k in DEFINITIONS}
    rows = await conn.fetch(
        """SELECT s.setting_id,s.key,s.value,s.updated_by,s.updated_at
             FROM settings s JOIN farms f ON f.tenant_id=s.tenant_id
            WHERE f.farm_id=$1 AND s.scope='farm' AND s.key=ANY($2::text[])""",
        farm_id,
        list(names),
    )
    result = {
        k: {
            "setting_id": None,
            "scope": "farm",
            "farm_id": farm_id,
            "key": k,
            "definition": spec,
            "value": {},
            "version": 0,
            "updated_by": None,
            "updated_at": None,
        }
        for k, spec in DEFINITIONS.items()
    }
    for row in rows:
        key = names[row["key"]]
        data = decode_object(row["value"])
        if (
            not row["setting_id"].startswith("farmset_")
            or data.get("farm_id") != farm_id
            or type(data.get("version")) is not int
            or data["version"] < 1
            or not valid_value(key, data.get("value"))
        ):
            raise HTTPException(503, "farm_settings_corrupt")
        result[key].update(
            setting_id=row["setting_id"],
            value=data["value"],
            version=data["version"],
            updated_at=row["updated_at"],
            updated_by=row["updated_by"],
        )
    return result


async def save_farm_setting(conn, user, req):
    from api.platform_runtime import _emit_domain_event

    farm, key, value = req.farm_id, req.key, req.value
    if (
        not farm
        or req.scope != "farm"
        or key not in DEFINITIONS
        or req.expected_version is None
        or not valid_value(key, value)
    ):
        raise HTTPException(422, "invalid_farm_setting")
    tenant, actor = str(user.tenant_id), str(user.user_id)
    physical = _storage_key(farm, key)
    # Serialize even concurrent creates. Re-read after the lock under READ COMMITTED.
    await take_lock(
        conn, "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", tenant + ":" + physical
    )
    await authorize_farm(conn, user, farm, Permission.SETTINGS_MANAGE)
    old = (await read_farm_settings(conn, farm))[key]
    if req.expected_version != old["version"]:
        raise HTTPException(409, "farm_setting_version_conflict")
    if old["value"] == value:
        return {**old, "can_manage": True, "message_ar": "لم تتغير القيمة"}
    version = old["version"] + 1
    data = {"farm_id": farm, "value": value, "version": version}
    current = await conn.fetchrow(
        """INSERT INTO settings(setting_id,tenant_id,scope,key,value,updated_by)
           VALUES ($1,$2::uuid,'farm',$3,$4::jsonb,$5)
           ON CONFLICT (tenant_id,scope,key) DO UPDATE
           SET value=EXCLUDED.value,updated_by=EXCLUDED.updated_by
           WHERE settings.setting_id=$6 AND settings.value->>'version'=$7
           RETURNING setting_id, updated_at""",
        "farmset_" + uuid4().hex,
        tenant,
        physical,
        json.dumps(data, allow_nan=False),
        actor,
        old["setting_id"],
        str(old["version"]),
    )
    if current is None:
        raise HTTPException(409, "farm_setting_version_conflict")
    change_id = "rev_" + uuid4().hex
    revision = {
        "farm_id": farm,
        "key": key,
        "version": version,
        "before": old["value"],
        "after": value,
        "unit": DEFINITIONS[key]["unit"],
    }
    await conn.execute(
        """INSERT INTO settings(setting_id,tenant_id,scope,key,value,updated_by)
           VALUES ($1,$2::uuid,'farm',$3,$4::jsonb,$5)""",
        change_id,
        tenant,
        f"{PREFIX}rev:{current['setting_id']}:{version}",
        json.dumps(revision),
        actor,
    )
    await _emit_domain_event(
        conn, user, "FARM_SETTING_CHANGED", "farm", farm, {"change_id": change_id}, critical=True
    )
    return {
        **old,
        **data,
        **dict(current),
        "updated_by": actor,
        "can_manage": True,
        "message_ar": "حُفِظ الإعداد",
    }


async def revision_at(conn, user, current, version):
    """One exact historical snapshot, accessible with the same farm grant as a write."""
    if not current["setting_id"] or not 1 <= version <= current["version"]:
        raise HTTPException(404, "setting_revision_not_found")
    row = await conn.fetchrow(
        """SELECT setting_id, value, updated_by, created_at FROM settings
             WHERE tenant_id=$1::uuid AND scope='farm' AND key=$2""",
        str(user.tenant_id),
        f"{PREFIX}rev:{current['setting_id']}:{version}",
    )
    if not row:
        raise HTTPException(503, "setting_revision_unavailable")
    data = decode_object(row["value"])
    if (
        data.get("farm_id") != current["farm_id"]
        or data.get("key") != current["key"]
        or type(data.get("version")) is not int
        or data.get("version") != version
        or data.get("unit") != DEFINITIONS[current["key"]]["unit"]
        or not valid_value(current["key"], data.get("before"))
        or not valid_value(current["key"], data.get("after"))
        or not row["setting_id"].startswith("rev_")
    ):
        raise HTTPException(503, "setting_revision_unavailable")
    return {
        **data,
        "change_id": row["setting_id"],
        "updated_by": row["updated_by"],
        "updated_at": row["created_at"],
    }
