"""
sahool_core.sensor_intake
==========================
بوّابة استقبال قراءات المستشعرات — تصبّ في `observations` الموجود
لا تُنشئ جدولاً منفصلاً (لا تكرار، لا كسر).

الفجوة المسدودة: مزارع تستخدم حسّاسات (DHT، رطوبة تربة، EC ميداني)
لم يكن لها بوّابة موحّدة للدخول. observations EAV يقبل أي قياس، لكن
بلا تحقّق صحيح: الوحدات، النطاقات، الثقة (حسّاس ≠ مختبر).

المبادئ المحفوظة:
  • الحسّاس قرينة عالية الثقة، لا دليل مخبري (سقف medium افتراضياً)
  • النواة محايدة البروتوكول (لا MQTT broker — JSON/REST يكفيان)
  • التحقّق صارم: نطاق فيزيائي، وحدة، طابع زمني، خط أحمر للجنون
  • الصدق: قراءة معطّلة (None) لا تُخترع — تُرفض بسبب صريح

مستوحى من GitHub (smart-farming, soil-moisture-sensor): تيار JSON
بسيط {device_id, timestamp, type, value, unit}. لا حاجة لاستيراد
بروتوكول كامل — هذه طبقة تحقّق وتحويل خفيفة.

التكامل: ingest_reading() يحوّل القراءة إلى observation جاهز للحفظ
في الجدول الموجود (نمط EAV)، مع source='sensor' وثقة معقّلة.
"""

from __future__ import annotations

import math
import re
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from statistics import mean, pstdev

import yaml

from shared.agronomy.numeric_validation import finite_number
from shared.contracts.soil.moisture_policy import DYNAMIC_PROPERTY_TTL_S

# نطاقات فيزيائية معقولة (حسب نوع المستشعر)
# قيمة خارج النطاق = خلل في الحسّاس، لا قياس صحيح
# Mass concentrations have no approved instrument profile here. Bound only
# representation, not a crop/health threshold. Never infer saturation from mg/L.
_CONCENTRATION_UNITS = {
    "pm1": "µg/m³",
    "pm2_5": "µg/m³",
    "pm10": "µg/m³",
    "dissolved_oxygen": "mg/L",
}
_CONCENTRATION_ALIASES = {"pm2.5": "pm2_5", "do_mg_l": "dissolved_oxygen"}
# Field-local installations, as declared at registration. The actual upper limit
# on open-channel level comes from the registered gauge, not a crop default.
OUTLET_CHANNELS = frozenset({"channel_level", "gate_position"})
TREE_CHANNELS = frozenset({"sap_flow", "fruit_diameter"})
BOUND_CHANNELS = OUTLET_CHANNELS | TREE_CHANNELS
_MAX_DEVICE_VALUE = 999_999_999_999.9999  # NUMERIC(16,4), not a biological threshold
_SENSOR_RANGES = {
    "channel_level": (0.0, _MAX_DEVICE_VALUE, "cm"),
    "gate_position": (0.0, 100.0, "%"),
    "sap_flow": (0.0, _MAX_DEVICE_VALUE, "L/h"),
    "fruit_diameter": (0.0001, _MAX_DEVICE_VALUE, "mm"),
    **{key: (0.0, 2**53 - 1, unit) for key, unit in _CONCENTRATION_UNITS.items()},
    "soil_moisture": (0.0, 100.0, "%"),  # نسبة مئوية
    "soil_temperature": (-10.0, 70.0, "°C"),
    "air_temperature": (-20.0, 60.0, "°C"),
    "air_humidity": (0.0, 100.0, "%"),
    "soil_ec": (0.0, 30.0, "dS/m"),
    "soil_ph": (3.0, 11.0, "pH"),
    "leaf_wetness": (0.0, 100.0, "%"),
    "rainfall": (0.0, 500.0, "mm"),  # يومي
    "solar_radiation": (0.0, 1400.0, "W/m²"),
    "wind_speed": (0.0, 60.0, "m/s"),
}

# وحداتٌ تُحوَّل إلى وحدة الجدول؛ وما عداها يُرفَض: رقمٌ بوحدةٍ أخرى قياسٌ آخر.
_CONVERSIONS = {
    "°C": {"°f": lambda v: (v - 32) * 5 / 9, "k": lambda v: v - 273.15},
    "dS/m": {"ms/cm": lambda v: v, "µs/cm": lambda v: v / 1000},
}
_UNIT_SPELLINGS = {
    "c": "°c",
    "celsius": "°c",
    "f": "°f",
    "fahrenheit": "°f",
    "us/cm": "µs/cm",
    "\u03bcs/cm": "µs/cm",
    "percent": "%",
    "w/m2": "w/m²",
}
_FUTURE_SKEW = timedelta(minutes=5)

# ربط نوع المستشعر بـobservable_id في الجدول
_OBSERVABLE_MAP = {
    "channel_level": "channel_level_cm",
    "gate_position": "gate_position_pct",
    "sap_flow": "sap_flow_l_h",
    "fruit_diameter": "fruit_diameter_mm",
    "soil_moisture": "soil_moisture_vol",
    "soil_temperature": "soil_temp_c",
    "air_temperature": "air_temp_c",
    "air_humidity": "rh_pct",
    "soil_ec": "soil_ec_ds_m",
    "soil_ph": "soil_ph_value",
    "leaf_wetness": "leaf_wetness_pct",
    "rainfall": "rainfall_mm",
    "solar_radiation": "solar_radiation_w_m2",
    "wind_speed": "wind_speed_m_s",
    "pm1": "pm1_ug_m3",
    "pm2_5": "pm2_5_ug_m3",
    "pm10": "pm10_ug_m3",
    "dissolved_oxygen": "dissolved_oxygen_mg_l",
}


@dataclass
class IntakeResult:
    accepted: bool
    observation: dict | None = None  # جاهز للحفظ في observations
    rejection_reason_ar: str | None = None
    warnings_ar: list[str] = field(default_factory=list)


def concentration_type(sensor_type: str) -> str | None:
    """Use one channel name across raw device receipts and manual intake."""
    if not isinstance(sensor_type, str):
        return None
    key = sensor_type.strip().lower()
    key = _CONCENTRATION_ALIASES.get(key, key)
    return key if key in _CONCENTRATION_UNITS else None


def ingest_reading(
    *,
    tenant_id: str,
    field_id: str,
    sensor_type: str,
    value: float | None,
    unit: str | None = None,
    device_id: str | None = None,
    timestamp_iso: str | None = None,
    lon: float | None = None,
    lat: float | None = None,
    outlet_id: str | None = None,
    tree_id: str | None = None,
    fruit_id: str | None = None,
    stage: str | None = None,
) -> IntakeResult:
    """يستقبل قراءة من مستشعر ويُرجعها كـobservation موثوق أو يرفضها بسبب.

    لا اختراع: قيمة None → رفض صريح، لا "صفر افتراضي".
    لا قبول أعمى: قيمة خارج النطاق الفيزيائي → رفض (حسّاس معطّل غالباً).
    سقف الثقة: medium (الحسّاس قرينة قويّة لا دليل مخبري)."""

    # ١. القيمة موجودة؟
    if value is None:
        return IntakeResult(
            accepted=False, rejection_reason_ar="قراءة فارغة (None) — حسّاس معطّل أو انقطاع اتصال"
        )

    # ٢. نوع المستشعر معروف؟
    if not isinstance(sensor_type, str):
        return IntakeResult(accepted=False, rejection_reason_ar="نوع المستشعر غير صالح")
    sensor_type = concentration_type(sensor_type) or sensor_type
    try:
        valid_number = type(value) in (float, int) and math.isfinite(value)
    except OverflowError:
        valid_number = False
    if not valid_number or (unit is not None and not isinstance(unit, str)):
        return IntakeResult(accepted=False, rejection_reason_ar="قيمة أو وحدة غير صالحة")
    if sensor_type not in _SENSOR_RANGES:
        return IntakeResult(
            accepted=False, rejection_reason_ar=f"نوع المستشعر '{sensor_type}' غير مدعوم"
        )

    # ٣. الوحدة: المتوقّعة، أو ما يُحوَّل إليها، وإلّا فالرقم ليس هذا القياس
    lo, hi, expected_unit = _SENSOR_RANGES[sensor_type]
    warnings: list[str] = []
    context = {}
    if sensor_type in BOUND_CHANNELS:
        if sensor_type in OUTLET_CHANNELS:
            context = {"outlet_id": outlet_id}
        else:
            context = {"tree_id": tree_id, "stage": stage}
            if sensor_type == "fruit_diameter":
                context["fruit_id"] = fruit_id
        references = (tenant_id, field_id, device_id, *context.values())
        if (
            not timestamp_iso
            or any(
                not isinstance(ref, str) or not re.fullmatch(r"[\w.-]{1,64}", ref)
                for ref in references
            )
            or sum(v is not None for v in (outlet_id, tree_id, fruit_id, stage)) != len(context)
        ):
            return IntakeResult(
                False, rejection_reason_ar="يلزم وقت القياس ومراجع الجهاز والحقل وموضع القياس"
            )
        # Case matters here (mL/h and ML/h are not interchangeable).
        if unit != expected_unit:
            return IntakeResult(False, rejection_reason_ar=f"وحدة القياس المطلوبة {expected_unit}")
    if sensor_type in _CONCENTRATION_UNITS:
        if not lo <= value <= hi:
            return IntakeResult(
                accepted=False, rejection_reason_ar="تركيز غير صالح أو خارج نطاق التخزين"
            )
        # Preserve SI prefix case (Mg != mg). Use the same implicit canonical
        # unit as the existing intake only when the field was omitted.
        if unit is None:
            warnings.append(f"لم تُرسل وحدة التركيز، اعتُمدت وحدة العقد {expected_unit}")
        else:
            canonical = unit.strip().replace("μ", "µ").replace("ug/", "µg/").replace("m3", "m³")
            if canonical == "mg/l":
                canonical = "mg/L"
            if canonical != expected_unit:
                return IntakeResult(
                    accepted=False, rejection_reason_ar=f"وحدة التركيز المطلوبة {expected_unit}"
                )
            unit = canonical
    named = (unit or "").strip().lower()
    named = _UNIT_SPELLINGS.get(named, named)
    if named and named != expected_unit.lower():
        convert = _CONVERSIONS.get(expected_unit, {}).get(named)
        if convert is None:
            return IntakeResult(
                accepted=False,
                rejection_reason_ar=(
                    f"الوحدة المرسلة '{unit}' ليست '{expected_unit}' ولا تُحوَّل إليها"
                ),
            )
        warnings.append(f"حُوّلت القيمة {value} من '{unit}' إلى '{expected_unit}'")
        value = round(convert(value), 4)

    # ٤. القيمة ضمن النطاق الفيزيائي؟
    if not (lo <= value <= hi):
        return IntakeResult(
            accepted=False,
            rejection_reason_ar=(
                f"القيمة {value} {expected_unit} خارج النطاق الفيزيائي "
                f"[{lo}, {hi}] {expected_unit} — راجع المستشعر"
            ),
        )

    # ٥. الطابع الزمني: غيابه ليس «الآن». تُحفَظ القراءة بوقت استقبالها وبلا وقت قياس.
    now = datetime.now(UTC)
    if timestamp_iso:
        try:
            measured = datetime.fromisoformat(str(timestamp_iso).replace("Z", "+00:00"))
        except ValueError:
            measured = None
        if measured is None or measured.tzinfo is None or measured > now + _FUTURE_SKEW:
            return IntakeResult(
                accepted=False,
                rejection_reason_ar=f"وقت القياس '{timestamp_iso}' غير مقروء أو بلا منطقة زمنيّة أو في المستقبل",
            )
    else:
        warnings.append("لا طابع زمني — وقت القياس مجهول، وسُجّل وقت الاستقبال وحده")

    # ٦. ابنِ observation جاهزة للجدول الموجود
    observation = {
        **context,
        "tenant_id": tenant_id,
        "field_id": field_id,
        "observable_id": _OBSERVABLE_MAP[sensor_type],
        "value": value,
        "unit": expected_unit,
        "source": "sensor",  # ميّز عن manual/lab/satellite
        "method": f"sensor:{sensor_type}",
        "device_id": device_id,
        "measured_at": timestamp_iso or None,
        "received_at": None if timestamp_iso else now.isoformat(),
        "confidence": "medium",  # الحسّاس قرينة قويّة، سقف medium
        "lon": lon,
        "lat": lat,
    }
    # تنظيف None
    observation = {k: v for k, v in observation.items() if v is not None}
    return IntakeResult(accepted=True, observation=observation, warnings_ar=warnings)


def _measured_only(row: dict, observation: dict) -> bool:
    # A gateway may omit provenance for legacy hardware. Never overwrite a
    # conflicting declaration with the sensor defaults produced by ingest_reading.
    return (
        row.get("source", "sensor") == "sensor"
        and row.get("method", observation["method"]) == observation["method"]
        and all(
            row.get(flag, False) is False
            for flag in ("imputed", "estimated", "is_imputed", "is_estimated")
        )
        and row.get("imputation_method") is None
    )


def _constant_streams(samples: dict) -> int:
    # Advisory only. Compare distinct measured instants in each physical stream,
    # regardless of delivery order. Ignore duplicate packets and missing clocks.
    return sum(
        len(times) >= 48 and None not in times.values() and len(set(times.values())) == 1
        for times in samples.values()
    )


def ingest_batch(readings: list[dict]) -> dict:
    """يستقبل دفعة قراءات (نمط JSON من الجهاز/البوّابة).

    كل قراءة dict تحوي على الأقلّ: tenant_id, field_id, sensor_type, value.
    يُرجع ملخّصاً: مقبول/مرفوض + قائمة observations الجاهزة + الأخطاء."""
    accepted_obs: list[dict] = []
    rejections: list[dict] = []
    all_warnings: list[str] = []
    samples: dict[tuple, dict[datetime, float | None]] = {}

    for i, r in enumerate(readings):
        if not isinstance(r, dict):
            rejections.append({"index": i, "reason": "صيغة قراءة غير صالحة"})
            continue
        try:
            result = ingest_reading(
                tenant_id=r["tenant_id"],
                field_id=r["field_id"],
                sensor_type=r.get("sensor_type") or r.get("type"),
                value=r.get("value"),
                unit=r.get("unit"),
                device_id=r.get("device_id"),
                timestamp_iso=r.get("timestamp") or r.get("ts"),
                lon=r.get("lon"),
                lat=r.get("lat"),
                outlet_id=r.get("outlet_id"),
                tree_id=r.get("tree_id"),
                fruit_id=r.get("fruit_id"),
                stage=r.get("stage"),
            )
        except KeyError as e:
            rejections.append({"index": i, "reason": f"حقل ناقص: {e}"})
            continue

        if result.accepted:
            obs = result.observation
            if not _measured_only(r, obs):
                rejections.append(
                    {"index": i, "reason": "مصدر القراءة لا يثبت قياساً مباشراً من الحساس"}
                )
                continue
            accepted_obs.append(obs)
            all_warnings.extend(result.warnings_ar)
            if "measured_at" in obs:
                stream = (
                    obs["tenant_id"],
                    obs["field_id"],
                    obs.get("device_id"),
                    obs["observable_id"],
                    r.get("channel_id", ""),
                    obs.get("outlet_id"),
                    obs.get("tree_id"),
                    obs.get("fruit_id"),
                )
                if all(isinstance(v, str) and v.strip() for v in stream[:4]) and isinstance(
                    stream[4], str
                ):
                    instant = datetime.fromisoformat(str(obs["measured_at"]).replace("Z", "+00:00"))
                    readings_at = samples.setdefault(stream, {})
                    value = obs["value"]
                    if readings_at.setdefault(instant, value) != value:
                        readings_at[instant] = None
        else:
            rejections.append({"index": i, "reason": result.rejection_reason_ar})

    flat = _constant_streams(samples)
    if flat:
        all_warnings.append(
            f"ثبات القيمة في {flat} من قنوات القياس عبر 48 توقيتاً أو أكثر في الدفعة، راجع الحساس"
        )
    return {
        "accepted_count": len(accepted_obs),
        "rejected_count": len(rejections),
        "observations": accepted_obs,
        "rejections": rejections,
        "warnings": all_warnings,
        "summary_ar": (
            f"قُبل {len(accepted_obs)} قراءة، رُفض {len(rejections)} (تحذيرات: {len(all_warnings)})"
        ),
    }


# ────────────────────────────────────────────────────────────────────────────
# Typed measurements for the observation matrix's supplemental collection channels.
#
# The matrix owns names, units, criticality, intended sources and reference methods.
# Components describe one reading in those units. Reviewed transcriptions and automatic
# adapters pass through the same boundary. Only the calling repository can verify identity,
# field, season, instrument, review and lineage. No function here grants that authority.
#
# Age limits describe eligibility for the current *context*. They are operational windows,
# not crop-specific scientific thresholds or permission to override a stricter owner rule.
# ────────────────────────────────────────────────────────────────────────────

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
def _catalog_source() -> dict:
    return yaml.safe_load(MATRIX.read_text(encoding="utf-8"))


def _matrix_rows() -> list[dict]:
    return _catalog_source()["observables"]


# The owner journal accepts these additional manual readings. Only matrix
# channels belong to MEASUREMENT_CODES and can enter recommendation evidence.
WORKSPACE_CODES = MEASUREMENT_CODES | frozenset(
    item["id"] for item in _catalog_source()["workspace_only"]
)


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
    for row in _catalog_source()["workspace_only"]:
        code = row["id"]
        sensor = row["sensor"]
        unit = _CONCENTRATION_UNITS[sensor]
        if code in result:
            raise ValueError("duplicate_workspace_channel")
        result[code] = {
            **row,
            "code": code,
            "unit": unit,
            "usage": "workspace_only",
            "derived_from": None,
            "max_age_days": _GROUP_DAYS[row["group"]],
            "max_age_seconds": _GROUP_DAYS[row["group"]] * _DAY,
            "guidance_ar": (
                f"انقل التركيز بوحدة {unit} مع مرجع الجهاز ومعايرته. "
                "للعرض والمراجعة فقط، ولا يدخل في قرارات الحقل."
            ),
            "components": [_sensor(sensor, label=row["name_ar"], unit=unit)],
        }
    return result


def measurement_catalog(*, workspace=False) -> list[dict]:
    """Serializable schemas for collecting observations, in matrix order."""
    return deepcopy(
        [spec for code, spec in _specs().items() if workspace or code in MEASUREMENT_CODES]
    )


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
