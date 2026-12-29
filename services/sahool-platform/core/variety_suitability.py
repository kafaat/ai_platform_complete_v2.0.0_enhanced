"""
sahool_core.variety_suitability
===============================
محرّك ملاءمة زراعيّة على مستوى الصنف (variety-aware agronomic suitability).

محرّك نقيّ (pure): المدخل/المخرج الوحيد عبر ``core.crop_cards.loader``.
لا يكتب شيئاً في البطاقات ولا يرفع استثناءات على البيانات الناقصة —
بل يتدهور بصدق (degrade honestly) ويُرجع None/فراغاً عند الجهل.

تنبيه حياديّة الموقع: دالّة ``salinity_suitability`` حسابُ دعمِ قرارٍ لكلّ
حقلٍ (مدخل قياس ECe ميدانيّ) — ليست بيانات تُخزَّن في البطاقة المحايدة
للموقع. تبقى في هذا المحرّك ولا تُكتب أبداً إلى البطاقات.
"""

from __future__ import annotations

import datetime

from core.crop_cards.loader import load_crop_card, load_variety_card

from shared.agronomy.crop_salinity import (
    MeasurementMethod,
    Quantity,
    YieldDeclineCurve,
    crop_card_source,
    records_from_crop_card,
    yield_loss_pct,
)
from shared.agronomy.numeric_validation import finite_number
from shared.agronomy.suitability import soil_ece

# عتبات تصنيف الملاءمة الملحيّة (موثّقة هنا، لا تُخزَّن في البطاقة):
#   - القياس عند/تحت العتبة            ⇒ "suitable"   (0% فقدان)
#   - فوق العتبة وفقدان متوقَّع ≤ 25%   ⇒ "marginal"
#   - فوق العتبة وفقدان متوقَّع  > 25%   ⇒ "unsuitable"
_MARGINAL_MAX_LOSS_PCT = 25.0


def _variety_curve(variety: dict) -> YieldDeclineCurve | None:
    """A parent curve plus an unverified modifier cannot establish a cultivar response."""
    salinity = variety.get("salinity")
    if not isinstance(salinity, dict) or not str(salinity.get("source") or "").strip():
        return None
    variety_id = variety["variety_id"]
    source = crop_card_source(
        {"crop_id": variety_id, "salinity": salinity},
        f"services/sahool-platform/core/crop_cards/varieties/{variety_id}.yaml",
    )
    try:
        return YieldDeclineCurve(
            variety_id,
            finite_number(salinity.get("threshold_ece_ds_m"), "threshold"),
            finite_number(salinity.get("slope_pct_per_ds_m"), "slope"),
            Quantity.SOIL_ECE,
            MeasurementMethod.SATURATION_EXTRACT_25C,
            source,
        )
    except ValueError:
        return None


def variety_salinity_threshold(variety_id: str) -> float | None:
    """Only return the threshold of a documented, cultivar-specific curve."""
    curve = _variety_curve(load_variety_card(variety_id) or {})
    return curve.threshold_ds_m if curve else None


def _reference(reading, curve: YieldDeclineCurve) -> dict:
    loss = yield_loss_pct(reading, curve)
    return {
        "source_id": curve.source.source_id,
        "reference": curve.source.reference,
        "salinity_meaning": curve.meaning.value,
        "threshold_ece_ds_m": curve.threshold_ds_m,
        "slope_pct_per_ds_m": curve.slope_pct_per_ds_m,
        "measured_ece_ds_m": reading.value_ds_m,
        "class": "suitable"
        if loss == 0
        else "marginal"
        if loss <= _MARGINAL_MAX_LOSS_PCT
        else "unsuitable",
        "expected_yield_loss_pct": round(loss, 2),
    }


def salinity_suitability(variety_id: str, measured_ece_ds_m: float) -> dict:
    """Keep the parent yield reference distinct from evidence for this variety."""
    variety = load_variety_card(variety_id)
    try:
        reading = soil_ece(measured_ece_ds_m)
    except ValueError:
        reading = None
    result = {
        "variety_id": variety_id,
        "decision": "HOLD",
        "display_only": True,
        "ec_quantity": Quantity.SOIL_ECE.value,
        "threshold_ece_ds_m": None,
        "measured_ece_ds_m": reading.value_ds_m if reading else None,
        "class": None,
        "expected_yield_loss_pct": None,
        "parent_reference": None,
        "note_ar": "بيانات غير كافية",
    }
    if not variety or not reading or variety.get("variety_id") != variety_id:
        return result

    parent = variety.get("parent_crop_id")
    crop = load_crop_card(parent) if parent else None
    if not crop or crop.get("crop_id") != parent:
        return result
    for curve in records_from_crop_card(
        crop, f"services/sahool-platform/core/crop_cards/{parent}.yaml"
    ):
        if isinstance(curve, YieldDeclineCurve):
            result["parent_reference"] = {"crop": parent, **_reference(reading, curve)}
            result["note_ar"] = "تقييم الصنف معلّق. منحنى الملوحة مرجع للمحصول الأمّ وحده."
            break

    curve = _variety_curve(variety)
    if curve:
        result.update(_reference(reading, curve))
        result["decision"] = "PROVISIONAL"
        result["note_ar"] = "تقدير مرجعي لأثر الملوحة وحدها وفق بطاقة الصنف."
    return result


def expected_harvest(variety_id: str, sowing_date: datetime.date) -> dict:
    """يقدّر تواريخ التزهير/الحصاد من phenology للصنف وتاريخ الزراعة.

    يعتمد phenology.days_to_maturity و days_to_50pct_flowering (تواريخ ISO).
    الحقول None عندما يفتقر الصنف إلى phenology المعنيّة (صدق عند الجهل).
    """
    variety = load_variety_card(variety_id)
    phenology = variety.get("phenology", {}) if variety else {}

    days_to_maturity = phenology.get("days_to_maturity")
    days_to_flowering = phenology.get("days_to_50pct_flowering")

    expected_harvest_date = None
    if days_to_maturity is not None:
        expected_harvest_date = (
            sowing_date + datetime.timedelta(days=int(days_to_maturity))
        ).isoformat()

    expected_flowering_date = None
    if days_to_flowering is not None:
        expected_flowering_date = (
            sowing_date + datetime.timedelta(days=int(days_to_flowering))
        ).isoformat()

    return {
        "variety_id": variety_id,
        "sowing_date": sowing_date.isoformat(),
        "days_to_maturity": days_to_maturity,
        "expected_harvest_date": expected_harvest_date,
        "days_to_50pct_flowering": days_to_flowering,
        "expected_flowering_date": expected_flowering_date,
    }


def variety_disease_watch(variety_id: str) -> dict:
    """يُرجع تحمّلات الأمراض المُصرَّح بها للصنف فقط (لا اختلاق).

    إن كانت disease_resistance_ar فارغة ⇒ resistant_ar [] مع ملاحظة أنّ الدليل
    لا يُصرّح بتحمّل محدّد (يُنصح بمسحٍ ميدانيّ واسع — scout broadly).
    لا تُخترَع أمراض لم تذكرها البطاقة.
    """
    variety = load_variety_card(variety_id)
    if variety is None:
        return {
            "variety_id": variety_id,
            "resistant_ar": [],
            "note_ar": "الصنف غير معروف — لا توجد بطاقة لاستخلاص تحمّلاته",
        }

    resistances = variety.get("variety_traits", {}).get("disease_resistance_ar") or []
    resistant_ar = list(resistances)
    if resistant_ar:
        note = "تحمّلات مُصرَّح بها في الدليل — تبقى المتابعة الميدانيّة مطلوبة"
    else:
        note = "الدليل لا يُصرّح بتحمّل مرضيّ محدّد لهذا الصنف — يُنصح بمسحٍ ميدانيّ واسع"

    return {
        "variety_id": variety_id,
        "resistant_ar": resistant_ar,
        "note_ar": note,
    }
