"""
api/crop_suitability.py — محرّك ملاءمة المحاصيل (معايير مرجّحة، لا ML)

مُستلهَم من التدفّق ٤ (المستند ٨) — الوحيد المبنيّ على قواعد لا CNN. يقيّم
ملاءمة محصول لظروف حقل عبر معايير مرجّحة شفّافة (تربة/ملوحة/حموضة/حرارة)،
ويعلّل كلّ درجة. يحجب دون بيانات تربة كافية (لا تخمين).

المبدأ: قواعد شفّافة قابلة للتفسير (يطابق XAI) لا صندوق أسود. كلّ درجة
ملاءمة مصحوبة بسبب: "الملوحة تمنع X، القمح يتحمّل".

⚠ نطاقات تحمّل المحاصيل من أدبيّات زراعيّة عامّة (FAO) — موسومة كإرشاد يحتاج
معايرة محلّيّة بالصنف اليمني. ليست ثوابت إنتاج.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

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
from shared.agronomy.numeric_validation import finite_number
from shared.agronomy.suitability import aggregate_score, salinity_score, soil_ece
from shared.agronomy.suitability import range_score as _score_range


@dataclass
class CropTolerance:
    """نطاقات تحمّل محصول (FAO — تحتاج معايرة محلّيّة)."""

    crop: str
    name_ar: str
    ph_optimal: tuple[float, float]  # المدى الأمثل
    ph_tolerable: tuple[float, float]  # المدى المحتمَل
    ec_max_dsm: float  # حدّ تصفير مكوّن الملوحة dS/m
    rain_min_mm: float  # أدنى مطر موسمي (للبعل)
    temp_range_c: tuple[float, float]  # مدى الحرارة المناسب


# ⚠ FAO reference ranges — تحتاج معايرة بالصنف اليمني
CROP_TOLERANCES: list[CropTolerance] = [
    CropTolerance("wheat", "قمح", (6.0, 7.5), (5.5, 8.5), 6.0, 300, (10, 25)),
    CropTolerance("barley", "شعير", (6.5, 8.0), (6.0, 8.5), 8.0, 250, (10, 25)),
    CropTolerance("sorghum", "ذرة رفيعة", (5.5, 7.5), (5.0, 8.5), 6.5, 400, (20, 35)),
    CropTolerance("date_palm", "نخيل", (7.0, 8.5), (6.0, 9.0), 12.0, 100, (20, 40)),
    CropTolerance("tomato", "طماطم", (6.0, 6.8), (5.5, 7.5), 2.5, 400, (18, 28)),
    CropTolerance("potato", "بطاطس", (5.0, 6.5), (4.8, 7.0), 1.7, 500, (15, 22)),
    CropTolerance("onion", "بصل", (6.0, 7.0), (5.5, 7.5), 1.2, 350, (13, 24)),
    CropTolerance("alfalfa", "برسيم", (6.5, 7.5), (6.0, 8.5), 2.0, 600, (15, 28)),
]

# ── السياسة المعلنة (عقد shared/agronomy/crop_salinity.py) ─────────────────────
# السلوك الحاليّ مسمّى صراحةً، لا تحويل: ``ec_max_dsm`` **حدّ الدرجة الصفريّة** (مكوّن
# الملوحة يبلغ 0 عنده)، والتجميع مجموع مرجّح بـ``_WEIGHTS`` مع سقف 0.35 عند الفشل الحاسم.
SUITABILITY_POLICY = SuitabilityPolicy.SUITABILITY_SCORE_WEIGHTED
SALINITY_SOURCE = SourceRef(
    source_id="sahool-platform:api.crop_suitability.CROP_TOLERANCES",
    artifact="services/sahool-platform/api/crop_suitability.py",
    reference="FAO reference ranges (flagged in source as needing Yemeni-variety calibration)",
    reference_version="not stated in source",
    quantity_basis="inferred: FieldConditions.ec_dsm is documented as soil salinity (dS/m)",
)


def tolerance_contract_records(
    tolerances: list[CropTolerance], source: SourceRef = SALINITY_SOURCE
) -> list[ContractRecord]:
    """أرقام جدول تحمّل (``CropTolerance``) كما هي، موسومة بمعناها ومصدرها."""
    return records_from_zero_score_profiles(
        ((t.crop, t.ec_max_dsm, t.ph_optimal, t.ph_tolerable) for t in tolerances),
        source,
        quantity=Quantity.SOIL_ECE,
        method=MeasurementMethod.UNSPECIFIED,
    )


def contract_records() -> list[ContractRecord]:
    """أرقام ``CROP_TOLERANCES`` في عقد الملاءمة."""
    return tolerance_contract_records(CROP_TOLERANCES)


@dataclass
class FieldConditions:
    ph: float
    ec_dsm: float  # ملوحة التربة
    season_rain_mm: float | None = None
    temp_mean_c: float | None = None
    irrigated: bool | None = None  # لا نفترض وجود ريّ


@dataclass
class SuitabilityScore:
    crop: str
    name_ar: str
    score: float | None
    rating_ar: str
    reasons_ar: list[str]
    decision: str
    missing_inputs: list[str]
    factors: dict[str, float | None]
    source_id: str
    zero_score_limit_ds_m: float

    def to_dict(self) -> dict:
        return {
            "crop": self.crop,
            "name_ar": self.name_ar,
            "score": round(self.score, 3) if self.score is not None else None,
            "rating_ar": self.rating_ar,
            "reasons_ar": self.reasons_ar,
            "decision": self.decision,
            "display_only": True,
            "missing_inputs": self.missing_inputs,
            "factors": self.factors,
            "policy": SUITABILITY_POLICY.value,
            "source_id": self.source_id,
            "ec_quantity": Quantity.SOIL_ECE.value,
            "salinity_meaning": ValueMeaning.ZERO_SCORE_LIMIT.value,
            "zero_score_limit_ds_m": self.zero_score_limit_ds_m,
        }


@lru_cache(maxsize=128)
def _governing_limits(crop):
    """Card metadata is immutable for a service revision."""
    from core.crop_cards.loader import load_crop_card

    governing = (load_crop_card(crop) or {}).get("governing") or {}
    ph = governing.get("ph") or {}
    return ph.get("min"), ph.get("max"), (governing.get("ece_ds_m") or {}).get("max")


def score_crop(
    cond: FieldConditions, tol: CropTolerance, *, source: SourceRef = SALINITY_SOURCE
) -> SuitabilityScore:
    """Screen only. An observed exclusion survives missing weather, which never earns points."""
    ph = finite_number(cond.ph, "ph")
    if not 0 <= ph <= 14:
        raise ValueError("ph must be in [0,14]")
    if cond.irrigated is not None and not isinstance(cond.irrigated, bool):
        raise ValueError("irrigated must be boolean or null")
    rain = cond.season_rain_mm
    if rain is not None:
        rain = finite_number(rain, "season_rain_mm")
        if rain < 0:
            raise ValueError("season_rain_mm must be non-negative")
    reasons = []
    missing = []
    ph_s = _score_range(ph, tol.ph_optimal, tol.ph_tolerable)
    if ph_s == 1:
        reasons.append(f"الحموضة ({ph}) مثاليّة")
    elif ph_s == 0:
        reasons.append(f"الحموضة ({ph}) عند حدّ التحمّل أو خارجه لمحصول {tol.name_ar}")
    else:
        reasons.append(f"الحموضة ({ph}) خارج النطاق الأمثل لمحصول {tol.name_ar}")

    limit = ZeroScoreLimit(
        tol.crop, tol.ec_max_dsm, Quantity.SOIL_ECE, MeasurementMethod.UNSPECIFIED, source
    )
    reading = soil_ece(cond.ec_dsm)
    ec_s = salinity_score(SUITABILITY_POLICY, reading, limit)
    if ec_s < 1:
        effect = "بلغت درجة الملوحة صفرًا" if ec_s == 0 else "انخفضت درجة الملوحة"
        reasons.append(
            f"{effect} عند ECe {reading.value_ds_m} dS/m. حدّ تصفير المكوّن "
            f"{limit.limit_ds_m} dS/m، ولا يقدّر فقد الغلّة."
        )

    rain_s = None
    if cond.irrigated is None:
        missing.append("irrigated")
        reasons.append("حدّد إن كانت الزراعة مرويّة أم بعليّة.")
    elif cond.irrigated:
        rain_s = 1.0
        reasons.append("استُبعد نقص المطر بناءً على اختيار الريّ. تحقّق من كفاية المياه.")
    elif rain is None:
        missing.append("season_rain_mm")
        reasons.append("أدخل المطر الموسمي للزراعة البعليّة.")
    else:
        rain_s = min(1.0, rain / tol.rain_min_mm)
        if rain_s < 1:
            reasons.append(f"المطر ({rain} مم) دون حاجة {tol.name_ar} ({tol.rain_min_mm} مم)")

    temp_s = None
    if cond.temp_mean_c is None:
        missing.append("temp_mean_c")
        reasons.append("أدخل متوسّط حرارة الموسم.")
    else:
        temp = finite_number(cond.temp_mean_c, "temp_mean_c")
        lo, hi = tol.temp_range_c
        temp_s = 1.0 if lo <= temp <= hi else 0.3
        if temp_s < 1:
            reasons.append(f"متوسّط الحرارة ({temp}°م) خارج النطاق {lo}–{hi}°م.")

    factors = {"ph": ph_s, "salinity": ec_s, "rain": rain_s, "temp": temp_s}
    score = None
    if temp_s is not None and rain_s is not None:
        score = aggregate_score(
            SUITABILITY_POLICY, {"ph": ph_s, "salinity": ec_s, "rain": rain_s, "temp": temp_s}
        )

    # Keep the weighted number for complete comparisons, separate from a decision.
    # A legacy score of zero is not evidence that the crop cannot grow.
    # Keep the number reproducible, but require a distinct governing limit to exclude on EC.
    lower, upper, maximum = _governing_limits(tol.crop)
    ph_excluded = (lower is not None and ph < lower) or (upper is not None and ph > upper)
    if ph_excluded:
        reasons.append("الحموضة خارج نطاق البطاقة الحاكم.")
    salinity_excluded = maximum is not None and reading.value_ds_m > maximum
    if salinity_excluded:
        reasons.append(f"تتجاوز ملوحة الجذور الحد الحاكم في بطاقة المحصول {maximum:g} dS/m.")
    if ph_excluded or salinity_excluded:
        decision, rating = "REJECT", "غير مناسب"
    elif ph_s == 0:
        decision, rating = "HOLD", "مراجعة الحموضة"
    elif ec_s == 0:
        decision, rating = "HOLD", "مراجعة الملوحة"
        reasons.append("صفر المكوّن يستدعي مراجعة الإنبات وعمق القياس والصنف قبل الاستبعاد.")
    elif score is None:
        decision, rating = "HOLD", "بيانات غير كافية"
    elif temp_s != 1 or rain_s != 1:
        decision, rating = "HOLD", "تحتاج الظروف إلى مراجعة"
    elif score < 0.65:
        decision, rating = "HOLD", "حدّي"
    else:
        decision, rating = "PROVISIONAL", "ممتاز" if score >= 0.85 else "جيّد"

    return SuitabilityScore(
        crop=tol.crop,
        name_ar=tol.name_ar,
        score=score,
        rating_ar=rating,
        reasons_ar=reasons,
        decision=decision,
        missing_inputs=missing,
        factors=factors,
        source_id=source.source_id,
        zero_score_limit_ds_m=limit.limit_ds_m,
    )


def rank_crops(cond: FieldConditions, crops: list[str] | None = None) -> dict:
    """Only omitted filters select all crops. Preserve held and excluded rows for explanation."""
    candidates = CROP_TOLERANCES
    if crops is not None:
        if not isinstance(crops, list) or not crops:
            raise ValueError("حدّد محصولاً واحداً على الأقلّ أو احذف مرشّح المحاصيل.")
        known = {t.crop for t in candidates}
        unknown = [c for c in crops if not isinstance(c, str) or c not in known]
        if unknown:
            raise ValueError(f"محاصيل غير معروفة: {unknown}")
        candidates = [t for t in candidates if t.crop in crops]

    scores = [score_crop(cond, t) for t in candidates]
    order = {"PROVISIONAL": 0, "HOLD": 1, "REJECT": 2}
    scores.sort(key=lambda s: (order[s.decision], -(s.score or 0)))
    note = ""
    if scores[0].decision != "PROVISIONAL":
        note = "لا يوجد خيار مؤهّل للمقارنة الأوليّة. راجع القيود والبيانات الناقصة."
    elif (
        len(scores) >= 2
        and scores[1].decision == "PROVISIONAL"
        and scores[0].score is not None
        and scores[1].score is not None
        and abs(scores[0].score - scores[1].score) < 0.1
    ):
        note = (
            f"أعلى محصولَين ({scores[0].name_ar}، {scores[1].name_ar}) متقاربان — "
            "يُنصح برأي مهندس زراعي للاختيار النهائي."
        )

    return {
        "ranked": [s.to_dict() for s in scores],
        "decision": scores[0].decision,
        "display_only": True,
        "note_ar": note,
        "disclaimer_ar": "فحص أوّلي لظروف الحقل. الدرجة لا تتنبّأ بالغلّة. أكّد الملاءمة بالصنف المحلّي والخبرة الميدانيّة.",
    }
