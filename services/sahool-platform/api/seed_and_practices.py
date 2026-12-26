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

from shared.agronomy.numeric_validation import NumericInputError, finite_number
from shared.agronomy.sowing_depth import screen_depth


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
    ok = True

    if not certified:
        flags.append("⚠ البذار غير معتمد — خطر أمراض أو عدم مطابقة الصنف. يُفضّل المعتمد.")
        ok = False
    else:
        flags.append("✓ بذار معتمد — صفات الصنف مضمونة نسبيّاً.")

    if purity_pct is not None:
        if purity_pct >= 98:
            flags.append(f"✓ نقاوة صنفيّة ممتازة ({purity_pct:.0f}%).")
        elif purity_pct >= 95:
            flags.append(f"نقاوة مقبولة ({purity_pct:.0f}%) — المعتمد عادةً ≥98%.")
        else:
            flags.append(f"⚠ نقاوة منخفضة ({purity_pct:.0f}%) — قد تختلط أصناف.")
            ok = False

    if germination_pct is not None:
        if germination_pct >= 85:
            flags.append(f"✓ إنبات جيّد ({germination_pct:.0f}%).")
        elif germination_pct >= 70:
            flags.append(f"إنبات متوسّط ({germination_pct:.0f}%) — زد معدّل البذار للتعويض.")
        else:
            flags.append(f"⚠ إنبات ضعيف ({germination_pct:.0f}%) — كثافة نباتيّة ناقصة محتملة.")
            ok = False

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
    if total <= 0 or sprouted < 0 or sprouted > total:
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
