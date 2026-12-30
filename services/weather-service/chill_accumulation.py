"""Chill accumulation product for deciduous perennials — deterministic.

فجوة تغطية حقيقيّة (كانت تغطية بسيطة فقط): الأشجار المتساقطة (لوز/فستق/عنب/تفّاح)
تحتاج ساعات برودة لكسر السكون؛ نقصها ⇒ إزهار غير منتظم وضعف عقد. المحرّك يحسب من
سلسلة حرارة ساعيّة نموذجين قياسيّين:

- **Chilling Hours** (النموذج الكلاسيكيّ): ساعات بين 0 و7.2°م.
- **Utah Chill Units**: أوزان حسب نطاق الحرارة (تشمل قيماً سالبة فوق 15.9°م).

**النموذج الديناميكيّ (Chill Portions/Erez) غير مُطبَّق هنا — لا نُزيّف تقريباً**؛
يُعلَن ``dynamic_model: not_implemented`` (صدق: لا نُصدِر نموذجاً معقّداً بتقريب خاطئ).

صدق: محصول غير معمِّر/بلا متطلّب معروف ⇒ not_applicable. بلا سلسلة ساعيّة ⇒
insufficient_context. الدور ``supporting`` (المتطلّبات تختلف بالصنف — تحتاج معايرة).
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Any

PRODUCT_ID = "chill_accumulation"
PRODUCT_VERSION = "1.1.0"
THRESHOLD_SET_VERSION = "chill_requirements_v1_uncalibrated"

# متطلّب ساعات البرودة التقريبيّ (Chilling Hours) لكسر السكون. قيم أدبيّة عامّة
# لأصناف شائعة — تختلف كثيراً بالصنف ⇒ الدور supporting (تحتاج معايرة محليّة).
CHILL_REQUIREMENT_HOURS_V1: dict[str, float] = {
    "almond": 300.0,
    "pistachio": 800.0,
    "grape": 150.0,
    "apple": 900.0,
    "pear": 700.0,
    "peach": 600.0,
    "apricot": 400.0,
    "fig": 100.0,
    "pomegranate": 150.0,
    "walnut": 700.0,
}


# The archive publishes about five days late and answers the unpublished hours with null.
# A longer run of missing hours at the end is a gap in the series, not that delay.
ARCHIVE_DELAY_HOURS = 7 * 24


def _utah_unit(temp_c: float) -> float:
    """وحدة برودة Utah لساعة بحرارة temp_c (المعيار الكلاسيكيّ)."""
    if temp_c <= 1.4:
        return 0.0
    if temp_c <= 2.4:
        return 0.5
    if temp_c <= 9.1:
        return 1.0
    if temp_c <= 12.4:
        return 0.5
    if temp_c <= 15.9:
        return 0.0
    if temp_c <= 18.0:
        return -0.5
    return -1.0


def chill_window(start_date: str | None, end_date: str | None) -> tuple[datetime, int] | None:
    """Inclusive UTC calendar dates, one annual cycle at most."""
    if not start_date or not end_date:
        return None
    try:
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    except (TypeError, ValueError):
        return None
    days = (end - start).days + 1
    if start.isoformat() != start_date or end.isoformat() != end_date or not 1 <= days <= 366:
        return None
    return datetime.combine(start, datetime.min.time()), 24 * days


def compute_chill_accumulation(
    *,
    crop: str | None,
    hourly_temp_c: list[Any] | None,
    hourly_time: list[str] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """يحسب Chilling Hours + Utah Chill Units من سلسلة حرارة ساعيّة."""
    provenance: dict[str, Any] = {
        "product": PRODUCT_ID,
        "version": PRODUCT_VERSION,
        "threshold_set": THRESHOLD_SET_VERSION,
        "time_basis": "UTC",
        "scope": "requested_window_only",
        "model": "chilling_hours_0_to_7.2_c",
        "cultivar_calibrated": False,
        "dynamic_model": "not_implemented",  # صدق: لا نُزيّف Chill Portions
    }
    key = (crop or "").strip().lower()
    requirement = CHILL_REQUIREMENT_HOURS_V1.get(key)

    if requirement is None:
        return {
            "status": "not_applicable",
            "crop": crop,
            "reason": "crop_not_a_known_chill_dependent_perennial",
            "evidence_role": "supporting",
            "provenance": provenance,
        }

    window = chill_window(start_date, end_date)

    def insufficient(reason: str) -> dict[str, Any]:
        return {
            "status": "insufficient_context",
            "crop": crop,
            "evidence_role": "supporting",
            "limiting_factors": [reason],
            "expected_hours": window[1] if window else None,
            "provenance": provenance,
        }

    if not hourly_temp_c:
        return insufficient("no_hourly_temperature_series")
    if window is None:
        return insufficient("invalid_or_missing_date_window")
    start, expected = window
    if not hourly_time or len(hourly_time) != expected or len(hourly_temp_c) != expected:
        return insufficient("incomplete_hourly_coverage")

    published = expected
    while published and hourly_temp_c[published - 1] is None:
        published -= 1
    if not published or expected - published > ARCHIVE_DELAY_HOURS:
        return insufficient("incomplete_hourly_coverage")

    temps: list[float] = []
    for i, (stamp, value) in enumerate(zip(hourly_time, hourly_temp_c, strict=True)):
        # Open-Meteo's UTC archive emits one ISO minute stamp per hour.
        if stamp != (start + timedelta(hours=i)).isoformat(timespec="minutes"):
            return insufficient("hourly_timestamps_not_aligned")
        if i >= published:
            continue
        if isinstance(value, bool):
            return insufficient("invalid_hourly_temperature")
        try:
            t = float(value)
        except (TypeError, ValueError, OverflowError):
            return insufficient("invalid_hourly_temperature")
        if not math.isfinite(t):
            return insufficient("invalid_hourly_temperature")
        temps.append(t)

    chilling_hours = sum(1 for t in temps if 0.0 <= t <= 7.2)
    utah_units = round(sum(_utah_unit(t) for t in temps), 1)
    utah_units = max(0.0, utah_units)  # لا رصيد سالب مُبلَّغ
    pct = round(min(1.0, chilling_hours / requirement) * 100.0, 1) if requirement > 0 else None

    note = "المقارنة تخص الفترة المطلوبة ومرجعاً عاماً. يلزم تحديد سكون الصنف واحتياجه محلياً."
    if published < expected:
        note += " لا يتضمن الأرشيف الساعات الأخيرة من الفترة، فالمجموع حتى آخر ساعة متاحة."

    return {
        "status": "ok",
        "crop": crop,
        "covered_until": hourly_time[published - 1],
        "hours_analyzed": len(temps),
        "expected_hours": expected,
        "coverage_fraction": len(temps) / expected,
        "note_ar": note,
        "chilling_hours": chilling_hours,
        "utah_chill_units": utah_units,
        "requirement_hours": requirement,
        "requirement_met_pct": pct,
        "requirement_met": chilling_hours >= requirement,
        "confidence": 0.6,
        "evidence_role": "supporting",
        "provenance": provenance,
    }
