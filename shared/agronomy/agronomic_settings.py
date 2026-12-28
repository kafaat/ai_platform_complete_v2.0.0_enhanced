"""The agronomic values a farm sets for itself (ADR-0064).

One list for every writer, reader and screen. A value nobody set is unset: readers do what they did
before the setting existed and nobody invents a number. ``minimum`` and ``maximum`` keep typing errors
out and never pass a limit of safety or of the owner; they recommend nothing. Pure, no I/O.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class AgronomicSetting:
    scope: str
    key: str
    label_ar: str
    unit_ar: str
    minimum: float
    maximum: float
    used_by_ar: str


SENSOR_DIFFERENCE = ("farm", "soil_moisture_accepted_difference")
NDVI_CHANGE = ("farm", "ndvi_change_from")
ADVICE_AGE = "advice_max_age_hours."
MINIMUM_EFFICIENCY = "minimum_application_efficiency_pct."

#: The owner's maxima (ADR-0055, 26 Dec 2026) in hours, under the kinds ``_age_limit`` knows.
_ADVICE_AGES = {
    "irrigation": ("الريّ", 24),
    "fertigation": ("التسميد مع الريّ", 24),
    "soil": ("التسميد وأعمال التربة", 48),
    "pesticides": ("وقاية النبات", 48),
    "other": ("بقيّة العمليّات", 72),
}
#: ``irrigation_method.py`` of the platform, and the one more that the season form offers.
_METHODS = {
    "flood": "الغمر",
    "furrow": "الأخاديد",
    "sprinkler": "المرشّات",
    "pivot": "المحوريّ",
    "drip": "التقطير",
    "subsurface": "تحت السطحيّ",
}

AGRONOMIC_SETTINGS: dict[tuple[str, str], AgronomicSetting] = {
    (s.scope, s.key): s
    for s in (
        AgronomicSetting(
            *SENSOR_DIFFERENCE,
            "الفرق المقبول بين مجسّي رطوبة في عمق واحد",
            "نقطة مئويّة",
            0.1,
            10,
            "لقطة التربة، وبداية الميزان المائيّ من المجسّ",
        ),
        AgronomicSetting(
            *NDVI_CHANGE,
            "أصغر تغيّر في NDVI بين صورتين يُصنَّف تغيّراً",
            "NDVI",
            0.02,
            0.2,
            "خريطة التغيّر بين صورتين",
        ),
        *(
            AgronomicSetting(
                "irrigation" if kind in ("irrigation", "fertigation") else "farm",
                ADVICE_AGE + kind,
                f"أقصى عمر للنصيحة قبل التنفيذ: {name}",
                "ساعة",
                1,
                hours,
                "بدء التنفيذ من قرار بُني على نصيحة. لا يمسّ أوامر الإغلاق.",
            )
            for kind, (name, hours) in _ADVICE_AGES.items()
        ),
        *(
            AgronomicSetting(
                "irrigation",
                MINIMUM_EFFICIENCY + method,
                f"أقلّ كفاءة ريّ مقبولة: {name}",
                "٪",
                20,
                95,
                "توصية الريّ: تنبيه في اليدويّ، ومنع للتشغيل الآليّ. لا يغيّر حساب الماء المسجَّل.",
            )
            for method, name in _METHODS.items()
        ),
    )
}


class SettingRefused(ValueError):
    """``code`` for a program, ``message_ar`` for the person who sent the value."""

    def __init__(self, code: str, message_ar: str) -> None:
        super().__init__(code)
        self.code, self.message_ar = code, message_ar


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def checked_value(setting: AgronomicSetting, value: Mapping[str, Any] | None) -> dict[str, Any]:
    """What is stored for ``value``: ``{}`` unsets it, else a number in range and who decided it."""
    if not value:
        return {}
    if set(value) != {"value", "decided_by"}:
        raise SettingRefused(
            "setting_shape_invalid", "أرسل القيمة وصاحبَ قرارها (value، decided_by) وحدهما."
        )
    number, decided_by = _number(value["value"]), value["decided_by"]
    if number is None or not setting.minimum <= number <= setting.maximum:
        raise SettingRefused(
            "setting_out_of_range",
            f"{setting.label_ar}: رقم بين {setting.minimum:g} و{setting.maximum:g} {setting.unit_ar}.",
        )
    if (
        not isinstance(decided_by, str)
        or not 3 <= len(decided_by.strip()) <= 300
        or sum(c.isalnum() for c in decided_by) < 3  # invisible characters name nobody
        or any("\ud800" <= c <= "\udfff" for c in decided_by)
    ):
        raise SettingRefused(
            "setting_source_missing",
            "اكتب من قرّر القيمة ومستنده: 3 أحرف أو أرقام على الأقلّ، وحتى 300 محرف.",
        )
    return {"value": number, "decided_by": decided_by.strip()}


def stored_number(setting: AgronomicSetting, stored: Any) -> float | None:
    """The number a reader applies, or ``None`` when nobody set one.

    ``ValueError`` when something is stored that the writer would refuse: somebody meant a value
    there, so a reader must not take it for unset.
    """
    value = json.loads(stored) if isinstance(stored, (str, bytes)) else stored
    if value is None or value == {}:
        return None
    if not isinstance(value, Mapping):
        raise SettingRefused("setting_shape_invalid", "القيمة المخزّنة غير مفهومة.")
    return checked_value(setting, value)["value"]


#: For ``conn.fetch(SETTINGS_SQL, tenant_id, scopes, keys)``; RLS holds the tenant as well.
SETTINGS_SQL = (
    "SELECT s.scope, s.key, s.value FROM settings s"
    " JOIN unnest($2::text[], $3::text[]) AS asked(scope, key) USING (scope, key)"
    " WHERE s.tenant_id = $1::uuid"
)


async def read_settings(
    conn: Any, tenant_id: str, names: Any, *, broken: set[tuple[str, str]] | None = None
) -> dict[tuple[str, str], float]:
    """The set ones among ``names``. In a savepoint: the caller's transaction outlives a failure,
    which is raised, because "could not be read" is not "unset". A caller that can tell which of
    them it needs passes ``broken``: the ones whose stored value is no value are named there."""
    names = list(names)
    async with conn.transaction():
        rows = await conn.fetch(
            SETTINGS_SQL, str(tenant_id), [scope for scope, _ in names], [key for _, key in names]
        )
    found = {}
    for row in rows:
        name = (row["scope"], row["key"])
        try:
            number = stored_number(AGRONOMIC_SETTINGS[name], row["value"])
        except ValueError:
            if broken is None:
                raise
            broken.add(name)
            continue
        if number is not None:
            found[name] = number
    return found


def advice_age_names() -> dict[str, tuple[str, str]]:
    """The setting of each kind of operation."""
    return {
        key.removeprefix(ADVICE_AGE): (scope, key)
        for scope, key in AGRONOMIC_SETTINGS
        if key.startswith(ADVICE_AGE)
    }


def described(setting: AgronomicSetting) -> dict[str, Any]:
    return asdict(setting)
