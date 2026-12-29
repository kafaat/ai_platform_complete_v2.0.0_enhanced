"""Typed measurements for the observation matrix's supplemental collection channels.

The matrix owns names, units, criticality, intended sources and reference methods.
Components describe one reading in those units. Reviewed transcriptions and automatic
adapters pass through the same boundary. Only the calling repository can verify identity,
field, season, instrument, review and lineage. No function here grants that authority.

Age limits describe eligibility for the current *context*. They are operational windows,
not crop-specific scientific thresholds or permission to override a stricter owner rule.
"""

from __future__ import annotations

import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from statistics import mean, pstdev

import yaml

from core.sensor_intake import _SENSOR_RANGES
from shared.agronomy.numeric_validation import finite_number
from shared.contracts.soil.moisture_policy import DYNAMIC_PROPERTY_TTL_S

MATRIX = Path(__file__).with_name("observation_matrix.yaml")
_DAY = 86400
_DERIVED_FROM = {"C7": "C1", "M3": "M1"}
DERIVED_CODES = frozenset(_DERIVED_FROM)
_USAGE = {"R8b": "district_context", "FK1": "spatial_prior"}
# Operational defaults by matrix group. Soil probes retain the shared dynamic-property
# limit. Spectral context observes the 12-day ceiling of canonical_water_stress.
_GROUP_DAYS = {
    "climate": 1,
    "soil": 365,
    "remote": 12,
    "plant": 7,
    "irrigation": 1,
    "operational": 30,
    "ground_truth": 365,
    "market": 30,
    "solar": 1,
    "logistics": 1,
}
_AGE_SECONDS = {
    "S1": DYNAMIC_PROPERTY_TTL_S,
    "S2": DYNAMIC_PROPERTY_TTL_S,
    "I5": 365 * _DAY,
    "I6": 365 * _DAY,
    "I7": 7 * _DAY,
    "O4": 365 * _DAY,
    "E2": 365 * _DAY,
    "E4": 30 * _DAY,
}
# Limit the reference to an opaque identifier. It is never fetched or treated as proof.
_REF = re.compile(r"[\w ./@:+#-]{1,160}")


def _number(
    minimum=0, maximum=None, *, key="value", label=None, unit=None, positive=False, integer=False
):
    component = {"key": key, "kind": "integer" if integer else "number"}
    if minimum is not None:
        component["min"] = minimum
    if maximum is not None:
        component["max"] = maximum
    if positive:
        component["exclusive_min"] = True
    if label:
        component["label_ar"] = label
    if unit:
        component["unit"] = unit
    return component


def _sensor(name, **kwargs):
    low, high, _ = _SENSOR_RANGES[name]
    return _number(low, high, **kwargs)


def _choice(key, label, choices):
    return {
        "key": key,
        "kind": "choice",
        "label_ar": label,
        "unit": "category",
        "choices": [{"value": value, "label_ar": ar} for value, ar in choices.items()],
    }


_PRICE = [
    _number(positive=True, label="السعر", unit="currency"),
    _choice("currency", "العملة", {"YER": "ريال يمني", "USD": "دولار أمريكي", "SAR": "ريال سعودي"}),
    _choice("basis", "السعر لكل", {"kg": "كيلوغرام", "t": "طن متري"}),
]
_AIR_LOW, _AIR_HIGH, _ = _SENSOR_RANGES["air_temperature"]
# A single component inherits the matrix label and unit unless overridden.
_COMPONENTS = {
    "C1": [
        _sensor("air_temperature", key="min", label="الصغرى"),
        _sensor("air_temperature", key="max", label="العظمى"),
    ],
    "C2": [_sensor("air_humidity")],
    "C3": [_sensor("wind_speed")],
    # The matrix represents daily accumulated energy, not instantaneous irradiance.
    "C4": [_number(maximum=_SENSOR_RANGES["solar_radiation"][1] * _DAY / 1_000_000)],
    "C5": [_sensor("rainfall")],
    "C6": [_number(maximum=100)],
    "C7": [_number(maximum=_AIR_HIGH - _AIR_LOW)],
    "C8": [_sensor("leaf_wetness")],
    "S1": [_sensor("soil_moisture")],
    "S2": [_sensor("soil_temperature")],
    "S5": [_number()],
    "S6": [
        _number(key="n", label="النيتروجين N"),
        _number(key="p", label="الفوسفور P"),
        _number(key="k", label="البوتاسيوم K"),
    ],
    "S9": [_number(positive=True)],
    "S10": [_number(positive=True)],
    "R1": [_number(-1, 1)],
    "R2": [_number(-1, 1)],
    "R3": [_number(-1, 1)],
    "R4": [
        _choice("variant", "نوع المؤشر", {"SAVI": "SAVI", "MSAVI": "MSAVI"}),
        _number(-1, 1, label="قيمة المؤشر"),
    ],
    "R5": [_number()],
    "R6": [
        _number(-100, 100, key="vv", label="الاستقطاب VV"),
        _number(-100, 100, key="vh", label="الاستقطاب VH"),
        _choice("terrain_correction", "تصحيح التضاريس", {"applied": "مطبّق حسب تقرير المعالجة"}),
    ],
    "R7": [_number(minimum=None)],
    "R8a": [_number(maximum=1)],
    "R8b": [_number(maximum=1)],
    "R9": [_number(-100, 100)],
    "R10": [_number()],
    "P2": [_number(maximum=100)],
    "P3": [_number()],
    "P4": [_number()],
    "P5": [
        _number(key="height_cm", label="ارتفاع النبات", unit="cm"),
        _number(key="density_m2", label="كثافة النبات", unit="n/m2"),
    ],
    "I1": [_number()],
    "I2": [_number()],
    "I5": [_number(positive=True)],
    "I6": [
        _choice(
            "value",
            "مصدر الطاقة",
            {
                "solar": "شمسي",
                "grid": "شبكة كهرباء",
                "diesel": "ديزل",
                "hybrid": "هجين",
            },
        ),
    ],
    "I7": [_number()],
    "I8": [_number(-10, 100)],
    "O3": [
        _choice(
            "operation",
            "العملية المنفّذة",
            {
                "land_preparation": "تجهيز التربة",
                "planting": "الزراعة",
                "irrigation": "الري",
                "fertilization": "التسميد",
                "pest_control": "المكافحة",
                "harvest": "الحصاد",
                "transport": "النقل",
                "packaging": "التعبئة",
                "storage": "التخزين",
                "maintenance": "الصيانة",
                "other": "أخرى",
            },
        ),
        _number(key="kg", label="الكتلة المستهلكة", unit="kg"),
        _number(key="litres", label="الحجم المستهلك", unit="L"),
    ],
    "O4": [
        _choice(
            "value",
            "تاريخ التربة",
            {
                "fallow_3yr": "بور لثلاث سنوات",
                "rotation": "دورة زراعية",
                "monoculture": "زراعة أحادية متكررة",
                "new": "استصلاح جديد",
            },
        ),
    ],
    "G1": [_number()],
    "G2": [
        _number(key="wet_kg", label="وزن العينة الرطبة", positive=True),
        _number(key="dry_kg", label="وزن العينة بعد التجفيف"),
    ],
    "G3": [_number(positive=True)],
    "M1": _PRICE,
    "M2": _PRICE,
    "M3": [_number()],
    "E1": [_number()],
    "E2": [_number(positive=True)],
    "E3": [_number(maximum=100)],
    "E4": [_number(maximum=100)],
    "E5": [_number(maximum=24)],
    "L1": [
        _choice(
            "value",
            "إمكانية الوصول",
            {
                "open": "متاح",
                "restricted": "مقيّد",
                "blocked": "متعذّر",
            },
        ),
    ],
    "L2": [
        _number(key="workers", label="عدد العمّال المتاحين", integer=True),
        _number(key="machines", label="عدد الآلات المتاحة", integer=True),
    ],
    "FK1": [
        _number(-90, 90, key="lat", label="خط العرض", unit="°"),
        _number(-180, 180, key="lon", label="خط الطول", unit="°"),
        _choice(
            "observation",
            "وصف البقعة",
            {
                "dry": "جفاف",
                "wet": "تجمّع مياه",
                "saline": "اشتباه ملوحة",
                "weak_growth": "ضعف نمو",
                "strong_growth": "نمو أقوى",
            },
        ),
    ],
}
MEASUREMENT_CODES = frozenset(_COMPONENTS)

_GUIDANCE = {
    "C1": "أدخل الصغرى والعظمى ليوم واحد ومن المحطة نفسها.",
    "C4": "انقل مجموع الطاقة اليومية، وتجنّب إدخال شدة الإشعاع اللحظية بوحدة واط/م².",
    "C5": "أدخل مجموع الهطول المقاس خلال اليوم.",
    "C7": "يحسب الفرق بين العظمى والصغرى من قراءة حرارة يومية واحدة.",
    "S1": "انقل نسبة الماء الحجمية فقط، مع توثيق عمق القياس في مرجع القراءة.",
    "S2": "وثّق عمق القياس في مرجع القراءة.",
    "S5": "انقل النسبة من تقرير التحليل الأيوني للمختبر.",
    "S6": "انقل العناصر الثلاثة للعينة نفسها بالكيلوغرام لكل هكتار. تجنّب إدخال تراكيز ملغم/كغ.",
    "S10": "انقل النسبة الموثّقة من تحليل الكربون والنيتروجين.",
    "R5": "أرفق مرجع المنتج المتضمّن صيغة مؤشر الملوحة.",
    "R6": "انقل القيمتين من المشهد نفسه بعد التحقق من تصحيح التضاريس.",
    "R7": "أرفق مرجع المنتج المتضمّن صيغة المؤشر الراداري.",
    "R8b": "مؤشر إقليمي على مستوى المديرية فقط، ويُستبعد من قياسات الحقل.",
    "R10": "أدخل التبخر الفعلي اليومي مع مرجع المنتج وتاريخ الرصد.",
    "P2": "أدخل نسبة النباتات المصابة من العيّنة المفحوصة مع مرجع صور الكشف.",
    "I1": "أدخل الحجم المقاس للعملية الواحدة بعد حساب فرق العداد.",
    "I7": "أدخل العمق المقاس من سطح الأرض نزولاً إلى الماء.",
    "O3": "أدخل الاستهلاك الفعلي للعملية. استخدم صفراً للوحدة غير المستخدمة.",
    "G1": "أدخل غلة الحصاد الموزون بالطن لكل هكتار.",
    "G2": "يحسب النظام رطوبة العينة على أساس الوزن الرطب من الوزنين للعينة نفسها.",
    "M3": "يحسب معامل الاختلاف من أسعار يومين مختلفين على الأقل خلال آخر 30 يوماً بالعملة والوحدة نفسيهما.",
    "E1": "أدخل إنتاج اليوم بعد حساب فرق عداد الطاقة.",
    "E3": "أدخل نسبة الفاقد بسبب الغبار من مقارنة الإنتاج قبل التنظيف وبعده.",
    "FK1": "حدّد نقطة داخل الحقل بإحداثيات WGS84. تبقى الملاحظة قرينة تحتاج إلى التحقق.",
}


@cache
def _matrix_rows() -> list[dict]:
    return yaml.safe_load(MATRIX.read_text(encoding="utf-8"))["observables"]


def load_matrix() -> list[dict]:
    """Return a detached copy so validator and API callers cannot mutate the source."""
    return deepcopy(_matrix_rows())


@cache
def _specs() -> dict[str, dict]:
    result = {}
    for row in _matrix_rows():
        code = row["id"]
        if code not in MEASUREMENT_CODES:
            continue
        seconds = _AGE_SECONDS.get(code, _GROUP_DAYS[row["group"]] * _DAY)
        result[code] = {
            **row,
            "code": code,
            "max_age_days": seconds / _DAY,
            "max_age_seconds": seconds,
            "usage": _USAGE.get(code, "field"),
            "derived_from": _DERIVED_FROM.get(code),
            "guidance_ar": _GUIDANCE.get(code, ""),
            "components": [
                {"label_ar": row["name_ar"], "unit": row["unit"], **c} for c in _COMPONENTS[code]
            ],
        }
    return result


def measurement_catalog() -> list[dict]:
    """Serializable schemas for collecting observations, in matrix order."""
    return deepcopy(list(_specs().values()))


def _normalize_component(component: dict, raw):
    key = component["key"]
    kind = component["kind"]
    if kind == "choice":
        if not isinstance(raw, str) or not any(raw == x["value"] for x in component["choices"]):
            raise ValueError(f"invalid_choice:{key}")
        return raw
    if type(raw) not in (float, int):
        raise ValueError(f"number_required:{key}")
    value = finite_number(raw, key)
    low = component.get("min")
    high = component.get("max")
    if (
        abs(value) > 2**53 - 1  # stable numeric round-trip through a JSON browser client
        or (low is not None and (value < low or (component.get("exclusive_min") and value == low)))
        or (high is not None and value > high)
    ):
        raise ValueError(f"out_of_range:{key}")
    if kind == "integer":
        if not value.is_integer():
            raise ValueError(f"integer_required:{key}")
        return int(value)
    return value


def normalize_values(code: str, values: dict, *, allow_derived: bool = False) -> dict:
    """Require exactly the declared components, even if an optional source is offline."""
    if not isinstance(code, str) or code not in _specs():
        raise ValueError("unsupported_measurement")
    if code in DERIVED_CODES and allow_derived is not True:
        raise ValueError("derived_read_only")
    parts = _specs()[code]["components"]
    keys = {c["key"] for c in parts}
    if code == "G2" and isinstance(values, dict) and "moisture_pct" in values:
        keys.add("moisture_pct")
    if not isinstance(values, dict) or values.keys() != keys:
        raise ValueError("invalid_components")
    out = {part["key"]: _normalize_component(part, values[part["key"]]) for part in parts}
    if code == "C1" and out["min"] > out["max"]:
        raise ValueError("temperature_order")
    if code == "G2":
        if out["dry_kg"] > out["wet_kg"]:
            raise ValueError("weight_order")
        # Wet-basis moisture is derived only once, even on a round-trip from storage.
        out["moisture_pct"] = 100 * (1 - out["dry_kg"] / out["wet_kg"])
        if "moisture_pct" in values and (
            type(values["moisture_pct"]) not in (float, int)
            or values["moisture_pct"] != out["moisture_pct"]
        ):
            raise ValueError("moisture_mismatch")
    return out


def validate_reading(
    code: str,
    values: dict,
    observed_at: datetime,
    as_of: datetime,
    evidence_ref: str,
    *,
    allow_derived: bool = False,
) -> dict:
    """Validate a scoped source's timestamp, provenance identifier and unit-bound values."""
    if (
        not isinstance(evidence_ref, str)
        or not _REF.fullmatch(evidence_ref)
        or evidence_ref != evidence_ref.strip()
        or not any(c.isalnum() for c in evidence_ref)
    ):
        raise ValueError("invalid_evidence_ref")
    if any(not isinstance(t, datetime) or t.utcoffset() is None for t in (as_of, observed_at)):
        raise ValueError("aware_time_required")
    try:
        age = as_of.astimezone(UTC) - observed_at.astimezone(UTC)
    except OverflowError:
        raise ValueError("invalid_time") from None
    result = normalize_values(code, values, allow_derived=allow_derived)
    if age < timedelta(0):
        raise ValueError("future_reading")
    if age > timedelta(seconds=_specs()[code]["max_age_seconds"]):
        raise ValueError("stale_reading")
    return result


def derive_c7(values: dict) -> dict:
    """Diurnal temperature range from one daily observation, never unrelated extrema."""
    pair = normalize_values("C1", values)
    return {"value": pair["max"] - pair["min"]}


def derive_m3(prices: list[dict]) -> dict:
    """Population CV of the scoped, current, one-per-UTC-day M1 prices selected by the reader."""
    if len(prices) < 2:
        raise ValueError("insufficient_daily_prices")
    normalized = [normalize_values("M1", price) for price in prices]
    if len({(row["currency"], row["basis"]) for row in normalized}) != 1:
        raise ValueError("incompatible_prices")
    values = [row["value"] for row in normalized]
    return {"value": pstdev(values) / mean(values)}
