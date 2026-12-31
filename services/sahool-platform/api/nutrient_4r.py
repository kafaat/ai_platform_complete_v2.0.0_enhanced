"""
api/nutrient_4r.py — قواعد 4R للتسميد في التربة الكلسيّة اليمنيّة

خارطة الطريق: المرحلة ٢، البند ١٣.

التربة اليمنيّة كلسيّة (CaCO3 22-36٪، قلويّة عالية). هذا يجعل تسميد النيتروجين
والفوسفور مختلفاً جوهريّاً:
  • اليوريا تتحلّل بسرعة و pH موقع التفاعل يرتفع >8.2 → تطاير الأمونيا
  • الفوسفور يُثبَّت (غير متاح) → الحزم قرب الجذور أفضل من النثر
  • الحديد والزنك يصبحان غير متاحَين → تصحيح ورقي

إطار 4R (right Source / Rate / Time / Place — مرجع IPNI/Mosaic):
نُرجمه لقواعد عمليّة. المبدأ الحاكم: "الاستشعار يوجّه / المختبر يحكم" —
NDVI يحدّد المنطقة، لكنّ المعدّل يبقى BLOCKED حتى توفّر تحليل مختبري للـP/Fe/Zn.

⚠ القيم الإرشاديّة من أدبيّات التربة الكلسيّة (FAO + مراجع)، لكنّها تحتاج
معايرة محلّيّة. موسومة. هذا محرّك قواعد لا ثوابت إنتاج.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import Enum
from typing import Literal

from core.agri_tools.tools.fertilizer import compute as compute_fertilizer
from core.agri_tools.tools.fertilizer import compute as compute_requirement
from core.districts.loader import resolve_stage_nutrient_demand
from core.gdd_phenology import gdd_to_maturity, phenology_progress
from core.season_phenology import resolve_crop_id
from core.thresholds import HIGH_PH_THRESHOLD
from pydantic import BaseModel, ConfigDict, Field

from shared.soil_sampling_guidance import (
    OLSEN_P_DEFICIENT_BELOW_MG_KG,
    OLSEN_P_METHOD_CODES,
    SOIL_LAB_CURRENT_ADVICE_MAX_AGE_DAYS,
    sample_currency_limitation,
)


class Nutrient(str, Enum):
    N = "nitrogen"
    P = "phosphorus"
    K = "potassium"
    FE = "iron"
    ZN = "zinc"


class RecommendationStatus(str, Enum):
    OK = "ok"  # توصية جاهزة
    BLOCKED = "blocked"  # محجوبة — تحتاج تحليل مختبر
    ADVISORY = "advisory"  # إرشاد عام بلا معدّل دقيق


@dataclass
class SoilContext:
    """سياق التربة (من تحليل مختبري لو متاح)."""

    caco3_pct: float | None = None  # كربونات الكالسيوم
    ph: float | None = None
    p_ppm: float | None = None  # فوسفور متاح
    p_method: str | None = None  # طريقة تحليل P (olsen | bray_1 | mehlich_3 | …)
    fe_ppm: float | None = None
    zn_ppm: float | None = None
    om_pct: float | None = None  # مادة عضويّة
    k_ppm: float | None = None  # approved sample, mg/kg; not a calibrated supply


@dataclass
class FourRRecommendation:
    """توصية 4R لعنصر واحد."""

    nutrient: Nutrient
    status: RecommendationStatus
    source_ar: str  # right Source
    rate_ar: str  # right Rate
    timing_ar: str  # right Time
    placement_ar: str  # right Place
    warnings_ar: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "nutrient": self.nutrient.value,
            "status": self.status.value,
            "source_ar": self.source_ar,
            "rate_ar": self.rate_ar,
            "timing_ar": self.timing_ar,
            "placement_ar": self.placement_ar,
            "warnings_ar": self.warnings_ar,
        }


# عتبة CaCO3 التي تُفعّل تحذيرات التربة الكلسيّة (أدبيّات التربة)
_CALCAREOUS_THRESHOLD = 15.0  # %
_HIGH_PH_THRESHOLD = HIGH_PH_THRESHOLD  # قلويّة (المصدر الموحّد core.thresholds)
# قيمة مجهولة ليست صفراً: غياب CaCO3/pH لا يستبعد الخطر، فيُفترَض قائماً (تحذير محافظ).
_UNKNOWN_SOIL_RISK_WARNING = (
    "CaCO3/pH غير معروف — افترض وجود الخطر (CaCO3/pH unknown — assume risk)"
)


def recommend_nitrogen(soil: SoilContext) -> FourRRecommendation:
    """قاعدة N للتربة الكلسيّة: تجنّب تطاير الأمونيا."""
    warnings = []
    is_calc = soil.caco3_pct is not None and soil.caco3_pct >= _CALCAREOUS_THRESHOLD
    high_ph = soil.ph is not None and soil.ph >= _HIGH_PH_THRESHOLD

    source = "كبريتات الأمونيوم أو نترات (أفضل من اليوريا في التربة الكلسيّة)"
    if is_calc or high_ph:
        warnings.append("خطر تطاير الأمونيا عالٍ — تجنّب نثر اليوريا على السطح")
    elif soil.caco3_pct is None or soil.ph is None:
        warnings.append(_UNKNOWN_SOIL_RISK_WARNING + " — خطر تطاير الأمونيا")

    return FourRRecommendation(
        nutrient=Nutrient.N,
        status=RecommendationStatus.ADVISORY,  # المعدّل يحتاج هدف إنتاج/تحليل
        source_ar=source,
        rate_ar="جزّئ الجرعة على دفعتَين-ثلاث (لا دفعة واحدة) لتقليل الفقد",
        timing_ar="ادفع N مع مراحل النموّ النشطة، لا قبلها بكثير",
        placement_ar="ادفن/احقن تحت السطح (banding) بدل النثر — يقلّل التطاير",
        warnings_ar=warnings,
    )


def recommend_phosphorus(soil: SoilContext) -> FourRRecommendation:
    """قاعدة P: الفوسفور مُثبَّت في التربة الكلسيّة → BLOCKED بلا تحليل."""
    is_calc = soil.caco3_pct is not None and soil.caco3_pct >= _CALCAREOUS_THRESHOLD

    if soil.p_ppm is None:
        # absence-of-authority → BLOCKED (مبدأ حاكم)
        return FourRRecommendation(
            nutrient=Nutrient.P,
            status=RecommendationStatus.BLOCKED,
            source_ar="—",
            rate_ar="محجوب: يلزم تحليل مختبري للفوسفور المتاح (Olsen-P)",
            timing_ar="—",
            placement_ar="—",
            warnings_ar=["لا توصية بمعدّل P دون تحليل مختبر — الفوسفور يُثبَّت بشدّة في التربة الكلسيّة"],
        )

    method = str(soil.p_method or "").strip().lower()
    if method not in OLSEN_P_METHOD_CODES:
        # A Bray-1 12 mg/kg used to be reported as "Olsen-P = 12": the threshold below is
        # Olsen-calibrated, so another or an undeclared method gives no P rate.
        return FourRRecommendation(
            nutrient=Nutrient.P,
            status=RecommendationStatus.BLOCKED,
            source_ar="—",
            rate_ar=(
                f"محجوب: طريقة تحليل الفوسفور «{soil.p_method or 'غير مُعلَنة'}» ليست Olsen — "
                "عتبات هذا المحرّك معايَرة على Olsen-P (أعلِن p_method=olsen)"
            ),
            timing_ar="—",
            placement_ar="—",
            warnings_ar=[f"p_method_not_olsen:{method or 'undeclared'}"],
        )

    warnings = []
    if is_calc:
        warnings.append("تثبيت الفوسفور مرتفع — الحزم قرب الجذور أكفأ من النثر بكثير")
    elif soil.caco3_pct is None:
        warnings.append(_UNKNOWN_SOIL_RISK_WARNING + " — خطر تثبيت الفوسفور")
    low_p = soil.p_ppm < OLSEN_P_DEFICIENT_BELOW_MG_KG  # عتبة Olsen-P تقريبيّة
    return FourRRecommendation(
        nutrient=Nutrient.P,
        status=RecommendationStatus.OK if not low_p else RecommendationStatus.ADVISORY,
        source_ar="سوبر فوسفات أو DAP",
        rate_ar=("منخفض" if not low_p else "مرتفع") + f" (Olsen-P = {soil.p_ppm} ppm)",
        timing_ar="عند الزراعة (الفوسفور بطيء الحركة)",
        placement_ar="احزم قرب البذرة/الجذر (banding) — لا تنثر في التربة الكلسيّة",
        warnings_ar=warnings,
    )


def recommend_micronutrient(soil: SoilContext, nutrient: Nutrient) -> FourRRecommendation:
    """قاعدة Fe/Zn: غير متاحَين في التربة الكلسيّة → تصحيح ورقي."""
    val = soil.fe_ppm if nutrient == Nutrient.FE else soil.zn_ppm
    name = "الحديد" if nutrient == Nutrient.FE else "الزنك"
    chelate = (
        "مخلّبي (Fe-EDDHA يقاوم التربة الكلسيّة)"
        if nutrient == Nutrient.FE
        else "كبريتات الزنك أو مخلّبي"
    )

    if val is None:
        return FourRRecommendation(
            nutrient=nutrient,
            status=RecommendationStatus.BLOCKED,
            source_ar="—",
            rate_ar=f"محجوب: يلزم تحليل {name}",
            timing_ar="—",
            placement_ar="—",
            warnings_ar=[f"{name} شائع النقص في التربة الكلسيّة لكن لا معدّل دون تحليل"],
        )

    return FourRRecommendation(
        nutrient=nutrient,
        status=RecommendationStatus.ADVISORY,
        source_ar=chelate,
        rate_ar=f"حسب شدّة النقص ({name} = {val} ppm)",
        timing_ar="رشّ ورقي عند ظهور أعراض الاصفرار بين العروق",
        placement_ar="رشّ ورقي (التطبيق الأرضي غير فعّال — يُثبَّت فوراً)",
        warnings_ar=["التطبيق الأرضي للحديد/الزنك يُهدَر في التربة الكلسيّة — الرشّ الورقي أكفأ"],
    )


# ─── منحنى امتصاص العنصر عبر المراحل (Nutrient Uptake Curve) ────────────────────
# يربط الاحتياج الكلّيّ (crop_demand_kg_ha من fertilizer.compute) بتوزيعه الزمنيّ:
# الامتصاص ليس خطّيّاً — بطيء بدئيّاً، يبلغ ذروته في مرحلة النموّ الفعّال/الإزهار،
# ثمّ يتباطأ أواخر الموسم. هذا يحوّل "كم سماد" إلى "متى" (Right Time في 4R).
#
# ترتيب المراحل من _STAGE_FRACTIONS (مصدر موحّد) — أمّا نِسَب الامتصاص فمستقلّة عن
# أطوال المراحل (الامتصاص مدفوع بالكتلة الحيويّة لا بالزمن).
# ⚠ نِسَب أوّليّة من شكل منحنى الامتصاص العامّ (أدبيّات) — تحتاج معايرة يمنيّة لكلّ
# محصول/عنصر. موسومة calibrated=False. Σ=1.0. **احتياط فقط**: محصولٌ تحمل بطاقته منحنى
# ``phenology.stages[].nutrient_demand`` يُقرأ منحناه أوّلاً (``nutrient_uptake``).
_UPTAKE_FRACTIONS: dict[str, float] = {
    "initial": 0.10,
    "development": 0.35,
    "mid": 0.40,
    "late": 0.15,
}


def _stage_order() -> list[str]:
    """ترتيب المراحل من المصدر الموحّد في season_simulation."""
    from api.season_simulation import _STAGE_FRACTIONS

    return [name for name, _ in _STAGE_FRACTIONS]


def _stage_length_bounds() -> list[tuple[str, float, float]]:
    """حدود التقدّم [start, end] لكلّ مرحلة من أطوالها النسبيّة (لتفسير progress)."""
    from api.season_simulation import _STAGE_FRACTIONS

    bounds: list[tuple[str, float, float]] = []
    acc = 0.0
    for name, length in _STAGE_FRACTIONS:
        bounds.append((name, acc, acc + length))
        acc += length
    return bounds


_NUTRIENT_KEYS: dict[str, str] = {
    "n": "n",
    "nitrogen": "n",
    "p": "p",
    "phosphorus": "p",
    "k": "k",
    "potassium": "k",
}


def _card_uptake_curve(
    crop: str | None, element: str
) -> tuple[list[tuple[str, float, float, float]], str | None, str | None]:
    """منحنى امتصاص العنصر من بطاقة المحصول: [(مرحلة، كسر، بداية، نهاية)] بتقدّم [0,1].

    الكسور مشتقّة لنوافذ FAO-56 في البطاقة نفسها (``phenology.stages``)، فحدود التقدّم
    تُؤخذ من أيّام تلك النوافذ لا من الأطوال العامّة — كسرٌ يُطبَّق على نافذةٍ غير التي
    اشتُقّ لها يُزيح الجرعة زمنيّاً. يُرجِع ([], None, سبب) إن لا منحنى صالحاً.
    """
    from core.crop_cards.loader import stage_nutrient_demand
    from core.season_phenology import resolve_crop_id

    crop_id = resolve_crop_id(crop)
    if crop_id is None:
        return [], None, None
    stages = stage_nutrient_demand(crop_id)
    if not stages:
        return [], crop_id, None
    names = [st["stage"] for st in stages]
    fracs = [st.get(f"{element}_fraction") for st in stages]
    total_days = max(float(st["day_end"]) for st in stages)
    if (
        names != _stage_order()
        or not all(isinstance(f, (int, float)) and f >= 0 for f in fracs)
        or abs(sum(fracs) - 1.0) > 0.01
        or total_days <= 0
    ):
        return [], crop_id, "منحنى البطاقة غير صالح (مراحل/مجموع كسور) — استُعمل المنحنى العامّ"
    curve = [
        (
            st["stage"],
            float(f),
            float(st["day_start"]) / total_days,
            float(st["day_end"]) / total_days,
        )
        for st, f in zip(stages, fracs, strict=True)
    ]
    return curve, crop_id, None


def _generic_uptake_curve() -> list[tuple[str, float, float, float]]:
    return [
        (name, _UPTAKE_FRACTIONS.get(name, 0.0), start, end)
        for name, start, end in _stage_length_bounds()
    ]


def nutrient_uptake(
    crop: str | None,
    stage_or_progress: str | float | None,
    target_uptake_kg_ha: float,
    nutrient: str = "n",
) -> dict:
    """يوزّع الاحتياج الكلّيّ من عنصر على منحنى الامتصاص عبر المراحل — نقيّ حتميّ.

    المدخلات:
      • crop: يُحلّ إلى بطاقة المحصول؛ منحنى البطاقة المرحليّ للعنصر (``nutrient_demand``)
        يُقرأ أوّلاً (``source: crop_card``)، وإلّا المنحنى العامّ (``source: generic``).
      • stage_or_progress: اسم مرحلة (تراكم *شامل* لها)، أو تقدّم موسمي [0,1]
        (استيفاء خطّيّ عبر حدود المراحل)، أو None (المنحنى الكامل بلا "حتى الآن").
      • target_uptake_kg_ha: الاحتياج الموسمي الكلّيّ (مثلاً crop_demand_kg_ha من
        fertilizer.compute). سالب أو صفر ⇒ كمّيّات صفريّة (لا تلفيق).
      • nutrient: العنصر الذي يخصّه الهدف (n/p/k؛ الافتراض n).

    المخرجات (dict): المنحنى لكلّ مرحلة + التراكم "حتى الآن" + المصدر + calibrated=False.
    صدق: لا منحنى معايَر محلّيّاً (منحنى البطاقة تقريب أدبيّ، والعامّ أقلّ منه)؛ عند غياب
    الهدف لا نخترع رقماً.
    """
    element = _NUTRIENT_KEYS.get((nutrient or "").strip().lower())
    if element is None:
        raise ValueError(f"عنصر غير مدعوم لمنحنى الامتصاص: {nutrient!r} (n/p/k)")
    curve, crop_id, card_warning = _card_uptake_curve(crop, element)
    if curve:
        source = "crop_card"
        warnings_ar: list[str] = [
            "منحنى امتصاص البطاقة تقريب أدبيّ غير معايَر محلّيّاً — الكسور تقديريّة",
        ]
    else:
        source = "generic"
        curve = _generic_uptake_curve()
        warnings_ar = [
            "منحنى امتصاص عامّ غير معايَر يمنيّاً — النِّسَب تقديريّة لكلّ محصول/عنصر",
        ]
        if card_warning:
            warnings_ar.append(card_warning)
    target = max(0.0, float(target_uptake_kg_ha or 0.0))
    if target_uptake_kg_ha is not None and target_uptake_kg_ha < 0:
        warnings_ar.append("هدف الامتصاص سالب — عومل كصفر")

    stages: list[dict] = []
    cum_frac = 0.0
    cum_kg = 0.0
    for name, frac, _start, _end in curve:
        kg = frac * target
        cum_frac += frac
        cum_kg += kg
        stages.append(
            {
                "stage": name,
                "stage_fraction": round(frac, 4),
                "uptake_kg_ha": round(kg, 2),
                "cumulative_fraction": round(cum_frac, 4),
                "cumulative_kg_ha": round(cum_kg, 2),
            }
        )

    # التراكم "حتى الآن" حسب نوع stage_or_progress.
    to_date_fraction = 0.0
    matched_stage: str | None = None
    if isinstance(stage_or_progress, str):
        key = stage_or_progress.strip().lower()
        if key in {name for name, *_ in curve}:
            matched_stage = key
            for name, frac, _start, _end in curve:
                to_date_fraction += frac
                if name == key:
                    break
        else:
            warnings_ar.append(f"مرحلة غير معروفة ({stage_or_progress}) — التراكم حتى الآن=0")
    elif isinstance(stage_or_progress, (int, float)) and not isinstance(stage_or_progress, bool):
        p = min(1.0, max(0.0, float(stage_or_progress)))
        for name, frac, start, end in curve:
            if p >= end:
                to_date_fraction += frac
                matched_stage = name
            elif p > start:
                span = end - start
                portion = (p - start) / span if span > 0 else 1.0
                to_date_fraction += frac * portion
                matched_stage = name
                break
            else:
                break

        # A thermal boundary starts the next stage even though uptake through that
        # instant equals the completed fraction of the preceding stage.
        if source == "crop_card" and (maturity := gdd_to_maturity(crop_id)) is not None:
            matched_stage = phenology_progress(crop_id, None, p * maturity)["stage"]

    to_date_fraction = min(1.0, to_date_fraction)
    return {
        "crop": (crop or "").strip().lower() or None,
        "crop_id": crop_id,
        "nutrient": element,
        "source": source,
        "target_uptake_kg_ha": round(target, 2),
        "stages": stages,
        "matched_stage": matched_stage,
        "cumulative_fraction_to_date": round(to_date_fraction, 4),
        "uptake_to_date_kg_ha": round(to_date_fraction * target, 2),
        "calibrated": False,
        "warnings_ar": warnings_ar,
    }


def full_4r_plan(soil: SoilContext, nutrients: list[str] | None = None) -> list[dict]:
    """خطة 4R كاملة لقائمة عناصر (افتراضي: N, P, Fe, Zn — شائعة النقص يمنيّاً)."""
    if nutrients is None:
        nutrients = ["nitrogen", "phosphorus", "iron", "zinc"]
    out = []
    for n in nutrients:
        nut = Nutrient(n)
        if nut == Nutrient.N:
            out.append(recommend_nitrogen(soil).to_dict())
        elif nut == Nutrient.P:
            out.append(recommend_phosphorus(soil).to_dict())
        elif nut == Nutrient.K:
            # A measurement is not a locally calibrated K recommendation.
            measured = soil.k_ppm is not None
            out.append(
                FourRRecommendation(
                    nutrient=Nutrient.K,
                    status=RecommendationStatus.BLOCKED,
                    source_ar="—",
                    rate_ar=(
                        "محجوب: يلزم تفسير التحليل ومعايرة محلية معتمدة"
                        if measured
                        else "محجوب: يلزم تحليل البوتاسيوم ومعايرة محلية معتمدة"
                    ),
                    timing_ar="—",
                    placement_ar="—",
                    warnings_ar=(
                        [f"قياس البوتاسيوم: {soil.k_ppm} mg/kg — ليس جرعة تسميد"]
                        if measured
                        else ["لا توصية للبوتاسيوم دون دليل مختبري ومعايرة محلية"]
                    ),
                ).to_dict()
            )
        elif nut in (Nutrient.FE, Nutrient.ZN):
            out.append(recommend_micronutrient(soil, nut).to_dict())
    return out


def _depth(rows, key: str) -> float | None:
    value = rows[0].get(key) if rows else None
    return float(value) if value is not None else None


def approved_sample_4r_plan(field_id: str, rows, *, as_of: date | None = None) -> dict:
    """Use the measured sample only. The P threshold in this engine is Olsen-P.

    F-SN-04: the newest approved sample gives *current* advice only while it is current
    under the shared policy (``shared.soil_sampling_guidance``): an undated, future-dated
    or older sample stays identified (sample id, date, depth) but the plan is
    ``unavailable`` with the reason in ``limitations``.
    """
    as_of = as_of or datetime.now(UTC).date()
    rows = [dict(row) for row in rows or ()]
    limitations = []
    if rows:
        reason = sample_currency_limitation(rows[0].get("sampled_on"), as_of)
        if reason is not None:
            limitations.append(reason)
    mapping = {
        "ph": ("ph", "1", 14),
        "calcium_carbonate_pct": ("caco3_pct", "%", 100),
        "phosphorus_mg_kg": ("p_ppm", "mg/kg", math.inf),
        "potassium_mg_kg": ("k_ppm", "mg/kg", math.inf),
    }
    soil_values = {}
    evidence_ids = {}
    for row in [] if limitations else rows:
        binding = mapping.get(row["analyte"])
        if binding is None or not row["result_id"]:
            continue
        name, unit, upper = binding
        if row["unit"] != unit:
            continue
        if name == "p_ppm" and str(row["method_code"]).strip().lower() not in OLSEN_P_METHOD_CODES:
            continue
        value = row["value_json"]
        if isinstance(value, str):
            # asyncpg's default JSONB codec returns JSON text.
            try:
                value = json.loads(value)
            except ValueError:
                continue
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= upper:
            continue
        soil_values[name] = value
        if name == "p_ppm":
            soil_values["p_method"] = str(row["method_code"]).strip().lower()
        evidence_ids[name] = str(row["result_id"])
    return {
        "field_id": field_id,
        "status": "available" if evidence_ids else "unavailable",
        "source": "approved_soil_lab",
        "scope": "sample",
        "sample_id": rows[0]["sample_id"] if rows else None,
        "zone_id": rows[0]["zone_id"] if rows else None,
        "sampled_on": rows[0].get("sampled_on") if rows else None,
        "depth_cm_from": _depth(rows, "depth_cm_from"),
        "depth_cm_to": _depth(rows, "depth_cm_to"),
        "limitations": limitations,
        "validity_policy": {"max_sample_age_days": SOIL_LAB_CURRENT_ADVICE_MAX_AGE_DAYS},
        "evidence_ids": evidence_ids,
        "plan": (
            full_4r_plan(
                SoilContext(**soil_values), ["nitrogen", "phosphorus", "potassium", "iron", "zinc"]
            )
            if evidence_ids
            else []
        ),
    }


class FertilizerDistrictUnavailable(ValueError):
    """Retain the existing manual 4R refusal detail across both consumers."""

    def __init__(self, detail: str | dict):
        super().__init__(detail)
        self.detail = detail


def evaluate_fertilizer_scenario(inputs: dict) -> tuple[dict, dict | None]:
    """Resolve one explicit planning scenario, without field or execution authority."""
    effective = inputs
    calibration = None
    district = inputs.get("district")
    if district is not None:
        crop = resolve_crop_id(district["crop"])
        if crop is None:
            raise FertilizerDistrictUnavailable("district_calibration_crop_unknown")
        calibration = resolve_stage_nutrient_demand(
            crop, district_id=district["district_id"], variety=district.get("cultivar")
        )
        if calibration["status"] != "resolved":
            raise FertilizerDistrictUnavailable(calibration)
        factor_name = {"N": "n_factor", "P2O5": "p_factor", "K2O": "k_factor"}[
            inputs["nutrient_basis"]
        ]
        factor = calibration["element_factors"][factor_name]
        effective = {**inputs, "uptake_kg_per_t": inputs["uptake_kg_per_t"] * factor}
        calibration = {**calibration, "seasonal_demand_factor": factor}
    return compute_fertilizer(effective), calibration


class NutrientLine(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True
    )
    nutrient_basis: Literal["N", "P2O5", "K2O"]
    supply_reference: str = Field(min_length=1, max_length=160, pattern=r"^[^\p{Cc}]+$")
    uptake_kg_per_t: float = Field(gt=0, le=1000)
    soil_supply_kg_ha: float = Field(ge=0, le=100000)
    fertilizer_grade_pct: float = Field(ge=1, le=100)
    use_efficiency: float = Field(ge=0.1, le=1)


class SeasonalBudget(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True
    )
    crop: str = Field(min_length=1, max_length=100, pattern=r"^[^\p{Cc}]+$")
    target_yield_t_ha: float = Field(gt=0, le=1000)
    lines: list[NutrientLine] = Field(min_length=1, max_length=3)


def seasonal_plan(budget: SeasonalBudget, crops, plan):
    if budget.crop not in crops or not plan.get("evidence_ids") or plan["status"] != "available":
        raise ValueError("season_crop_and_lab_evidence_required")
    if len({line.nutrient_basis for line in budget.lines}) != len(budget.lines):
        raise ValueError("duplicate_nutrient_basis")
    balances = []
    for line in budget.lines:
        totals = compute_requirement(
            dict(line.model_dump(), target_yield_t_ha=budget.target_yield_t_ha)
        )
        curve = nutrient_uptake(
            budget.crop, None, totals["crop_demand_kg_ha"], nutrient=line.nutrient_basis[0].lower()
        )
        # Round cumulative allocations once, so stages reconcile to the seasonal total.
        cents = round(totals["product_kg_ha"] * 100)
        previous = 0
        for stage in curve["stages"]:
            cumulative = round(cents * stage["cumulative_fraction"])
            stage["budget_product_kg_ha"] = (cumulative - previous) / 100
            previous = cumulative
        if previous != cents:
            raise ValueError("incomplete_uptake_curve")
        balances.append(
            {
                "soil_supply_source": "agronomist_assumption_not_lab_measurement",
                "assumptions": line.model_dump(),
                **totals,
                "uptake_curve": curve,
            }
        )
    return {
        "crop": budget.crop,
        "target_yield_t_ha": budget.target_yield_t_ha,
        "evidence_ids": plan["evidence_ids"],
        "balances": balances,
        "advisory_only": True,
        "requires_agronomist_review": True,
    }
