"""soil_science.py — تفسير علميّ نقيّ للتربة: تصنيف القوام (USDA) + ملاءمة المحصول.

وحدة نقيّة (بلا FastAPI/شبكة/قاعدة) — تُختبَر في طبقة الوحدات. تسدّ فجوة حقيقيّة:
soil-service كان يخزّن قراءات الحسّاسات فقط دون أيّ تفسير زراعيّ. هنا:

  • ``usda_texture_class(clay, sand, silt)`` — مثلّث قوام USDA القياسيّ (12 صنفاً).
  • ``crop_suitability(soil, crop)`` — درجة ملاءمة **شفّافة قائمة على قواعد** (لا نموذج
    مُلفَّق): تُقيّم pH والملوحة (EC) والقوام مقابل نطاقات مُوثَّقة لكلّ محصول، وتُعيد
    درجة [0,1] + تصنيف + العوامل المُقيِّدة. المحاصيل مختارة للسياق اليمنيّ.

الأمانة: القيم عتبات زراعيّة منشورة (FAO/جداول إرشاديّة)، والدرجة تفسيريّة لا تنبّؤيّة —
تُعرَض كإرشاد يحتاج معايرة ميدانيّة، لا كحقيقة مطلقة.
"""

from __future__ import annotations

from typing import Literal

from pydantic import ConfigDict

from shared.agronomy.crop_salinity import (
    ContractRecord,
    MeasurementMethod,
    Quantity,
    SourceRef,
    SuitabilityPolicy,
    ValueMeaning,
    ZeroScoreLimit,
    records_from_zero_score_profiles,
)
from shared.agronomy.numeric_validation import FiniteNumericInput
from shared.agronomy.suitability import aggregate_score, salinity_score, soil_ece
from shared.agronomy.suitability import range_score as _range_score
from shared.soil_texture import (
    usda_texture_class,  # noqa: F401 -- re-exported for callers of soil_science
)

# ── ملاءمة المحصول (قواعد شفّافة، سياق يمنيّ) ───────────────────────────────────
# لكلّ محصول: نطاق pH الأمثل + ``ec_max`` = **حدّ الدرجة الصفريّة** للملوحة (EC dS/m:
# الدرجة 1 حتى نصفه وتبلغ 0 عنده — ليس عتبة بداية تدهور الغلّة) + أقوام مفضّلة. القيم
# إرشاديّة منشورة — تفسير لا تنبّؤ.
CROP_PROFILES: dict[str, dict] = {
    "wheat": {
        "label_ar": "قمح",
        "ph_opt": (6.0, 7.5),
        "ph_ok": (5.5, 8.5),
        "ec_max": 6.0,  # يساوي عتبة FAO لبداية تدهور القمح (6.0) — تطابق عددي فقط، انظر العقد
        "textures": {"loam", "clay loam", "silt loam", "silty clay loam"},
    },
    "sorghum": {
        "label_ar": "ذرة رفيعة",
        "ph_opt": (5.5, 7.5),
        "ph_ok": (5.0, 8.5),
        "ec_max": 8.0,  # متحمّل للملوحة والجفاف
        "textures": {"sandy loam", "loam", "clay loam"},
    },
    "tomato": {
        "label_ar": "طماطم",
        "ph_opt": (6.0, 6.8),
        "ph_ok": (5.5, 7.5),
        "ec_max": 2.5,  # حسّاس للملوحة
        "textures": {"loam", "sandy loam", "silt loam"},
    },
    "date_palm": {
        "label_ar": "نخيل التمر",
        "ph_opt": (7.0, 8.5),
        "ph_ok": (6.5, 9.0),
        "ec_max": 12.0,  # شديد التحمّل للملوحة (محصول يمنيّ رئيس)
        "textures": {"sandy loam", "loamy sand", "sand", "loam"},
    },
    "coffee": {
        "label_ar": "بُنّ",
        "ph_opt": (5.5, 6.5),
        "ph_ok": (5.0, 7.0),
        "ec_max": 2.0,  # مرتفعات يمنيّة، حسّاس للملوحة
        "textures": {"loam", "sandy loam", "silt loam"},
    },
}


# ── السياسة المعلنة (عقد shared/agronomy/crop_salinity.py) ─────────────────────
# السلوك الحاليّ مسمّى صراحةً، لا تحويل: ``ec_max`` أعلاه **حدّ الدرجة الصفريّة**
# (الدرجة تبلغ 0 عنده). عتبة Maas–Hoffman (بداية تراجع الغلّة) معنى آخر في بطاقات
# المحاصيل ولا تُنسخ إلى هذه الصيغة.
SUITABILITY_POLICY = SuitabilityPolicy.SUITABILITY_SCORE_LIMITING_FACTOR
SALINITY_SOURCE = SourceRef(
    source_id="soil-service:soil_science.CROP_PROFILES",
    artifact="services/soil-service/soil_science.py",
    reference="FAO guidance tables (paraphrased in source comments)",
    reference_version="not stated in source",
    quantity_basis=(
        "inferred: the `ec` input is unlabelled; it is compared against FAO soil ECe values, "
        "so the contract reads it as soil ECe"
    ),
)


def contract_records() -> list[ContractRecord]:
    """أرقام ``CROP_PROFILES`` كما هي، موسومة بمعناها ومصدرها في عقد الملاءمة."""
    return records_from_zero_score_profiles(
        ((c, p["ec_max"], p["ph_opt"], p["ph_ok"]) for c, p in CROP_PROFILES.items()),
        SALINITY_SOURCE,
        quantity=Quantity.SOIL_ECE,
        method=MeasurementMethod.UNSPECIFIED,
    )


def _salinity_score(ec: float, ec_max: float, *, crop: str = "") -> float:
    """1.0 حتى نصف حدّ الدرجة الصفريّة؛ يتناقص خطّيّاً إلى 0 عند الحدّ (ليس عتبة تدهور الغلّة)."""
    limit = ZeroScoreLimit(
        crop, ec_max, Quantity.SOIL_ECE, MeasurementMethod.UNSPECIFIED, SALINITY_SOURCE
    )
    return salinity_score(SUITABILITY_POLICY, soil_ece(ec), limit)


def crop_suitability(
    *,
    crop: str,
    ph: float | None = None,
    ec: float | None = None,
    texture_key: str | None = None,
) -> dict:
    """درجة ملاءمة شفّافة [0,1] + تصنيف + العوامل المُقيِّدة.

    الدرجة = أدنى درجة عامل متوفّر (Liebig: العامل المُقيِّد يحكم) — صدق: لا نُخفي
    قيداً بالمتوسّط. العوامل الغائبة تُتخطّى (لا تُخترَع). يرفع ValueError لمحصول مجهول.
    """
    profile = CROP_PROFILES.get(crop)
    if profile is None:
        raise ValueError(f"محصول غير معروف: {crop} (المتاح: {', '.join(CROP_PROFILES)})")

    factors: dict[str, float] = {}
    if ph is not None:
        factors["ph"] = round(_range_score(ph, profile["ph_opt"], profile["ph_ok"]), 3)
    if ec is not None:
        factors["salinity"] = round(_salinity_score(ec, profile["ec_max"], crop=crop), 3)
    if texture_key is not None:
        factors["texture"] = 1.0 if texture_key in profile["textures"] else 0.4

    missing = [key for key, value in (("ph", ph), ("ec", ec)) if value is None]
    metadata = {
        "ec_quantity": Quantity.SOIL_ECE.value,
        "salinity_meaning": ValueMeaning.ZERO_SCORE_LIMIT.value,
        "zero_score_limit_ds_m": profile["ec_max"],
        "source_id": SALINITY_SOURCE.source_id,
        "policy": SUITABILITY_POLICY.value,
        "display_only": True,
        "missing_inputs": missing,
    }
    if not factors:
        return {
            **metadata,
            "decision": "HOLD",
            "provisional_score": None,
            "crop": crop,
            "label_ar": profile["label_ar"],
            "score": None,
            "rating_ar": "بيانات غير كافية",
            "factors": {},
            "limiting_ar": "لا توجد بيانات تربة (pH/EC/قوام) للتقييم",
        }

    score = aggregate_score(SUITABILITY_POLICY, factors)
    limiting = min(factors, key=lambda k: factors[k])
    _lim_ar = {"ph": "الحموضة (pH)", "salinity": "الملوحة (EC)", "texture": "القوام"}
    if score >= 0.8:
        rating = "ممتاز"
    elif score >= 0.6:
        rating = "جيّد"
    elif score >= 0.4:
        rating = "متوسّط"
    elif score > 0:
        rating = "ضعيف"
    else:
        rating = "مراجعة العامل المقيّد"

    notes = [_lim_ar[limiting]] if score < 1 else []
    salinity_note = None
    if ec is None:
        notes.append("لم تُقَس ملوحة التربة ECe. التقييم محدود.")
    elif soil_ece(ec).value_ds_m >= profile["ec_max"]:
        salinity_note = f"بلغت درجة الملوحة صفرًا عند حدّ {profile['ec_max']} dS/m أو فوقه. هذا لا يقدّر فقد الغلّة."
    if ph is None:
        notes.append("قياس الحموضة pH مفقود.")
    return {
        **metadata,
        "crop": crop,
        "label_ar": profile["label_ar"],
        "decision": "HOLD" if missing or score == 0 else "PROVISIONAL",
        "score": None if missing else round(score, 3),
        "provisional_score": round(score, 3) if missing else None,
        "rating_ar": "تقييم محدود" if missing and score > 0 else rating,
        "factors": factors,
        "limiting_ar": " ".join(notes) or "لا قيد بارز",
        "salinity_note_ar": salinity_note,
    }


def rank_crops(
    *, ph: float | None = None, ec: float | None = None, texture_key: str | None = None
) -> list[dict]:
    """يُرتّب كلّ المحاصيل تنازليّاً بالملاءمة لظروف تربة معطاة (المُقيَّم أوّلاً)."""
    out = [crop_suitability(crop=c, ph=ph, ec=ec, texture_key=texture_key) for c in CROP_PROFILES]
    return sorted(out, key=lambda r: -(r["score"] or r["provisional_score"] or 0.0))


class SoilEceInput(FiniteNumericInput):
    """Base of a request whose ``ec`` is soil ECe (saturated-paste extract, dS/m).

    Crop salinity tolerances here are ECe thresholds (``Quantity.SOIL_ECE``); a 1:5
    extract, irrigation-water ECw or a sensor's bulk EC compared with them gives a wrong
    verdict. Unknown fields are refused (422), so method/medium metadata is never
    silently dropped, and ``ec_quantity`` may only name ``soil_ece``. No conversion
    between EC methods is made.
    """

    model_config = ConfigDict(extra="forbid")

    ec_quantity: Literal["soil_ece"] = "soil_ece"
