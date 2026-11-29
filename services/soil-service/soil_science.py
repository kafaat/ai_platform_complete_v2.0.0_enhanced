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

from shared.agronomy.crop_salinity import (
    ContractRecord,
    MeasurementMethod,
    Quantity,
    SourceRef,
    SuitabilityPolicy,
    records_from_zero_score_profiles,
)
from shared.agronomy.suitability import range_score as _range_score
from shared.soil_texture import (
    usda_texture_class,  # noqa: F401 -- re-exported for callers of soil_science
)

# ── ملاءمة المحصول (قواعد شفّافة، سياق يمنيّ) ───────────────────────────────────
# لكلّ محصول: نطاق pH الأمثل + الحدّ الأقصى المقبول للملوحة (EC dS/m، عتبة تدهور
# الغلّة FAO) + أقوام مفضّلة. القيم إرشاديّة منشورة — تفسير لا تنبّؤ.
CROP_PROFILES: dict[str, dict] = {
    "wheat": {
        "label_ar": "قمح",
        "ph_opt": (6.0, 7.5),
        "ph_ok": (5.5, 8.5),
        "ec_max": 6.0,  # FAO: عتبة تدهور القمح ~6 dS/m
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
# (الدرجة تبلغ 0 عنده) وإن سمّاه تعليقه «عتبة تدهور الغلّة» — عتبة Maas–Hoffman (بداية
# التراجع) معنى آخر في بطاقات المحاصيل ولا تُنسخ إلى هذه الصيغة.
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
        note="source comment calls ec_max a yield-decline threshold; the formula zeroes at it",
    )


def _salinity_score(ec: float, ec_max: float) -> float:
    """1.0 حتى نصف العتبة؛ يتناقص خطّيّاً إلى 0 عند العتبة (تدهور الغلّة)."""
    if ec <= ec_max * 0.5:
        return 1.0
    if ec >= ec_max:
        return 0.0
    return (ec_max - ec) / (ec_max * 0.5)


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
        factors["ph"] = round(_range_score(float(ph), profile["ph_opt"], profile["ph_ok"]), 3)
    if ec is not None:
        factors["salinity"] = round(_salinity_score(float(ec), profile["ec_max"]), 3)
    if texture_key is not None:
        factors["texture"] = 1.0 if texture_key in profile["textures"] else 0.4

    if not factors:
        return {
            "crop": crop,
            "label_ar": profile["label_ar"],
            "score": None,
            "rating_ar": "بيانات غير كافية",
            "factors": {},
            "limiting_ar": "لا توجد بيانات تربة (pH/EC/قوام) للتقييم",
        }

    score = min(factors.values())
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
        rating = "غير ملائم"

    return {
        "crop": crop,
        "label_ar": profile["label_ar"],
        "score": round(score, 3),
        "rating_ar": rating,
        "factors": factors,
        "limiting_ar": _lim_ar[limiting] if score < 1.0 else "لا قيد بارز",
    }


def rank_crops(
    *, ph: float | None = None, ec: float | None = None, texture_key: str | None = None
) -> list[dict]:
    """يُرتّب كلّ المحاصيل تنازليّاً بالملاءمة لظروف تربة معطاة (المُقيَّم أوّلاً)."""
    out = [crop_suitability(crop=c, ph=ph, ec=ec, texture_key=texture_key) for c in CROP_PROFILES]
    return sorted(out, key=lambda r: (r["score"] is None, -(r["score"] or 0.0)))
