"""api/setting_models.py — نماذج الإعدادات (Settings).
====================================================================
شريحة من تفكيك ``api/main.py`` (نمط B1): استخراج كتلة نموذج «الإعدادات».

نطاقات الإعدادات: منصّة/مزرعة/ريّ/إشعارات (platform/farm/irrigation/notification)
بمفتاح+قيمة (JSON) لكلّ مستأجِر.

pydantic + stdlib + سجلّ القيم الزراعيّة (shared/agronomy/agronomic_settings.py). single-consumer: api/routers/settings.py.
"""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from shared.agronomy.agronomic_settings import (
    ADVICE_AGE,
    AGRONOMIC_SETTINGS,
    MINIMUM_EFFICIENCY,
    STORED,
    SettingRefused,
)
from shared.valve_rules import checked_zone


# ─── الإعدادات (Settings) — منصّة/مزرعة/ريّ/إشعارات — (v28) ───────
class SettingRequest(BaseModel):
    scope: str = Field(pattern="^(platform|farm|irrigation|notification)$")
    key: str = Field(min_length=1, max_length=80)
    value: dict | None = None
    #: An agronomic setting is one farm's, and is changed only from the version that was read.
    farm_id: str | None = Field(default=None, min_length=1, max_length=50)
    expected_version: int | None = Field(default=None, ge=0)

    @property
    def agronomic(self) -> bool:
        return self.scope == "farm" and self.key in AGRONOMIC_SETTINGS


class FarmTimezoneRequest(BaseModel):
    """``expected_timezone``: the zone the form was opened with, ``null`` when there was none.
    ``expected_rules``: the ``rules_version`` of the list the person saw, whose hours move with it."""

    model_config = ConfigDict(extra="allow")

    timezone: Any
    expected_timezone: str | None
    expected_rules: str

    def checked(self) -> str:
        """The new zone, or ``SettingRefused``."""
        if self.model_extra:
            raise SettingRefused(
                "farm_timezone_alone",
                f"لا يُحفَظ هنا غير توقيت المزرعة: {str(min(self.model_extra))[:60]}.",
            )
        seen = self.expected_timezone or ""
        if "\x00" in seen or any("\ud800" <= c <= "\udfff" for c in seen):
            raise SettingRefused("farm_timezone_invalid", "توقيت المزرعة الذي قرأته غير مقروء.")
        return checked_zone(self.timezone)


class ValveRuleRequest(BaseModel):
    """Some of the settings of an opening rule, or ``convert`` alone (ADR-0068). The values are
    checked in ``shared/valve_rules.py``, which says in Arabic why one is refused."""

    model_config = ConfigDict(extra="allow")

    expected_version: str
    time_window_start: Any = None
    time_window_end: Any = None
    days_of_week: Any = None
    max_daily_runs: Any = None
    cooldown_sec: Any = None
    convert: Any = None

    def asked(self) -> dict[str, Any]:
        return self.model_dump(exclude_unset=True, exclude={"expected_version"})


#: Written by the platform itself; the row's own ``created_at`` is what it means.
_SYSTEM_KEYS = {("irrigation", "water_report_times_since")}
_MAX_VALUE_BYTES = 262_144  # a farm's configuration may carry a small logo


def checked_setting(scope: str, key: str, value: dict | None) -> str:
    """The JSON to store for a setting of the company, or ``SettingRefused``."""
    if not key.isprintable() or key != key.strip():
        # An invisible character makes another name of it, and the database refuses some.
        raise SettingRefused("setting_unknown", "في اسم الإعداد مسافة أو محرف لا يُرى.")
    if (scope, key) in _SYSTEM_KEYS or key.startswith(STORED):
        raise SettingRefused("setting_is_written_by_the_system", "هذا الإعداد يكتبه النظام وحده.")
    if (name := key.casefold()).startswith((ADVICE_AGE, MINIMUM_EFFICIENCY, "links.")) or (
        name in AGRONOMIC_SETTINGS
    ):
        # Under another scope, or with a spelling nobody reads: it would be saved and never used.
        raise SettingRefused("setting_unknown", "لا يوجد إعداد زراعيّ بهذا الاسم في هذا النطاق.")
    if (scope, key) == ("platform", "alert_thresholds"):
        from api.alert_rules import refused_threshold

        if (name := refused_threshold(value or {})) is not None:
            raise SettingRefused("alert_threshold_invalid", f"عتبة تنبيه غير صالحة: {name}")
    try:
        text = json.dumps(value or {}, allow_nan=False, ensure_ascii=False)
        size = len(text.encode())  # raises for half of a character pair, which is no text
    except (ValueError, RecursionError) as exc:
        raise SettingRefused("setting_not_json", "في القيمة رقم غير منتهٍ أو تداخل عميق.") from exc
    if re.search(r"(?<!\\)(?:\\\\)*\\u0000", text):  # the database holds no such character
        raise SettingRefused("setting_not_json", "في القيمة محرف غير صالح.")
    if size > _MAX_VALUE_BYTES:
        raise SettingRefused("setting_too_large", "القيمة أكبر من المسموح (256 كيلوبايت).")
    return text
