"""Illustrative orchard geometry and timing, independent of site suitability.

Gross square-grid counts exclude no paths or headlands. Production years and
financial ranges are scenario assumptions, never cultivar or market evidence.
"""

from __future__ import annotations

import math

_TREE_PROFILES = {
    "اللوز": {
        "role_ar": "إنتاج مبكر في المثال",
        "spacing_m": 5,
        "first_yield_year": 4,
        "full_yield_year": 7,
        "water_ar": "متوسّط",
        "risk_ar": "متوسّطة",
        "note_ar": "تحقّق من ساعات البرودة وتوافق الملقّحات.",
    },
    "الزيتون": {
        "role_ar": "إنتاج متوسط الأجل في المثال",
        "spacing_m": 6,
        "first_yield_year": 4,
        "full_yield_year": 8,
        "water_ar": "منخفض في المثال",
        "risk_ar": "منخفضة",
        "note_ar": "يتغيّر الإنتاج بحسب الصنف والماء والإدارة.",
    },
    "الفستق": {
        "role_ar": "إنتاج متأخر في المثال",
        "spacing_m": 6,
        "first_yield_year": 7,
        "full_yield_year": 13,
        "water_ar": "متوسّط في المثال",
        "risk_ar": "عالية",
        "note_ar": "تحقّق من توقيت إزهار الذكور والإناث معاً.",
    },
}

_EXAMPLE_MIX = {"اللوز": 0.50, "الزيتون": 0.30, "الفستق": 0.20}
_EXAMPLE_SCOPE = {"evidence_role": "illustrative_only", "is_recommendation": False}


def mixed_orchard_plan(area_ha: float | None = None, mix: dict[str, float] | None = None) -> dict:
    """Calculate an illustrative layout for user-supplied hectares."""
    if area_ha is None or area_ha <= 0 or not math.isfinite(area_ha * 15000):
        return {"supported": False, "message_ar": "أدخل مساحة موجبة بالهكتار."}
    ratios = _EXAMPLE_MIX if mix is None else mix
    if (
        not ratios
        or any(c not in _TREE_PROFILES or not 0 < r <= 1 for c, r in ratios.items())
        or not math.isclose(sum(ratios.values()), 1.0)
    ):
        return {"supported": False, "message_ar": "اختر أنواعاً معروفة بنسب موجبة مجموعها واحد."}

    blocks = []
    cash_flow_timeline: dict[int, list[str]] = {}
    for crop, ratio in ratios.items():
        prof = _TREE_PROFILES[crop]
        crop_area = area_ha * ratio
        spacing = prof["spacing_m"]
        n_trees = math.floor(crop_area * 10_000 / spacing**2)
        if n_trees < (2 if crop == "الفستق" else 1):
            return {"supported": False, "message_ar": "مساحة الكتلة صغيرة جداً لهذا المثال."}
        males_note = ""
        if crop == "الفستق":
            males = math.ceil(n_trees / 11)  # illustrative, at most ten females per male
            males_note = f" (منها ~{males} ذكر للتلقيح)"
        blocks.append(
            {
                "crop_ar": crop,
                "role_ar": prof["role_ar"],
                "area_ha": crop_area,
                "trees": n_trees,
                "males_note_ar": males_note,
                "spacing_m": f"{spacing}×{spacing}",
                "first_yield_year": prof["first_yield_year"],
                "full_yield_year": prof["full_yield_year"],
                "water_ar": prof["water_ar"],
                "risk_ar": prof["risk_ar"],
                "note_ar": prof["note_ar"],
            }
        )
        cash_flow_timeline.setdefault(prof["first_yield_year"], []).append(f"{crop} يبدأ الإنتاج")
        cash_flow_timeline.setdefault(prof["full_yield_year"], []).append(f"{crop} إنتاج كامل")

    timeline_sorted = [
        {"year": y, "events_ar": cash_flow_timeline[y]} for y in sorted(cash_flow_timeline)
    ]

    return {
        "supported": True,
        "area_ha": area_ha,
        **_EXAMPLE_SCOPE,
        "model_ar": "مثال حسابي لبستان مختلط، لا توصية بالزراعة",
        "philosophy_ar": "تقسيم افتراضي للمساحة دون تقييم ملاءمة الموقع أو ربحية الأنواع.",
        "blocks": blocks,
        "total_trees": sum(b["trees"] for b in blocks),
        "cash_flow_timeline_ar": timeline_sorted,
        "layout_advice_ar": "الأعداد نظرية على شبكة مربعة قبل خصم الممرات والحواف.",
        "irrigation_ar": (
            "يلزم تقدير ميزانية مياه الري وتحليل ملوحتها (ECw بوحدة dS/m) "
            "وملوحة مستخلص عجينة التربة المشبعة (ECe بوحدة dS/m) كلّ على حدة."
        ),
        "arid_warning_ar": "لا يعتمد اختيار الكثافة الفعلية على المسافات وحدها. تحقّق من توفر الماء.",
        "strategy_ar": "تحقّق من ساعات البرودة واحتياج الصنف والتلقيح والصرف قبل التخطيط.",
        "disclaimer_ar": "السنوات افتراضية. مواعيد الإنتاج لا تثبت عائداً مالياً.",
    }


def orchard_economics_note(area_ha: float | None = None) -> dict:
    """Economic illustration for the default example, with the same area checks."""
    plan = mixed_orchard_plan(area_ha)
    if not plan["supported"]:
        return plan
    area_ha = plan["area_ha"]
    # نطاقات تقديريّة واسعة (دولار) — تتناسب خطّيّاً مع المساحة
    return {
        "supported": True,
        **_EXAMPLE_SCOPE,
        "area_ha": area_ha,
        "establishment_usd_range": [round(4000 * area_ha), round(8000 * area_ha)],
        "establishment_breakdown_ar": {
            "تجهيز الأرض": [round(800 * area_ha), round(1500 * area_ha)],
            "الشتلات": [round(1200 * area_ha), round(2500 * area_ha)],
            "نظام الريّ بالتنقيط": [round(1500 * area_ha), round(3000 * area_ha)],
            "تسميد وتحسين تربة": [round(500 * area_ha), round(1000 * area_ha)],
        },
        "annual_income_stages_ar": [
            {
                "years": "1-3",
                "usd_range": [0, 0],
                "note_ar": "تأسيس قبل أول إنتاج مفترض",
            },
            {
                "years": "4-5",
                "usd_range": [round(800 * area_ha), round(2500 * area_ha)],
                "note_ar": "اللوز يبدأ + بعض الزيتون",
            },
            {
                "years": "6-7",
                "usd_range": [round(2000 * area_ha), round(6000 * area_ha)],
                "note_ar": "بداية الفستق في السنة السابعة",
            },
            {
                "years": "8-12",
                "usd_range": [round(5000 * area_ha), round(15000 * area_ha)],
                "note_ar": "تدرّج إنتاج الفستق مع اكتمال اللوز والزيتون في المثال",
            },
            {
                "years": "13-15",
                "usd_range": [round(5000 * area_ha), round(15000 * area_ha)],
                "note_ar": "اكتمال إنتاج الفستق المفترض من السنة 13",
            },
        ],
        "high_risks_ar": ["نقص المياه", "ملوحة التربة", "بطء عائد الفستق", "تقلّبات السوق"],
        "disclaimer_ar": (
            "⚠ أرقام تقديريّة واسعة جدّاً (سيناريو لا وعد). تتأثّر بشدّة بالسوق "
            "والإدارة والملوحة وجودة البئر. استشر خبير جدوى زراعيّة قبل أيّ "
            "قرار استثماري. لا تعتمد هذه الأرقام وحدها."
        ),
    }
