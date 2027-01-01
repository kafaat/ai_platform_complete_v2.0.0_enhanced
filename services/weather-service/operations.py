from __future__ import annotations

from math import isfinite
from typing import Any

# عتبات الرطوبة السطحيّة **المُنمذَجة** (Open-Meteo 1–3 سم) — مصدرٌ واحد مع منصّة سهول
# (``routers/weather.py::_operation_suitability``)؛ اختبار تكافؤ يثبّتها.
from shared.contracts.soil.moisture_policy import (
    MODELLED_SURFACE_MOISTURE_SOURCE,
    SURFACE_MOISTURE_DRY_M3M3,
    SURFACE_MOISTURE_WET_M3M3,
)
from shared.weather_input_contract import SPRAY_MAX_C, SPRAY_MIN_C, missing_spray_inputs

SUPPORTED_OPERATIONS = {"spraying", "harvesting", "sowing", "fertilizing", "irrigation"}


def _num(sample: dict[str, Any], key: str, default: float | None = None) -> float | None:
    value = sample.get(key)
    try:
        number = float(value)
        return number if isfinite(number) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _status(score: float, unsafe: bool = False) -> str:
    if unsafe or score < 0.25:
        return "unsafe"
    if score < 0.55:
        return "poor"
    if score < 0.78:
        return "acceptable"
    return "optimal"


# مدخلات حرِجة للسلامة لكلّ عمليّة — غيابها لا يُعوَّض بافتراض «طبيعيّ» يُوهِم الأمان.
# (سابقاً: رياح مفقودة ⇒ 0 ⇒ نافذة رشّ «آمنة» زوراً؛ مطر مفقود ⇒ 0 ⇒ «لا مطر».)
_SAFETY_CRITICAL: dict[str, list[str]] = {
    "harvesting": ["precip"],
    "sowing": ["precip"],
    "fertilizing": ["wind", "precip"],
    "irrigation": ["precip"],
}


def _wind_kmh(sample: dict[str, Any]) -> float | None:
    w = _num(sample, "wind_speed_10m_kmh", None)
    if w is not None:
        return w
    ms = _num(sample, "wind_speed_ms", None)
    return ms * 3.6 if ms is not None else None


def operation_suitability(sample: dict[str, Any] | None, operation: str) -> dict[str, Any]:
    # عيّنةٌ غائبة ليست عيّنةً فاسدة: `tile_data` يُرجِع `"sample": None` عند تدهور
    # المزوّد بلا مخبّأ — المفتاحُ حاضرٌ وقيمتُه `None`. و`_num` يحمي من **قيمةٍ**
    # فاسدة (`except TypeError, ValueError`) لا من **عيّنةٍ** غائبة، فـ`None.get`
    # كان يرفع `AttributeError` غيرَ ملتقَط ⇒ 500 على `operation-tile-data`.
    # مقيسٌ بالتنفيذ: `operation_suitability(None, "spraying")` كان ينهار.
    #
    # والعلاجُ سطرٌ واحد هنا لا حراسةٌ في موضع النداء: آليّةُ الفشل المغلق قائمةٌ
    # بعده بخطوة (`missing` ⇒ score 0.0 بأسبابها)، فالقاموسُ الفارغ يبلغها
    # فتُنتِج الجوابَ الصادق «مُدخَلُ سلامةٍ مفقود» بدل انهيار.
    sample = sample or {}
    op = (operation or "spraying").lower()
    if op not in SUPPORTED_OPERATIONS:
        op = "spraying"

    # قراءة صادقة: None = مفقود (لا افتراض طبيعيّ لمدخل سلامة).
    temp = _num(sample, "temperature_c", None)
    rh = _num(sample, "humidity_pct", None)
    wind = _wind_kmh(sample)
    gust = _num(sample, "wind_gusts_10m_kmh", None)
    precip = _num(sample, "precipitation_mm", None)
    soil_moisture = _num(sample, "soil_moisture_1_to_3cm_m3m3", None)
    soil_temp = _num(sample, "soil_temperature_6cm_c", None)
    if soil_temp is None:
        soil_temp = temp
    vpd = _num(sample, "vpd_kpa", None)

    # fail-closed: أيّ مدخل سلامة حرِج مفقود ⇒ لا حكم بالأمان (لا نافذة زائفة).
    present = {"wind": wind is not None, "precip": precip is not None, "temp": temp is not None}
    if op == "spraying":
        observed_wind = sample.get("wind_speed_10m_kmh")
        if observed_wind is None and type(sample.get("wind_speed_ms")) in (int, float):
            observed_wind = wind
        missing = missing_spray_inputs(
            wind=observed_wind,
            gust=sample.get("wind_gusts_10m_kmh"),
            precip=sample.get("precipitation_mm"),
            temp=sample.get("temperature_c"),
            humidity=sample.get("humidity_pct"),
        )
    else:
        missing = [k for k in _SAFETY_CRITICAL[op] if not present[k]]
    if missing:
        return {
            "operation": op,
            "score": 0.0,
            "suitability": "insufficient_data",
            "limiting_factors": [f"missing_{m}" for m in missing],
            "safe": False,
            "status": "insufficient_data",
            "missing_inputs": missing,
        }

    factors: list[str] = []
    score = 1.0
    spray_blocked = False

    def penalize(condition: bool, amount: float, factor: str) -> None:
        nonlocal score
        if condition:
            score = max(0.0, score - amount)
            factors.append(factor)

    if op == "spraying":
        penalize(wind > 18, 0.45, "wind_speed_high")
        penalize(gust is not None and gust > 29, 0.25, "wind_gust_high")
        penalize(
            temp is not None and (temp < SPRAY_MIN_C or temp > SPRAY_MAX_C),
            0.25,
            "temperature_outside_spray_window",
        )
        penalize(rh is not None and rh > 85, 0.15, "humidity_high")
        penalize(precip > 0.1, 0.35, "rain_present")
        # Retain the quality score for existing playbook confidence calculations.
        # A penalty alone can still score >= 0.55 despite rain or excessive wind.
        spray_blocked = bool(factors)
        if vpd is not None:
            penalize(vpd < 0.2 or vpd > 3.5, 0.10, "vpd_outside_preferred_range")
    elif op == "harvesting":
        penalize(wind is not None and wind > 36, 0.20, "wind_high")
        penalize(rh is not None and rh > 70, 0.30, "humidity_high")
        penalize(precip > 0.1, 0.45, "rain_present")
        penalize(temp is not None and temp < 0, 0.20, "temperature_below_minimum")
    elif op == "sowing":
        penalize(
            soil_temp is not None and (soil_temp < 8 or soil_temp > 35),
            0.35,
            "soil_temperature_outside_window",
        )
        penalize(precip > 8, 0.20, "heavy_rain_risk")
        if soil_moisture is not None:
            penalize(soil_moisture < SURFACE_MOISTURE_DRY_M3M3, 0.25, "soil_too_dry")
    elif op == "fertilizing":
        penalize(wind > 25, 0.25, "wind_high")
        penalize(precip > 0.2, 0.45, "rain_present")
        penalize(temp is not None and temp > 35, 0.15, "heat_loss_risk")
    elif op == "irrigation":
        penalize(precip > 2, 0.50, "rain_expected_or_present")
        penalize(temp is not None and temp < 2, 0.20, "cold_conditions")
        if soil_moisture is not None:
            penalize(soil_moisture > SURFACE_MOISTURE_WET_M3M3, 0.35, "soil_already_wet")
            if soil_moisture < SURFACE_MOISTURE_DRY_M3M3:
                factors.append("soil_moisture_low")
                score = min(1.0, score + 0.08)

    suitability = _status(score, unsafe=spray_blocked)
    return {
        "operation": op,
        "score": round(max(0.0, min(1.0, score)), 3),
        "suitability": suitability,
        "limiting_factors": factors,
        "safe": suitability != "unsafe",
        "status": "ok",
        # الرطوبة هنا مُنمذَجة سطحيّة لا قراءة حسّاس ولا ماء منطقة الجذور — مُعلَنة.
        "soil_moisture_source": (
            MODELLED_SURFACE_MOISTURE_SOURCE if soil_moisture is not None else None
        ),
    }


def best_operation_frame(frames: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not frames:
        return None

    def rank(frame):
        decision = frame.get("operation") or {}
        return (decision.get("safe") is not False, decision.get("score", 0))

    return max(frames, key=rank)


def advice_ar(decision: dict[str, Any] | None) -> str:
    if not decision:
        return "لا توجد نافذة موثوقة."
    op = decision.get("operation", "operation")
    suitability = decision.get("suitability", "poor")
    if suitability == "insufficient_data":
        return f"بيانات الطقس ناقصة — لا يمكن تأكيد سلامة {op}."
    if decision.get("safe") is False:
        return f"لا ينصح بتنفيذ {op} حالياً."
    if suitability == "optimal":
        return f"النافذة مناسبة جداً لتنفيذ {op}."
    if suitability == "acceptable":
        return f"يمكن تنفيذ {op} مع مراقبة العوامل المحددة."
    if suitability == "poor":
        return f"يفضل تأجيل {op} إن لم تكن العملية عاجلة."
    return f"لا ينصح بتنفيذ {op} حالياً."
