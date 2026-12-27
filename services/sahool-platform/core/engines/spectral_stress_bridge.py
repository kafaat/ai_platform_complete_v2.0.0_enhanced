"""core/engines/spectral_stress_bridge.py — جسر مؤشّرات الرطوبة الطيفيّة للقرار.

الفجوة المُكتشَفة (مراجعة ربط المؤشّرات، تحقُّق فعلي بالكود): سهول يحسب ~10
مؤشّرات طيفيّة، عدّة منها **محسوبة بلا ربط بالقرار**. الأهمّ: NDMI (مؤشّر رطوبة
الغطاء، الأنسب علميّاً للإجهاد المائي) محسوب لكن قرار الإجهاد يعتمد عدّ أحداث
الريّ لا الطيف. أمّا MSI فليس محسوباً حاليّاً في هذه الشجرة — الجسر يدعمه لِما
يُحسَب لاحقاً، ويتدهور بصدق إلى unknown حتى ذلك (لا اختراع).

هذا الجسر يربط مؤشّرات الرطوبة الطيفيّة بكشف الإجهاد المائي/الغذائي:
  • NDMI (NIR-SWIR1)/(NIR+SWIR1): محتوى ماء الغطاء — مرتفع=رطب، منخفض=إجهاد
  • MSI (SWIR1/NIR): الإجهاد المائي — مرتفع=إجهاد (عكس NDMI)
  • NDRE: نيتروجين/كلوروفيل (red-edge) — إجهاد غذائي
  • FAPAR: الإشعاع الممتصّ — كفاءة الإنتاج

⚠ المبدأ (اتّساقاً مع field_intelligence_coordinator + صدق المصدر):
  • العتبات من الأدبيّات الطيفيّة الموثّقة (لا اختراع)
  • إشارة استرشاديّة تُدمَج مع القرار الفيزيائي (لا تستبدله)
  • كلّ إشارة لها مصدر وثقة (provenance) — تتّسق مع نمط المايسترو
  • حتمي: عتبات صريحة، لا نموذج

⚠ ليست بديلاً عن القياس الأرضي. مؤشّر الرطوبة الطيفي وكيل (proxy) لحالة
الماء — يُرجَّح بالقياس الميداني (التربة/الريّ) عند توفّره.

المصادر: NDMI/MSI ranges (Gao 1996؛ Hunt & Rock 1989 لـMSI)؛ NDRE للنيتروجين
(Barnes 2000). العتبات تقريبيّة تُضبط ميدانيّاً لكلّ محصول/منطقة.
"""

from __future__ import annotations

import math
from enum import Enum


class StressSignal(str, Enum):
    NONE = "none"
    MILD = "mild"
    MODERATE = "moderate"
    SEVERE = "severe"
    UNKNOWN = "unknown"  # المؤشّر غير متاح (صدق)


# عتبات NDMI (محتوى ماء الغطاء) — من الأدبيّات الطيفيّة.
# NDMI مرتفع = رطب جيّد؛ منخفض/سالب = إجهاد مائي.
NDMI_THRESHOLDS = {
    "healthy": 0.4,  # ≥0.4: رطوبة عالية، لا إجهاد
    "mild": 0.2,  # 0.2–0.4: رطوبة معتدلة
    "moderate": 0.0,  # 0.0–0.2: إجهاد مائي مبدئي
    # <0.0: إجهاد شديد
}

# عتبات MSI (الإجهاد المائي، عكس NDMI) — Hunt & Rock 1989.
# MSI منخفض = صحّي؛ مرتفع = إجهاد. (SWIR1/NIR)
MSI_THRESHOLDS = {
    "healthy": 1.0,  # <1.0: صحّي
    "mild": 1.6,  # 1.0–1.6: إجهاد خفيف
    "moderate": 2.0,  # 1.6–2.0: إجهاد متوسّط
    # >2.0: إجهاد شديد
}


def _valid_index(value, *, normalized: bool) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    if normalized and not -1.0 <= number <= 1.0:
        return None
    if not normalized and number < 0.0:
        return None
    return number


def assess_water_stress_ndmi(ndmi: float | None) -> dict:
    """يحوّل NDMI إلى إشارة إجهاد مائي (حتمي، من الأدبيّات)."""
    ndmi = _valid_index(ndmi, normalized=True)
    if ndmi is None:
        # غياب بيانات أو ناتج غير رقمي (NaN/±inf من قسمة/nodata) ⇒ unknown لا severe.
        return {
            "signal": StressSignal.UNKNOWN.value,
            "index": "ndmi",
            "detail_ar": "NDMI غير متاح/غير رقمي (لا صورة/سحب/فجوة) — لا إشارة (صدق)",
        }
    if ndmi >= NDMI_THRESHOLDS["healthy"]:
        sig = StressSignal.NONE
    elif ndmi >= NDMI_THRESHOLDS["mild"]:
        sig = StressSignal.MILD
    elif ndmi >= NDMI_THRESHOLDS["moderate"]:
        sig = StressSignal.MODERATE
    else:
        sig = StressSignal.SEVERE
    return {
        "signal": sig.value,
        "index": "ndmi",
        "value": round(ndmi, 3),
        "detail_ar": f"NDMI={ndmi:.2f} → إجهاد مائي {sig.value} (محتوى ماء الغطاء)",
    }


def assess_water_stress_msi(msi: float | None) -> dict:
    """يحوّل MSI إلى إشارة إجهاد مائي (عكس NDMI، Hunt & Rock 1989)."""
    msi = _valid_index(msi, normalized=False)
    if msi is None:
        # غياب بيانات أو ناتج غير رقمي (NaN/±inf من قسمة SWIR/NIR/nodata) ⇒ unknown.
        return {
            "signal": StressSignal.UNKNOWN.value,
            "index": "msi",
            "detail_ar": "MSI غير متاح/غير رقمي — لا إشارة (صدق)",
        }
    if msi < MSI_THRESHOLDS["healthy"]:
        sig = StressSignal.NONE
    elif msi < MSI_THRESHOLDS["mild"]:
        sig = StressSignal.MILD
    elif msi < MSI_THRESHOLDS["moderate"]:
        sig = StressSignal.MODERATE
    else:
        sig = StressSignal.SEVERE
    return {
        "signal": sig.value,
        "index": "msi",
        "value": round(msi, 3),
        "detail_ar": f"MSI={msi:.2f} → إجهاد مائي {sig.value} (مؤشّر الإجهاد)",
    }


def _severity_rank(sig: str) -> int:
    return {"none": 0, "mild": 1, "moderate": 2, "severe": 3, "unknown": -1}.get(sig, -1)


def fuse_water_stress(ndmi: float | None = None, msi: float | None = None) -> dict:
    """يدمج إشارات الرطوبة الطيفيّة (NDMI + MSI) في حكم واحد متّسق.

    الاتفاق لا يرفع الثقة: المؤشّران تحويلان لنسبة NIR/SWIR1 نفسها.
    الاختلاف قد ينتج من العتبات؛ لا يثبت ضوضاء أحد القياسين.
    صدق: لو كلاهما غير متاح → unknown (لا اختراع إجهاد).
    """
    a = assess_water_stress_ndmi(ndmi)
    b = assess_water_stress_msi(msi)
    avail = [x for x in (a, b) if x["signal"] != "unknown"]

    if not avail:
        return {
            "fused_signal": StressSignal.UNKNOWN.value,
            "confidence": "none",
            "independent_evidence_count": 0,
            "dependency_groups": [],
            "sources": [a, b],
            "note_ar": "لا مؤشّر رطوبة متاح — لا حكم على الإجهاد المائي (صدق).",
        }

    ranks = [_severity_rank(x["signal"]) for x in avail]
    # نأخذ الأشدّ (احتراز) لكن نُعلن التوافق
    max_rank = max(ranks)
    fused = ["none", "mild", "moderate", "severe"][max_rank]
    agree = len(set(ranks)) == 1 and len(avail) == 2

    if len(avail) == 2:
        # Same-band transforms are not independent corroboration. This changes
        # evidence strength only, not the existing categorical stress thresholds.
        conf = "moderate"
        note = (
            "المؤشّران متّفقان لكنهما غير مستقلين — ثقة استرشادية متوسطة."
            if agree
            else "تصنيفا المؤشّرين مختلفان؛ قد يكون السبب العتبات — راجع المعايرة والميدان."
        )
    else:
        conf = "moderate"
        note = f"مؤشّر واحد متاح ({avail[0]['index']}) — ثقة متوسّطة."

    return {
        "fused_signal": fused,
        "confidence": conf,
        "confidence_basis": "single_spectral_dependency_group",
        "independent_evidence_count": 1,
        "dependency_groups": ["nir_swir1_ratio"],
        "agreement": agree,
        "sources": [a, b],
        "note_ar": note,
        "decision_hint_ar": (
            "إشارة طيفيّة استرشاديّة تُدمَج مع ميزان الماء/التربة. الإجهاد "
            "المتوسّط/الشديد ⇒ راجع جدول الريّ. تبقى الكلمة الأخيرة للقياس الأرضي."
        ),
    }


def index_coverage_report() -> dict:
    """تقرير شفّاف: أيّ مؤشّرات مربوطة بالقرار وأيّها معروض فقط (حوكمة).

    يسدّ فجوة الشفافيّة: يوضّح حالة ربط كلّ مؤشّر (صدق عن النضج).
    """
    return {
        "decision_linked": {
            "ndvi": "صحّة عامّة + اتّجاه (إنذار مبكر) + تقدير الإنتاج",
            "ndre": "إجهاد غذائي (نيتروجين/كلوروفيل)",
            "ndsi": "الملوحة (مربوط بقرار الملوحة عبر المعايرة)",
            "ndwi": "الماء السطحي (ينخفض فوق النبات الكثيف؛ ليس رطوبة الغطاء)",
            "bsi": "التربة العارية (سياق الغطاء)",
            "ndmi": "الإجهاد المائي (مربوط الآن عبر هذا الجسر) ✓",
            "msi": "الإجهاد المائي (محسوب عبر band_math/الشجرة ومربوط بالجسر) ✓",
        },
        "display_or_context_only": {
            "evi": "صحّة محسّنة (مقاومة الغلاف الجوّي) — عرض",
            "savi/msavi": "صحّة مع تصحيح التربة — عرض لكثافة منخفضة",
            "fapar": "الإشعاع الممتصّ — مرشّح لربط الإنتاجيّة مستقبلاً",
            "gli/tgi/vari": "مؤشّرات RGB (طائرات بلا NIR) — عرض",
            "bi/bi2/dbsi/satvi/ndti": "مؤشّرات تربة إضافيّة — سياق/عرض",
            "gndvi": "صحّة (أخضر) — عرض",
        },
        "honesty_note_ar": (
            "شفافيّة الربط: ليست كلّ المؤشّرات المحسوبة مربوطة بالقرار — بعضها "
            "للعرض/السياق. هذا مقصود (تجنّب ضوضاء)، لا نقص. ndmi/msi محسوبان "
            "ومربوطان بقرار الإجهاد المائي (كلاهما عبر band_math)."
        ),
    }


def spectral_confirmation_eligible(ndmi, msi, *, quality_status, temporal_compatible):
    """Shared scientific eligibility; source authority alone cannot validate QA."""
    return (
        isinstance(quality_status, str)
        and quality_status == "validated"
        and temporal_compatible is True
        and _valid_index(ndmi, normalized=True) is not None
        and _valid_index(msi, normalized=False) is not None
    )
