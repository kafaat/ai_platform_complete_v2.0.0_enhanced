"""
api/seed_and_practices.py — اختيار البذور المحسّنة + الأساليب الزراعيّة المحسّنة

جانبان مترابطان لم يُغطّيا كإطار قرار:
  أ. معايير اختيار البذور/الأصناف المحسّنة (ماذا يوازن المزارع)
  ب. أساليب زراعيّة محسّنة (تحميل، زراعة حافظة، تسوية، معدّل بذار)

مبدأ الصدق: **لا نخترع أسماء أصناف يمنيّة محدّدة** لا مرجع موثوق لها. نقدّم
إطار قرار عامّ موثّق (FAO/أكساد) + المعايير التي تثبت جودة الصنف، ونوجّه
المزارع لمصادر الأصناف المعتمدة محلّيّاً (هيئة البحوث والإرشاد الزراعي).

⚠ إرشاد عامّ. الأصناف المعتمدة وأرقامها تُؤخذ من الجهة الرسميّة المحلّيّة.
الأساليب تُكيَّف للظروف المحلّيّة. توجّه لا يفرض — خبرة المزارع تتفوّق.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from datetime import UTC, datetime, timedelta

from core.salinity_policy import MAX_AGE_DAYS

from shared.agronomy.numeric_validation import NumericInputError, finite_number
from shared.agronomy.sowing_depth import POLICY_VERSION, screen_depth
from shared.contracts.soil.moisture_policy import DYNAMIC_PROPERTY_TTL_S, FUTURE_SKEW_TOLERANCE_S
from shared.nursery.lifecycle import MIN_GERMINATION_PCT, MIN_PURITY_PCT, seed_grade_passes


# ════════════════════════════════════════════════════════════════
# أ. معايير اختيار البذور المحسّنة
# ════════════════════════════════════════════════════════════════
def seed_selection_criteria() -> dict:
    """المعايير التي يوازنها المزارع عند اختيار صنف/بذور محسّنة."""
    return {
        "criteria_ar": [
            {"factor_ar": "الإنتاجيّة", "detail_ar": "غلّة الصنف (طن/هكتار) تحت ظروف مشابهة لأرضك."},
            {
                "factor_ar": "التكيّف المناخي",
                "detail_ar": "ملاءمة الصنف لمناخ منطقتك (حرارة المرتفعات/تهامة، الجفاف).",
            },
            {
                "factor_ar": "مقاومة الأمراض والآفات",
                "detail_ar": "أصناف مقاومة للصدأ مثلاً تقلّل الحاجة للمبيدات.",
            },
            {
                "factor_ar": "تحمّل الجفاف/الملوحة",
                "detail_ar": "مهمّ في المناطق الجافّة أو المتأثّرة بالملوحة.",
            },
            {
                "factor_ar": "النقاوة الصنفيّة",
                "detail_ar": "بذار معتمد بنقاوة عالية (~98%) يضمن صفات الصنف.",
            },
            {
                "factor_ar": "نسبة الإنبات",
                "detail_ar": "قدرة إنبات عالية (~85%+) تعني كثافة نباتيّة جيّدة.",
            },
            {
                "factor_ar": "طول الموسم",
                "detail_ar": "أصناف مبكّرة النضج تفيد حيث الموسم قصير أو الماء شحيح.",
            },
            {
                "factor_ar": "جودة المنتج",
                "detail_ar": "صفات الحبّة (بروتين القمح، جودة الخبز) حسب الغرض.",
            },
        ],
        "improved_seed_benefit_ar": (
            "البذور المحسّنة المعتمدة ثمرة أبحاث طويلة: إنتاجيّة أعلى، تكيّف محلّي، "
            "مقاومة أمراض/جفاف، وخفض تكلفة الإنتاج — تعزّز الأمن الغذائي."
        ),
        "source_guidance_ar": (
            "احصل على الأصناف المعتمدة وأرقامها من هيئة البحوث والإرشاد الزراعي "
            "ومكاتب الزراعة المحلّيّة — هي المرجع الرسمي للأصناف الموصى بها لمنطقتك."
        ),
        "caution_ar": (
            "احذر البذار غير المعتمد (مجهول المصدر): قد يحمل أمراضاً أو لا يطابق "
            "الصنف المعلَن. النقاوة والإنبات يُختبران مخبريّاً."
        ),
        "disclaimer_ar": (
            "إطار قرار عامّ (FAO/أكساد). لا نوصي بصنف محدّد — المرجع الرسمي "
            "المحلّي يحدّد الأنسب لأرضك ومناخك."
        ),
    }


def evaluate_seed_source(
    certified: bool, purity_pct: float | None = None, germination_pct: float | None = None
) -> dict:
    """يقيّم جودة مصدر بذار بناءً على الاعتماد والنقاوة والإنبات."""
    flags: list[str] = []
    if type(certified) is not bool or any(
        v is not None and (type(v) not in (int, float) or not 0 <= v <= 100)
        for v in (purity_pct, germination_pct)
    ):
        return {
            "acceptable": False,
            "summary_ar": "تحقق من حالة الاعتماد وأدخل النقاوة والإنبات بين صفر ومئة.",
            "flags_ar": [],
            "disclaimer_ar": "تقييم إرشادي لا يجيز الشحن.",
        }
    ok = certified and seed_grade_passes(purity_pct, germination_pct)
    if purity_pct is None or germination_pct is None:
        flags.append("التقييم غير مكتمل. يلزم تسجيل النقاوة والإنبات معاً.")

    if not certified:
        flags.append("⚠ البذار غير معتمد — خطر أمراض أو عدم مطابقة الصنف. يُفضّل المعتمد.")
    else:
        flags.append("✓ بذار معتمد — صفات الصنف مضمونة نسبيّاً.")

    if purity_pct is not None:
        if purity_pct >= 98:
            flags.append(f"✓ نقاوة صنفيّة ممتازة ({purity_pct:.0f}%).")
        elif purity_pct >= MIN_PURITY_PCT:
            flags.append(f"نقاوة مقبولة ({purity_pct:.0f}%) — المعتمد عادةً ≥98%.")
        else:
            flags.append(f"⚠ نقاوة منخفضة ({purity_pct:.0f}%) — قد تختلط أصناف.")

    if germination_pct is not None:
        if germination_pct >= 85:
            flags.append(f"✓ إنبات جيّد ({germination_pct:.0f}%).")
        elif germination_pct >= MIN_GERMINATION_PCT:
            flags.append(f"إنبات متوسّط ({germination_pct:.0f}%) — زد معدّل البذار للتعويض.")
        else:
            flags.append(f"⚠ إنبات ضعيف ({germination_pct:.0f}%) — كثافة نباتيّة ناقصة محتملة.")

    return {
        "acceptable": ok,
        "summary_ar": "مصدر بذار جيّد." if ok else "راجع مصدر البذار قبل الاعتماد عليه.",
        "flags_ar": flags,
        "disclaimer_ar": "النقاوة والإنبات يُختبران مخبريّاً. إرشاد عامّ.",
    }


# ════════════════════════════════════════════════════════════════
# ب. الأساليب الزراعيّة المحسّنة
# ════════════════════════════════════════════════════════════════
_PRACTICES: dict[str, dict] = {
    "intercropping": {
        "name_ar": "التحميل (الزراعة البينيّة)",
        "what_ar": "زراعة محصولين معاً في الأرض نفسها (مثل بقولي مع ذرة).",
        "benefits_ar": [
            "استغلال أفضل للأرض والماء والضوء",
            "البقولي يثبّت نيتروجيناً يفيد المحصول الآخر",
            "تنويع يقلّل خطر فشل موسم كامل",
        ],
        "caution_ar": "اختر محاصيل لا تتنافس بشدّة على نفس الموارد في نفس التوقيت.",
        "yemen_note_ar": "ملائم للحيازات الصغيرة الشائعة في اليمن — مردود أعلى للمساحة.",
    },
    "conservation_agriculture": {
        "name_ar": "الزراعة الحافظة",
        "what_ar": "تقليل حرث التربة + تغطيتها بالبقايا + تنويع المحاصيل.",
        "benefits_ar": [
            "حفظ رطوبة التربة (مهمّ في المناطق الجافّة)",
            "تقليل انجراف التربة وتحسين بنيتها",
            "زيادة المادّة العضويّة مع الوقت",
        ],
        "caution_ar": "تحتاج إدارة جيّدة للحشائش في البداية. تطبيق تدريجي.",
        "yemen_note_ar": "تحفظ ماء التربة الثمين؛ تنسجم مع المدرّجات التقليديّة.",
    },
    "terracing": {
        "name_ar": "المدرّجات الزراعيّة",
        "what_ar": "تسوية المنحدرات إلى مصاطب أفقيّة تحجز الماء والتربة.",
        "benefits_ar": [
            "تمنع انجراف التربة على المنحدرات",
            "تحجز مياه الأمطار وتزيد تغلغلها",
            "تتيح زراعة أراضٍ جبليّة وعرة",
        ],
        "caution_ar": "تحتاج صيانة دوريّة للجدران الحجريّة لمنع الانهيار.",
        "yemen_note_ar": "إرث يمني عريق — نظام حصاد مياه قلّ نظيره؛ صيانتها تحفظ الزراعة الجبليّة.",
    },
    "supplemental_irrigation": {
        "name_ar": "الريّ التكميلي",
        "what_ar": "ريّ محدود في المراحل الحرجة لمحصول مطري أساساً.",
        "benefits_ar": [
            "يرفع إنتاج المحاصيل المطريّة كثيراً بماء قليل",
            "يركّز الماء في المرحلة الأكثر حساسيّة (انظر حساسيّة الريّ)",
            "كفاءة مائيّة عالية في بلد شحيح",
        ],
        "caution_ar": "يتطلّب معرفة المرحلة الحرجة للمحصول لتوقيت الريّة.",
        "yemen_note_ar": "مثالي لليمن: يجمع الاعتماد على المطر مع ريّ ذكي موفّر للماء.",
    },
}


def supported_practices() -> list[dict]:
    return [
        {"practice": k, "name_ar": v["name_ar"], "what_ar": v["what_ar"]}
        for k, v in _PRACTICES.items()
    ]


def practice_guide(practice: str) -> dict:
    """دليل أسلوب زراعي محسّن (الفائدة + التحذير + السياق اليمني)."""
    p = _PRACTICES.get(practice.strip().lower())
    if not p:
        return {
            "supported": False,
            "message_ar": f"لا دليل لـ«{practice}». المدعوم: "
            + "، ".join(v["name_ar"] for v in _PRACTICES.values()),
        }
    return {
        "supported": True,
        "practice": practice,
        "name_ar": p["name_ar"],
        "what_ar": p["what_ar"],
        "benefits_ar": p["benefits_ar"],
        "caution_ar": p["caution_ar"],
        "yemen_note_ar": p["yemen_note_ar"],
        "disclaimer_ar": "إرشاد عامّ — يُكيَّف للظروف المحلّيّة. خبرة المزارع تتفوّق.",
    }


# ─── إضافات من مقال "بذور النجاح" (Wikifarmer, Dr Ahmed Abdalla) ──


def germination_rate(sprouted: int, total: int) -> dict:
    """يحسب معدّل الإنبات من اختبار عيّنة (مثلاً 86 من 100 = 86%).

    اختبار بسيط يجريه المزارع: ضع عدداً معروفاً من البذور في وسط رطب،
    عدّ ما أنبت خلال 5-10 أيام.
    """
    if (
        type(total) is not int
        or type(sprouted) is not int
        or not 0 <= sprouted <= total
        or total == 0
    ):
        return {"supported": False, "message_ar": "أدخل أعداداً صحيحة (المنبت ≤ الإجمالي)."}
    rate = sprouted / total * 100
    if rate >= 85:
        verdict_ar = "✓ إنبات جيّد — البذور صالحة، ابذر بمعدّل عادي."
    elif rate >= 70:
        verdict_ar = "إنبات متوسّط — زد معدّل البذار للتعويض عن الفاقد."
    else:
        verdict_ar = "⚠ إنبات ضعيف — قد لا تصلح للبذار؛ فكّر في مصدر بذور أفضل."
    return {
        "supported": True,
        "sprouted": sprouted,
        "total": total,
        "germination_pct": round(rate, 1),
        "verdict_ar": verdict_ar,
        "method_ar": (
            "اختبر بنفسك: ضع 100 بذرة (أو 50) في قماش/ورق رطب، عدّ المنبت خلال "
            "5-10 أيام. النسبة = المنبت ÷ الإجمالي × 100."
        ),
        "disclaimer_ar": "اختبار إرشادي بسيط؛ الاختبار المخبري المعتمد أدقّ.",
    }


def storage_check(temp_f: float, humidity_pct: float) -> dict:
    """قاعدة تخزين البذور: مجموع الحرارة (°ف) + الرطوبة النسبيّة% < 100.

    قاعدة عمليّة بسيطة من المقال للحفاظ على حيويّة البذور أطول.
    """
    total = temp_f + humidity_pct
    ok = total < 100
    return {
        "temp_f": temp_f,
        "humidity_pct": humidity_pct,
        "sum": round(total, 1),
        "good_storage": ok,
        "verdict_ar": (
            "✓ تخزين جيّد (المجموع < 100) — يحافظ على حيويّة البذور."
            if ok
            else "⚠ تخزين غير مثالي (المجموع ≥ 100) — خفّض الحرارة أو الرطوبة. "
            "استخدم حاوية محكمة في مكان بارد جافّ."
        ),
        "rule_ar": (
            "قاعدة المئة: مجموع درجة الحرارة (فهرنهايت) + الرطوبة النسبيّة (%) "
            "يجب أن يقلّ عن 100. بارد + جافّ = حيويّة أطول."
        ),
        "tip_ar": (
            "البذور في الثلاجة: ضعها في حاوية محكمة الإغلاق (الثلاجة باردة لكن رطوبتها عالية)."
        ),
        "disclaimer_ar": "قاعدة إرشادية عامّة؛ بعض البذور لها متطلّبات خاصّة.",
    }


def sowing_depth(seed_size_mm: float, precision: bool = False) -> dict:
    """Legacy size heuristic for compatibility only; not a prescription."""
    try:
        seed_size_mm = finite_number(seed_size_mm, "seed_size_mm")
    except NumericInputError:
        return {
            "supported": False,
            "operational_eligible": False,
            "message_ar": "أدخل حجم بذرة منتهياً (مم).",
        }
    if not 0 < seed_size_mm <= 100 or not isinstance(precision, bool):
        return {
            "supported": False,
            "operational_eligible": False,
            "message_ar": "أدخل حجم بذرة صحيحاً (أكبر من صفر وحتى 100 مم).",
        }
    factor = 2 if precision else 5
    depth = seed_size_mm * factor
    return {
        "supported": True,
        "seed_size_mm": seed_size_mm,
        "status": "legacy_educational",
        "operational_eligible": False,
        "recommended_depth_mm": round(depth, 1),
        "factor": factor,
        "advice_ar": (
            f"حساب تعليمي قديم: ~{round(depth, 1)} مم ({factor}× حجم البذرة"
            + (" — زراعة دقيقة)." if precision else ").")
        ),
        "principle_ar": (
            "هذه قاعدة قديمة تقريبية؛ الزراعة الدقيقة لا تعني تقليل العمق البيولوجي. العميق جدّاً "
            "يعيق الظهور، والضحل جدّاً يجفّف البذرة."
        ),
        "note_ar": "يتأثّر بنوع التربة والرطوبة — التربة الرمليّة تتحمّل عمقاً أكبر قليلاً.",
        "disclaimer_ar": "حساب تعليمي غير مؤهّل للتشغيل؛ استخدم نطاق المحصول الموثّق.",
    }


def crop_sowing_depth(
    crop_id: str,
    *,
    variety_id: str | None = None,
    moisture_from_mm: float | None = None,
    moisture_to_mm: float | None = None,
    soil_texture: str = "unknown",
    seedbed_risk: str = "unknown",
) -> dict:
    """Resolve reference cards on the server; never trust a caller's interval."""
    from core.crop_cards.loader import load_crop_card, load_variety_card

    crop = load_crop_card(crop_id)
    block = crop.get("establishment") if isinstance(crop, dict) else None
    variety_status = "not_requested"
    if variety_id is not None:
        variety = load_variety_card(variety_id)
        if not isinstance(variety, dict) or variety.get("parent_crop_id") != crop_id:
            block = None
            variety_status = "unknown_or_mismatched"
        elif "establishment" in variety:
            # A malformed explicit override must not silently fall back.
            block = variety["establishment"]
            variety_status = "variety_reference"
        else:
            variety_status = "crop_reference_only"
    result = screen_depth(
        block,
        moisture_from_mm=moisture_from_mm,
        moisture_to_mm=moisture_to_mm,
        soil_texture=soil_texture,
        seedbed_risk=seedbed_risk,
    )
    if variety_status == "crop_reference_only" and result["status"] == "advisory_candidate":
        result.update(
            status="reference_only",
            candidate_range_mm=None,
            message_ar="لا يوجد نطاق موثّق للصنف؛ نطاق المحصول مرجع عام فقط.",
        )
    return {
        **result,
        "crop_id": crop_id,
        "variety_id": variety_id,
        "variety_status": variety_status,
    }


# ── What a field's own records say about its seedbed ─────────────────────
# Read-only and tenant-scoped. An observation is no judgement that the moisture suits the seed: a
# valid water content (available water too) authorizes no sowing, and no setpoint, prescription or
# device command comes out of here.
FIELD_POLICY_VERSION = "sowing-depth-field.v1"
# Scope of the *measurement* only. Not a recommended sowing depth/threshold.
# Coarser observations, including the canonical default 0–30 cm, are not seedbed data.
MAX_SEEDBED_DEPTH_MM = 100
# Of each property, from each kind of source, in the seedbed and below it, and of the records that can
# serve apart from those that cannot: a sensor's many rows must not push out the one measured depth,
# nor a clock running ahead, another season's depths or a rejected series the one good reading.
# The query parts them by what it can tell; ``evaluate_observation`` judges each of up to MAX_READ rows,
# and MAX_RECORDS of the good and of the rest are told.
MAX_RECORDS = 25
MAX_READ = 500
PROPERTIES = ("soil_moisture", "soil_temperature", "texture", "ec", "bulk_ec", "sowing_depth")
DEPTH_PROCEDURE = "manual-seed-placement.v1"
SURFACE_REFERENCE = "finished_mineral_soil_surface"
PLACEMENT_REPORT = "authenticated_operator_report_unverified"
# How long a record speaks for the seedbed. The texture and the depth the seed was put at do not
# change within a season; a laboratory salinity has the platform's own age limit.
MAX_AGE_S = {
    "soil_moisture": DYNAMIC_PROPERTY_TTL_S,
    "soil_temperature": DYNAMIC_PROPERTY_TTL_S,
    "bulk_ec": DYNAMIC_PROPERTY_TTL_S,
    "ec": MAX_AGE_DAYS * 86400,
    "texture": None,
    "sowing_depth": None,
}
HOLD_REASONS_AR = {
    "local_crop_variety_limits_unvalidated": "لم تُختبر حدود المحصول والصنف محلياً",
    "moisture_suitability_not_established": "لم يحكم مختصّ بأن رطوبة مهد البذرة مناسبة",
    "full_seedbed_spatial_depth_coverage_unverified": "القياسات لا تثبت تغطية الحقل كله",
    "seedbed_crust_compaction_risk_unverified": "لم يُفحص خطر القشرة والانضغاط",
    "machine_acceptance_not_established": "لم تُختبر آلة البذر",
    "active_season_missing": "لا موسم نشط لهذا الحقل",
    "active_season_ambiguous": "للحقل أكثر من موسم نشط",
    "season_crop_ambiguous": "الموسم لا يسمّي محصولاً واحداً",
    "season_crop_unresolved": "محصول الموسم غير معروف في المراجع",
    "requested_season_not_sole_active": "الموسم المطلوب ليس الموسم النشط الوحيد",
    "crop_reference_missing": "لا نطاق مرجعي لهذا المحصول",
    "season_cultivar_not_verified_card": "صنف الموسم بلا بطاقة موثّقة",
    "current_seedbed_moisture_missing": "لا قياس رطوبة حديثاً لمهد البذرة",
    "current_seedbed_temperature_missing": "لا قياس حرارة حديثاً لمهد البذرة",
    "current_seedbed_salinity_missing": "لا تحليل ملوحة سارياً لمهد البذرة",
    "seed_placement_measurement_missing": "لم يُسجَّل عمق بذر مقيس",
    "recorded_conditions_not_judged": "للرطوبة أو الحرارة أو الملوحة قراءات مسجّلة لم يحكم عليها أحد",
    "observation_limit_reached": "للحقل قياسات أكثر مما قُرئ هنا",
}

FIELD_SQL = """SELECT field_id FROM fields WHERE field_id = $1 AND tenant_id = $2::uuid"""
SEASON_SQL = """
    SELECT season_id, crops, cultivar FROM seasons
    WHERE field_id = $1 AND tenant_id = $2::uuid AND status = 'active'
    ORDER BY created_at DESC, season_id LIMIT 2
"""
OBSERVATION_SQL = """
    SELECT * FROM (
    SELECT row_number() OVER (
               PARTITION BY o.property, o.source_type, o.depth_to_cm <= $5,
                            o.quality_status = 'accepted' AND o.quality_flags = '[]'::jsonb
                            AND o.observed_at <= $6 AND o.received_at <= $6
                            AND CASE WHEN o.source_type = 'sensor' THEN o.calibration_id
                                     ELSE o.procedure_id END IS NOT NULL
                            AND CASE o.property
                                WHEN 'ec' THEN o.source_type = 'sensor'
                                    OR o.provenance->>'method_code' = 'saturated_paste'
                                WHEN 'sowing_depth' THEN o.provenance->>'season_id' = $7::text
                                ELSE TRUE END
               ORDER BY o.observed_at DESC, o.observation_id
           ) AS place,
           o.observation_id, o.tenant_id::text AS tenant_id, o.field_id, o.zone_id,
           o.property, o.value_json::text AS value_json, o.unit,
           o.depth_from_cm, o.depth_to_cm, o.observed_at, o.received_at,
           o.source_type, o.source_id, o.procedure_id, o.calibration_id,
           o.quality_status, o.confidence, o.quality_flags::text AS quality_flags_json,
           o.provenance->>'season_id' AS season_id,
           o.provenance->>'surface_reference' AS surface_reference,
           o.provenance->>'method_code' AS method_code,
           o.provenance->>'custody_status' AS custody_status
      FROM soil_observations o
     WHERE o.field_id = $1 AND o.tenant_id = $2::uuid
       AND o.property = ANY($3::text[])
       AND NOT EXISTS (
           SELECT 1 FROM soil_observation_supersessions s
            WHERE s.tenant_id = o.tenant_id
              AND s.superseded_observation_id = o.observation_id
       )
    ) AS newest
     WHERE place <= $4
     ORDER BY observed_at DESC, observation_id
"""


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def _number(raw):
    if isinstance(raw, (bool, str)) or raw is None:
        return None
    try:
        n = float(raw)
    except (ValueError, TypeError, OverflowError):
        return None
    return n if math.isfinite(n) else None


def _json(raw):
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def _age(now, observed, received, limit_s):
    if not all(isinstance(v, datetime) and v.tzinfo is not None for v in (observed, received)):
        return None, "timestamp_unproven"
    age_s = (now - observed).total_seconds()
    # A future or received-before-observed sample is not field-verified. Two clocks may differ by
    # as much as the platform allows everywhere else.
    ahead = max(-age_s, (observed - received).total_seconds(), (received - now).total_seconds())
    if ahead > FUTURE_SKEW_TOLERANCE_S:
        return age_s, "timestamp_inconsistent"
    age_s = max(age_s, 0.0)
    if limit_s is not None and age_s > limit_s:
        return age_s, "stale"
    return age_s, None


def _normal_value(prop, value, unit):
    """Only explicit units; never assume a bare percent is moisture VWC."""
    n = _number(value)
    key = unit.strip().lower() if isinstance(unit, str) else ""
    if prop == "soil_moisture":
        from api.soil_telemetry import classify_soil_moisture_unit

        kind = classify_soil_moisture_unit(unit)
        if kind == "undeclared" or n is None:
            return None, None
        if key in {"m3/m3", "m³/m³"}:
            n = round(n * 100, 6)
        return (n, kind) if 0 <= n <= 100 else (None, None)
    if prop == "soil_temperature":
        return (n, "degC") if key in {"°c", "degc", "celsius"} and n is not None else (None, None)
    if prop in {"ec", "bulk_ec"}:
        # Keep bulk/apparent EC separate from saturated paste ECe.
        return (n, "dS/m") if key == "ds/m" and n is not None and n >= 0 else (None, None)
    if prop == "texture":
        if (
            key in {"", "class"}
            and isinstance(value, str)
            and value
            in {
                "sand",
                "loam",
                "silt",
                "clay",
                "sandy_loam",
                "silty_loam",
                "clay_loam",
                "loamy_sand",
                "sandy_clay_loam",
                "silty_clay_loam",
                "sandy_clay",
                "silty_clay",
            }
        ):
            return value, "class"
        return None, None
    if prop == "sowing_depth" and n is not None:
        # A measured seed placement depth is a value; NOT a soil profile's depth band.
        n = n * 10 if key == "cm" else n if key == "mm" else None
        return (n, "mm") if n is not None and 0 <= n <= 300 else (None, None)
    return None, None


def evaluate_observation(row, *, now, tenant_id, field_id, season_id):
    """Pure evidence normalization; defense-in-depth rejects foreign/malformed rows."""
    if row.get("tenant_id") != tenant_id or row.get("field_id") != field_id:
        return None
    if row.get("quality_status") == "rejected" or row.get("property") not in PROPERTIES:
        return None
    reasons = []
    prop, source_type = row["property"], row.get("source_type")
    if prop == "ec" and source_type == "sensor":
        # Canonical raw sensor rows store 'ec' but measure bulk EC, not ECe.
        prop = "bulk_ec"
    observed, received = row.get("observed_at"), row.get("received_at")
    limit_s = MAX_AGE_S[prop]
    age_s, timestamp_issue = _age(now, observed, received, limit_s)
    if timestamp_issue:
        reasons.append(timestamp_issue)
    if row.get("quality_status") != "accepted":
        reasons.append("quality_not_accepted")
    confidence = _number(row.get("confidence"))
    if confidence is None or not 0 < confidence <= 1:
        reasons.append("confidence_unproven")
    flags = _json(row.get("quality_flags_json"))
    if not isinstance(flags, list) or flags:
        reasons.append("quality_flags_present_or_unknown")
    if source_type not in {"sensor", "field", "laboratory"} or not _nonblank(row.get("source_id")):
        reasons.append("direct_source_unproven")
    if source_type == "sensor" and not _nonblank(row.get("calibration_id")):
        reasons.append("calibration_missing")
    if source_type != "sensor" and not _nonblank(row.get("procedure_id")):
        reasons.append("procedure_missing")
    a, b = _number(row.get("depth_from_cm")), _number(row.get("depth_to_cm"))
    # Rounded: 0.57 cm * 10 is a hair below the 5.7 mm that was measured.
    a, b = (None if cm is None else round(cm * 10, 3) for cm in (a, b))
    if a is None or b is None or not 0 <= a < b <= MAX_SEEDBED_DEPTH_MM:
        reasons.append("depth_band_not_seedbed")
    if prop == "ec" and (
        source_type != "laboratory" or row.get("method_code") != "saturated_paste"
    ):
        reasons.append("ece_extraction_method_unproven")
    value, unit = _normal_value(prop, _json(row.get("value_json")), row.get("unit"))
    if value is None:
        reasons.append("value_or_unit_unproven")
    custody = {}
    if prop == "sowing_depth":
        # Newly explicit field-record convention. It establishes a recorded value,
        # not independent machine validation or a verified placement distribution.
        if (
            source_type != "field"
            or row.get("procedure_id") != DEPTH_PROCEDURE
            or not season_id
            or row.get("season_id") != season_id
            or row.get("surface_reference") != SURFACE_REFERENCE
        ):
            reasons.append("placement_measurement_contract_unproven")
        if value is not None and a is not None and b is not None and not a <= value <= b:
            reasons.append("placement_outside_sample_band")
        # Who stands behind the number: soil-service names the signed-in person of every record it
        # takes since it has a door of its own for them. Nobody has verified either kind on site.
        custody = {
            "custody_status": PLACEMENT_REPORT
            if row.get("custody_status") == PLACEMENT_REPORT
            else "legacy_report_unverified",
            "physical_verification": False,
        }
    return {
        "observation_id": row.get("observation_id"),
        "property": prop,
        "stored_property": row["property"],
        "method_code": row.get("method_code"),
        "zone_id": row.get("zone_id"),
        "value": value,
        "unit": unit,
        "source_unit": row.get("unit"),
        "depth_from_mm": a,
        "depth_to_mm": b,
        "source_type": source_type,
        "source_id": row.get("source_id"),
        "procedure_id": row.get("procedure_id"),
        "calibration_id": row.get("calibration_id"),
        "quality_status": row.get("quality_status"),
        "observed_at": observed.isoformat() if isinstance(observed, datetime) else None,
        "received_at": received.isoformat() if isinstance(received, datetime) else None,
        "valid_until": (
            (observed + timedelta(seconds=limit_s)).isoformat()
            if not reasons and limit_s is not None
            else None
        ),
        "age_s": age_s,
        "confidence": confidence,
        "status": "recorded_context" if not reasons else "unverified_context",
        "reasons": reasons,
        "decision_eligible": False,
        **custody,
    }


def _crop_from_season(seasons):
    if len(seasons) != 1:
        return None, "active_season_missing" if not seasons else "active_season_ambiguous"
    crops = _json(seasons[0].get("crops"))
    if not isinstance(crops, list) or len(crops) != 1 or not isinstance(crops[0], str):
        return None, "season_crop_ambiguous"
    from core.season_phenology import resolve_crop_id

    crop_id = resolve_crop_id(crops[0])
    return (crop_id, None) if crop_id else (None, "season_crop_unresolved")


async def field_sowing_depth(
    conn,
    *,
    field_id: str,
    tenant_id: str,
    expected_season_id: str | None = None,
    now=None,
):
    """Read under the platform's authenticated tenant/farm-scope transaction."""
    field = await conn.fetchrow(FIELD_SQL, field_id, tenant_id)
    if field is None:
        return None
    seasons = await conn.fetch(SEASON_SQL, field_id, tenant_id)
    seasons = [dict(s) for s in seasons]
    season_id = seasons[0]["season_id"] if len(seasons) == 1 else None
    season_mismatch = expected_season_id is not None and season_id != expected_season_id
    if season_mismatch:
        seasons = []
        season_id = expected_season_id
    crop_id, crop_issue = _crop_from_season(seasons)
    if season_mismatch:
        crop_issue = "requested_season_not_sole_active"
    # cultivar is free text in seasons, not a verified variety-card key.
    cultivar = seasons[0].get("cultivar") if len(seasons) == 1 else None
    # Always invoke the manual reference wrapper without caller-supplied moisture/texture.
    advisory = (
        crop_sowing_depth(crop_id)
        if crop_id
        else {
            "supported": False,
            "status": "unsupported_reference",
            "crop_id": None,
            "variety_id": None,
            "variety_status": "not_requested",
            "reference_range_mm": None,
            "source": None,
            "source_scope": None,
            "message_ar": "لا يوجد محصول موسم نشط محدد.",
        }
    )
    now = now or datetime.now(UTC)
    rows = (
        []
        if season_mismatch
        else await conn.fetch(
            OBSERVATION_SQL,
            field_id,
            tenant_id,
            list(PROPERTIES),
            MAX_READ,
            MAX_SEEDBED_DEPTH_MM / 10,
            now + timedelta(seconds=FUTURE_SKEW_TOLERANCE_S),
            season_id,
        )
    )
    evidence, more = [], any(row["place"] >= MAX_READ for row in rows)
    told: Counter = Counter()
    for row in rows:  # newest first
        item = evaluate_observation(
            dict(row), now=now, tenant_id=tenant_id, field_id=field_id, season_id=season_id
        )
        if item is None:
            continue
        kind = (
            row["property"],
            item["source_type"],
            "depth_band_not_seedbed" in item["reasons"],
            item["status"],
        )
        told[kind] += 1
        if told[kind] > MAX_RECORDS:
            more = True
            continue
        evidence.append(item)
    recorded = {item["property"] for item in evidence if item["status"] == "recorded_context"}
    holds = [
        "local_crop_variety_limits_unvalidated",
        "moisture_suitability_not_established",
        "full_seedbed_spatial_depth_coverage_unverified",
        "seedbed_crust_compaction_risk_unverified",
        "machine_acceptance_not_established",
    ]
    if crop_issue:
        holds.append(crop_issue)
    if not advisory.get("supported"):
        holds.append("crop_reference_missing")
    if cultivar:
        holds.append("season_cultivar_not_verified_card")
    if "soil_moisture" not in recorded:
        holds.append("current_seedbed_moisture_missing")
    if "soil_temperature" not in recorded:
        holds.append("current_seedbed_temperature_missing")
    if "ec" not in recorded:
        holds.append("current_seedbed_salinity_missing")
    if "sowing_depth" not in recorded:
        holds.append("seed_placement_measurement_missing")
    if recorded & {"soil_moisture", "soil_temperature", "ec", "bulk_ec"}:
        # A reading ends "missing", never the question: 25 dS/m must not look better than no figure.
        holds.append("recorded_conditions_not_judged")
    if more:
        holds.append("observation_limit_reached")
    expiries = [
        datetime.fromisoformat(item["valid_until"])
        for item in evidence
        if item["valid_until"] is not None
    ]
    # Stable fingerprint of the presented reference and evidence, not a signature
    # or machine authorization; freshness transitions deliberately change it.
    fingerprint = {
        "field_id": field_id,
        "season_id": season_id,
        "crop_id": crop_id,
        "reference_range_mm": advisory.get("reference_range_mm"),
        "reference_source": advisory.get("source"),
        "policy_version": FIELD_POLICY_VERSION,
        "hold_reasons": holds,
        "observations": [
            {key: value for key, value in item.items() if key != "age_s"} for item in evidence
        ],
    }
    digest = hashlib.sha256(
        json.dumps(fingerprint, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    ).hexdigest()
    return {
        **advisory,
        "policy_version": POLICY_VERSION,
        "field_id": field_id,
        "season_id": season_id,
        "input_source": "field_observations",
        "operational_eligible": False,
        "recommended_depth_mm": None,
        "candidate_range_mm": None,
        "field_context": {
            "policy_version": FIELD_POLICY_VERSION,
            "status": "hold",
            "hold_reasons": holds,
            "hold_reasons_ar": [HOLD_REASONS_AR[reason] for reason in holds],
            "observations": evidence,
            "cultivar": cultivar,
            "evaluated_at": now.isoformat(),
            "observations_valid_until": min(expiries).isoformat() if expiries else None,
            "evidence_digest": digest,
            "max_observation_age_s": MAX_AGE_S,
        },
    }


async def sowing_depth_spatial_advisory(req, user):
    """The existing GIS route's read-only mode (``SowingDepthZonesRequest``): tenant-owned
    persisted geometry only."""
    from functools import partial

    from core.season_phenology import resolve_crop_id
    from fastapi import HTTPException
    from fastapi.concurrency import run_in_threadpool

    from api.farm_scope import refuse_ungranted_field
    from api.field_state_projection import season_crop_context
    from api.platform_runtime import _db_unavailable, tenant_connection
    from shared.precision_agriculture.sowing_depth_zones import (
        MAX_ZONES,
        build_sowing_depth_zones,
    )

    assessments = {item.zone_id: item.model_dump(exclude={"zone_id"}) for item in req.assessments}
    if len(assessments) != len(req.assessments):
        raise HTTPException(422, "duplicate_zone_assessment")
    if any(item.moisture_from_mm >= item.moisture_to_mm for item in req.assessments):
        raise HTTPException(422, "invalid_manual_moisture_interval")
    tenant_id = str(user.tenant_id)
    try:
        async with tenant_connection(user) as conn:
            field = await conn.fetchrow(
                "SELECT geometry, crop FROM fields WHERE tenant_id = $1::uuid AND field_id = $2",
                tenant_id,
                req.field_id,
            )
            if field is None:
                raise HTTPException(404, "field_not_found")
            await refuse_ungranted_field(conn, user, req.field_id)
            active = await conn.fetch(
                "SELECT season_id, crops, cultivar, sowing_date FROM seasons "
                "WHERE tenant_id = $1::uuid AND field_id = $2 AND status = 'active' LIMIT 2",
                tenant_id,
                req.field_id,
            )
            season = None
            if req.season_id is not None:
                season = await conn.fetchrow(
                    "SELECT season_id, crops, cultivar, sowing_date, status FROM seasons "
                    "WHERE tenant_id = $1::uuid AND field_id = $2 AND season_id = $3",
                    tenant_id,
                    req.field_id,
                    req.season_id,
                )
                if season is None:
                    raise HTTPException(404, "season_not_found")
            # Never blend drawings for different seasons or imply an unselected season.
            drawings = await conn.fetch(
                "SELECT feature_id AS zone_id, version, kind, geometry FROM drawing_features "
                "WHERE tenant_id = $1::uuid AND field_id = $2 "
                "AND season_id IS NOT DISTINCT FROM $3::text "
                "AND kind IN ('management-zone', 'exclusion-zone') "
                "AND deleted_at IS NULL AND draft = FALSE ORDER BY feature_id LIMIT $4",
                tenant_id,
                req.field_id,
                req.season_id,
                MAX_ZONES + 1,
            )
            # Saving weighs a new zone against these three of every season, so they also stop new
            # ones: say so.
            elsewhere = await conn.fetchval(
                "SELECT count(*) FROM drawing_features "
                "WHERE tenant_id = $1::uuid AND field_id = $2 "
                "AND season_id IS DISTINCT FROM $3::text "
                "AND kind IN ('management-zone', 'prescription-zone', 'exclusion-zone') "
                "AND deleted_at IS NULL AND draft = FALSE",
                tenant_id,
                req.field_id,
                req.season_id,
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise _db_unavailable("قراءة مناطق عمق البذر", exc) from exc

    def safe_resolve(value):
        return resolve_crop_id(value) if isinstance(value, str) else None

    crop_id, variety_id, _, conflicts = season_crop_context(
        safe_resolve(field["crop"]),
        dict(season) if season else None,
        safe_resolve,
    )
    # Sole active season only; unresolved or conflicting
    # crop/season details hold even when manual moisture was supplied.
    seasonal_hold = (
        True
        if season is None
        else (
            len(active) != 1
            or active[0]["season_id"] != req.season_id
            or season["status"] != "active"
        )
    )
    if season is not None:
        crops = season["crops"]
        if isinstance(crops, str):
            crops = json.loads(crops)
        seasonal_hold |= (
            not isinstance(crops, list) or len(crops) != 1 or not safe_resolve(crops[0])
        )
    try:
        answer = await run_in_threadpool(
            partial(
                build_sowing_depth_zones,
                field["geometry"],
                [dict(row) for row in drawings],
                assessments,
                screen=partial(crop_sowing_depth, crop_id, variety_id=variety_id),
                field_id=req.field_id,
                season_id=req.season_id,
                crop_id=crop_id,
                context_hold=seasonal_hold or bool(conflicts),
            )
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {**answer, "zones_outside_season": elsewhere}
