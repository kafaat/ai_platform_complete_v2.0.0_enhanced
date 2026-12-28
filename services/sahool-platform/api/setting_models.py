"""api/setting_models.py — نماذج الإعدادات (Settings).
====================================================================
شريحة من تفكيك ``api/main.py`` (نمط B1): استخراج كتلة نموذج «الإعدادات».

نطاقات الإعدادات: منصّة/مزرعة/ريّ/إشعارات (platform/farm/irrigation/notification)
بمفتاح+قيمة (JSON) لكلّ مستأجِر.

pydantic + stdlib + سجلّ القيم الزراعيّة (shared/agronomy/agronomic_settings.py). single-consumer: api/routers/settings.py.
"""

from __future__ import annotations

import json

from pydantic import BaseModel, Field

from shared.agronomy.agronomic_settings import (
    ADVICE_AGE,
    AGRONOMIC_SETTINGS,
    MINIMUM_EFFICIENCY,
    SettingRefused,
    checked_value,
)


# ─── الإعدادات (Settings) — منصّة/مزرعة/ريّ/إشعارات — (v28) ───────
class SettingRequest(BaseModel):
    scope: str = Field(pattern="^(platform|farm|irrigation|notification)$")
    key: str = Field(min_length=1, max_length=80)
    value: dict | None = None


#: Written by the platform itself; the row's own ``created_at`` is what it means.
_SYSTEM_KEYS = {("irrigation", "water_report_times_since")}
_MAX_VALUE_CHARS = 262_144  # a farm's configuration may carry a small logo


def checked_setting(scope: str, key: str, value: dict | None) -> str:
    """The JSON to store, or ``SettingRefused``."""
    if (scope, key) in _SYSTEM_KEYS:
        raise SettingRefused("setting_is_written_by_the_system", "هذا الإعداد يكتبه النظام وحده.")
    if setting := AGRONOMIC_SETTINGS.get((scope, key)):
        value = checked_value(setting, value)
    elif (name := key.strip().casefold()).startswith((ADVICE_AGE, MINIMUM_EFFICIENCY)) or name in {
        known for _, known in AGRONOMIC_SETTINGS
    }:
        # Under another scope, or with a spelling nobody reads: it would be saved and never used.
        raise SettingRefused("setting_unknown", "لا يوجد إعداد زراعيّ بهذا الاسم في هذا النطاق.")
    elif (scope, key) == ("platform", "alert_thresholds"):
        from api.alert_rules import refused_threshold

        if (name := refused_threshold(value or {})) is not None:
            raise SettingRefused("alert_threshold_invalid", f"عتبة تنبيه غير صالحة: {name}")
    try:
        text = json.dumps(value or {}, allow_nan=False, ensure_ascii=False)
        text.encode()  # half of a character pair is no text, and the database refuses it
    except (ValueError, RecursionError) as exc:
        raise SettingRefused("setting_not_json", "في القيمة رقم غير منتهٍ أو تداخل عميق.") from exc
    if len(text) > _MAX_VALUE_CHARS or "\\u0000" in text:
        raise SettingRefused("setting_too_large", "القيمة أكبر من المسموح أو فيها محرف غير صالح.")
    return text
