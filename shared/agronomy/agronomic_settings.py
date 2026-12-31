"""The agronomic values a farm sets for itself (ADR-0064).

One list for every writer, reader and screen; a value belongs to one farm. A value nobody set is
unset, and so is every value of a field without a farm: readers do what they did before the setting
existed and nobody invents a number. ``minimum`` and ``maximum`` keep typing errors
out and never pass a limit of safety or of the owner; they recommend nothing. Pure, no I/O.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AgronomicSetting:
    key: str
    code: str  # in the stored key, which has room for 80 characters
    label_ar: str
    unit_ar: str
    minimum: float
    maximum: float
    used_by_ar: str


SENSOR_DIFFERENCE = "soil_moisture_accepted_difference"
NDVI_CHANGE = "ndvi_change_from"
ADVICE_CLAIM = "advice.claim_earliest"
# name: (Arabic title, behaviour when unset, explanation)
FARM_LINKS = {
    "field_services": (
        "أدوات تشغيل الحقل",
        False,
        "عرض أدوات الرصد والكاميرات وتخطيط الري ومراجعة التنبيهات حسب صلاحيات المستخدم",
    ),
    "gis_catalog": (
        "كتالوج الحقل والبلاطات",
        False,
        "استعراض معالم الحقل ومشاهد STAC وترتيبها وخطة المعالجة",
    ),
    "gis_analysis": (
        "تحليلات الحقل المكانية",
        False,
        "معاينة الحدود والمناطق والوصفات والإنتاج والربح والتوأم",
    ),
    "gis_export": ("تنزيل هندسة الحقل", False, "تصدير الحقل المحدد إلى GeoParquet أو JSONL"),
    "gis_edit": ("جلسة تحرير الخريطة", False, "حجز الحقل وحفظ الطبقات وسجل الملاحظات للمحرّر"),
    "gis_cog": ("تسجيل صورة COG", False, "إرسال مصدر موثوق إلى خدمة الراستر بواسطة محرّر الحقل"),
    "graph": (
        "نشر رسم قدرة الري من الواجهة",
        False,
        "ربط مكوّنات مشروع الحقل وحفظ تقييمها دون تفويض التشغيل",
    ),
    "salinity": ("إسقاط ملوحة مياه الري", True, "بعد اعتماد العينة، إذا أتاح الخادم الإنتاج"),
    "stress": ("ذاكرة الإجهاد في الطقس", False, "الرصدات التاريخية المعتمدة فقط"),
    "observations": ("مشاهدات المؤشرات", True, "الخط الزمني للموسم ومشاهدة المؤشر الأخيرة"),
    "economics": ("مقارنة السيناريوهات الاقتصادية", True, "محاكاة التكاليف دون تسجيل مصروف"),
    "leases": (
        "جلسات الأجهزة الصوتية",
        False,
        "يشترط تهيئة التزويد الآمن على الخادم وصلاحية إدارة الجهاز",
    ),
    "manual": ("استرداد الإقرار اليدوي في الجوال", False, "استرجاع الإيصال دون إرسال أمر تشغيل"),
}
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

AGRONOMIC_SETTINGS: dict[str, AgronomicSetting] = {
    s.key: s
    for s in (
        *(
            AgronomicSetting(
                "links." + name,
                "l." + name,
                label,
                "ربط",
                0,
                1,
                detail + ("، والافتراضي متاح" if default else "، والافتراضي متوقف"),
            )
            for name, (label, default, detail) in FARM_LINKS.items()
        ),
        AgronomicSetting(
            SENSOR_DIFFERENCE,
            "sensor",
            "الفرق المقبول بين مجسّي رطوبة في عمق واحد",
            "نقطة مئويّة",
            0.1,
            10,
            "لقطة التربة، وبداية الميزان المائيّ من المجسّ",
        ),
        AgronomicSetting(
            NDVI_CHANGE,
            "ndvi",
            "أصغر تغيّر في NDVI بين صورتين يُصنَّف تغيّراً",
            "NDVI",
            0.02,
            0.2,
            "خريطة التغيّر بين صورتين",
        ),
        AgronomicSetting(
            ADVICE_CLAIM,
            "claim",
            "صلاحية النصيحة عند استلام الطلب",
            "سياسة",
            0,
            1,
            "للطلبات الجديدة. افتراضياً تُتّبع سياسة النشر. تبقى حدود الخطة والأمان سارية دائماً.",
        ),
        *(
            AgronomicSetting(
                ADVICE_AGE + kind,
                f"age.{kind}",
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
                MINIMUM_EFFICIENCY + method,
                f"eff.{method}",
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


#: Control characters, which the database or a screen refuses, half of a pair, and the marks that turn
#: the order of the text that follows.
_NO_TEXT = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]")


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
    if setting.key.startswith("links.") and number not in (0, 1):
        raise SettingRefused("invalid_link", "اختر تفعيل الربط أو إيقافه.")
    if setting.key == ADVICE_CLAIM and number not in (0, 1):
        raise SettingRefused("invalid_claim_mode", "اختر سياسة احتساب صلاحية النصيحة عند الاستلام.")
    if number is None or not setting.minimum <= number <= setting.maximum:
        raise SettingRefused(
            "setting_out_of_range",
            f"{setting.label_ar}: رقم بين {setting.minimum:g} و{setting.maximum:g} {setting.unit_ar}.",
        )
    if (
        not isinstance(decided_by, str)
        or not 3 <= len(decided_by.strip()) <= 300
        or sum(c.isalnum() for c in decided_by) < 3  # invisible characters name nobody
        or _NO_TEXT.search(decided_by)
    ):
        raise SettingRefused(
            "setting_source_missing",
            "اكتب من قرّر القيمة ومستنده: 3 أحرف أو أرقام على الأقلّ، وحتى 300 محرف.",
        )
    return {"value": number, "decided_by": decided_by.strip()}


def stored_key(farm_id: str, setting: AgronomicSetting) -> str:
    """The key in ``settings``. A farm id may hold a colon; the code, which ends it, never does."""
    return f"{STORED}:{farm_id}:{setting.code}"


def stored_value(setting: AgronomicSetting, farm_id: str, stored: Any) -> dict[str, Any]:
    """``{}`` or the number and who decided it, as ``checked_value`` gave them.

    ``ValueError`` when the row is not what the writer stores: somebody meant a value there, so a
    reader must not take it for unset.
    """
    row = json.loads(stored) if isinstance(stored, (str, bytes)) else stored
    if (
        not isinstance(row, Mapping)
        or row.get("farm_id") != farm_id
        or not isinstance(row.get("value"), Mapping)
    ):
        raise SettingRefused("setting_shape_invalid", "القيمة المخزّنة غير مفهومة.")
    return checked_value(setting, row["value"])


#: Every key that starts with this is written by ``PUT /api/v1/settings`` with a farm, and by
#: nothing else: ``fs1:<farm>:<code>`` the value, ``fs1r:<farm>:<code>:<version>`` one change of it.
STORED = "fs1"

#: For ``conn.fetch(SETTINGS_SQL, tenant_id, field_id, keys, codes)``; RLS holds the tenant as well.
SETTINGS_SQL = (
    "SELECT asked.key, f.farm_id, s.value FROM fields f"
    " CROSS JOIN unnest($3::text[], $4::text[]) AS asked(key, code)"
    " JOIN settings s ON s.tenant_id = f.tenant_id AND s.scope = 'farm'"
    f" AND s.key = '{STORED}:' || f.farm_id || ':' || asked.code"
    " WHERE f.tenant_id = $1::uuid AND f.field_id = $2"
)


async def read_settings(
    conn: Any, tenant_id: str, field_id: str, keys: Any, *, broken: set[str] | None = None
) -> dict[str, float]:
    """The set ones among ``keys`` for the farm the field is on now. In a savepoint: the caller's
    transaction outlives a failure, which is raised, because "could not be read" is not "unset". A
    caller that can tell which of them it needs passes ``broken``: the ones whose stored value is no
    value are named there."""
    keys = list(keys)
    codes = [AGRONOMIC_SETTINGS[key].code for key in keys]
    async with conn.transaction():
        rows = await conn.fetch(SETTINGS_SQL, str(tenant_id), field_id, keys, codes)
    found = {}
    for row in rows:
        key = row["key"]
        try:
            value = stored_value(AGRONOMIC_SETTINGS[key], row["farm_id"], row["value"])
        except ValueError:
            if broken is None:
                raise
            broken.add(key)
            continue
        if value:
            found[key] = value["value"]
    return found


def advice_age_keys() -> dict[str, str]:
    """The setting of each kind of operation."""
    return {
        key.removeprefix(ADVICE_AGE): key
        for key in AGRONOMIC_SETTINGS
        if key.startswith(ADVICE_AGE)
    }


async def enabled_links(conn, tenant, field, names=FARM_LINKS):
    bad = set()
    settings = await read_settings(conn, tenant, field, ["links." + n for n in names], broken=bad)
    return {
        n: "links." + n not in bad and settings.get("links." + n, FARM_LINKS[n][1]) == 1
        for n in names
    }
