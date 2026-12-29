"""
api/soil_moisture_advisor.py — قراءة مستشعر الرطوبة + قرار الريّ الذكي (RWC)

يطبّق منهجيّة "الريّ الذكي — قراءة بيانات قياس الرطوبة" (ملاحظات نموذج نمو
المحاصيل، يونيو ٢٠٢٦): تحويل قراءة المستشعر الخام (محتوى رطوبة حجمي VWC)
إلى محتوى رطوبة نسبي RWC، ثمّ قرار ريّ مبنيّ على عتبات موثّقة.

الفكرة الجوهريّة (من المستند):
  لا ننظر إلى "كم الماء في التربة" بل إلى "كم يمكن للمحاصيل امتصاصه".
  قراءة VWC=0.30 قد تعني وفرة في الرمل وشُحّاً في الطين — الفرق هو RWC.

الصيغة (من المستند):
  RWC = (θ − θWP) / (θFC − θWP)
  حيث:
    θ   = الرطوبة الحجميّة الحاليّة (قراءة المستشعر)
    θWP = نقطة الذبول (Wilting Point) — تحتها لا يمتصّ النبات
    θFC = السعة الحقليّة (Field Capacity) — أقصى ماء مفيد محتجَز

عتبات قرار الريّ (من المستند):
  RWC < 60%   → يحتاج ريّاً
  RWC 60-80%  → إجهاد خفيف (راقب)
  RWC > 80%   → آمن (قرب السعة الحقليّة)
  VWC ≥ θFC + 0.5·(θs − θFC) → غدق/تشبّع (لا ريّ + تحذير) — إضافة سهول، لا من المستند

⚠ صدق: القيم المرجعيّة (θFC/θWP) تقديريّة حسب نوع التربة — تُقرأ من FAO-56 Table 19
عبر core.engines.fao56 (المصدر الوحيد؛ لا جدول NRCCA موازٍ). الأدقّ قياسها
ميدانيّاً للحقل نفسه (ريّ مُشبع ثمّ صرف — كما يشرح
المستند). نوفّر القيم النوعيّة كبداية، ونحثّ على المعايرة الميدانيّة.
⚠ المستشعر يقيس VWC لا "صعوبة الامتصاص"؛ في الدفيئات عالية التسميد يلزم
أيضاً مراقبة EC وجهد الماء (المستند يفصّل ذلك للخيار مقابل الذرة).
"""

from __future__ import annotations

import math

from core.engines.fao56 import canonical_texture, theta_fc_wp_for_texture

# PARALLEL-TAW-AND-KC-TABLES-DISAGREE-01 — θFC/θWP **لا تُكتَب هنا**. كان هذا الملفّ يحمل
# جدولاً ثالثاً (NRCCA: طميّ 0.40/0.125 ⇒ 275 مم/م) يخالف المحرّك (0.25/0.10 ⇒ 150)
# وsoil_water (175) معاً. بقرار المالك (2026-10-15) يُقرأ θFC/θWP من ``core.engines.fao56``
# (FAO-56 Table 19) وحده. يبقى هنا ما ليس θFC/θWP: الاسم العربيّ والملاحظة وθs (التشبّع،
# يدخل عتبة الغدق فقط — ``waterlogged_threshold``). القوام الذي لا تشبّع مرجعيًّا له
# يأخذ θs من صنفٍ مجاور له، وتقول ملاحظته ذلك.
_SOIL_DISPLAY = {
    "sand": {  # رمليّة
        "name_ar": "رمليّة",
        "theta_s": 0.33,
        "note_ar": "تحتفظ بماء أقلّ، تسرّب سريع، سعة حقليّة منخفضة.",
    },
    "loam": {  # طميّة
        "name_ar": "طميّة",
        "theta_s": 0.47,
        "note_ar": "احتفاظ معتدل بالماء — الأفضل للزراعة.",
    },
    "clay": {  # طينيّة
        "name_ar": "طينيّة",
        "theta_s": 0.55,
        "note_ar": "ماء كثير 'محبوس' — ليس كلّه متاحاً للنبات.",
    },
    **{
        key: {
            "name_ar": name,
            "theta_s": theta_s,
            "note_ar": f"قيمة التشبّع مأخوذة من صنف مجاور ({nearest}).",
        }
        for key, name, theta_s, nearest in (
            ("loamy sand", "رمليّة طميّة", 0.47, "طميّة"),
            ("sandy loam", "طميّة رمليّة", 0.47, "طميّة"),
            ("silt loam", "طميّة غرينيّة", 0.47, "طميّة"),
            ("silt", "غرينيّة", 0.47, "طميّة"),
            ("clay loam", "طميّة طينيّة", 0.47, "طميّة"),
            ("silty clay", "طينيّة غرينيّة", 0.55, "طينيّة"),
        )
    },
}
#: Names of the FAO-56 table that repeat another row.
_SAME_SOIL = {"sandy": "sand", "mixed": "loam"}


def _soil_params(soil_type: str | None) -> dict | None:
    """خصائص التربة للعرض والحساب: θFC/θWP من FAO-56 (المصدر الوحيد) + بيانات العرض.

    ``None`` لقوام خارج الجدول: كان يُحسَب كطميّة بصمت.
    """
    key = canonical_texture(soil_type)
    key = _SAME_SOIL.get(key, key)
    if key not in _SOIL_DISPLAY:
        return None
    theta_fc, theta_wp = theta_fc_wp_for_texture(key)
    return {**_SOIL_DISPLAY[key], "theta_fc": theta_fc, "theta_wp": theta_wp}


#: Both limits were measured and the texture has no name: waterlogging is still warned about, at the
#: loam reference that every unnamed soil had before.
_UNNAMED_SOIL = {"name_ar": None, "theta_s": _SOIL_DISPLAY["loam"]["theta_s"]}


def _input_error(
    vwc: float,
    soil_type: str | None,
    theta_fc: float | None,
    theta_wp: float | None,
    root_depth_m: float | None,
) -> str | None:
    """Why no decision can be made from these inputs, or ``None``."""
    for name, value in (
        ("قراءة الرطوبة الحجميّة", vwc),
        ("السعة الحقليّة", theta_fc),
        ("نقطة الذبول", theta_wp),
    ):
        if value is not None and not 0 <= value <= 1:  # NaN too
            return f"{name} كسر بين 0 و1 (20% تُكتب 0.20) — تحقّق من القيمة."
    if root_depth_m is not None and not (math.isfinite(root_depth_m) and root_depth_m > 0):
        return "عمق الجذور يجب أن يكون أكبر من صفر."
    if _soil_params(soil_type) is None and (theta_fc is None or theta_wp is None):
        named = (
            f"قوام التربة «{soil_type}» غير معروف"
            if (soil_type or "").strip()
            else "لم يُذكر قوام التربة"
        )
        return f"{named} — اختر قوامًا من القائمة، أو أدخل السعة الحقليّة ونقطة الذبول المقيستين معًا."
    return None


# عتبات قرار الريّ على RWC (من المستند)
_RWC_NEED = 0.60  # تحتها: يحتاج ريّاً
_RWC_SAFE = 0.80  # فوقها: آمن

# عتبة التشبّع/الغدق: VWC ≥ θFC + k·(θs − θFC) ⇒ "waterlogged" (لا ريّ + تحذير).
# k = 0.5: منتصف المسافة بين السعة الحقليّة والتشبّع — فوق θFC يصرف الماء
# الجاذبيّ خلال ١–٣ أيّام عادةً، أمّا البقاء في النصف العلويّ نحو θs فيعني مسامّ
# هوائيّة شبه مسدودة (نقص أكسجين الجذور). قيمة اصطلاحيّة محافظة لا معايرة حقليّة؛
# بين θFC والعتبة يبقى القرار "safe" (لا ريّ) كما كان.
_WATERLOGGED_K = 0.5


def waterlogged_threshold(theta_fc: float, theta_s: float) -> float | None:
    """عتبة VWC للغدق = θFC + k·(θs − θFC)؛ None حين θs ≤ θFC (لا مرجع تشبّع صالح)."""
    if theta_s <= theta_fc:
        return None
    return theta_fc + _WATERLOGGED_K * (theta_s - theta_fc)


# عمق منطقة الجذور الفعّال (متر) — لحساب كمّيّة الريّ (FAO-56 جدول ٢٢)
# المرجع: FAO Irrigation & Drainage Paper 56 (Allen et al. 1998)
_ROOT_DEPTH_M = {
    "wheat": 1.2,
    "barley": 1.2,
    "maize": 1.0,
    "ذرة": 1.0,
    "millet": 1.0,
    "sorghum": 1.5,
    "potato": 0.5,
    "tomato": 0.9,
    "onion": 0.4,
    "cucumber": 0.8,
    "خيار": 0.8,
    "alfalfa": 1.5,
    "olive": 1.5,
    "زيتون": 1.5,
    "citrus": 1.2,
    "grape": 1.2,
    "عنب": 1.2,
    "vegetables": 0.4,
    "خضروات": 0.4,
}
_DEFAULT_ROOT_DEPTH_M = 0.6  # افتراضي محافظ حين يُجهل المحصول


def list_soil_types() -> dict:
    """أنواع التربة وقيمها المرجعيّة (للاختيار في الواجهة)."""
    return {
        "soil_types": {k: _soil_params(k) for k in _SOIL_DISPLAY},
        "note_ar": (
            "قيم نوعيّة تقديريّة (FAO-56 Table 19). للدقّة، عايِر حقلك ميدانيّاً: "
            "اروِ حتّى الإشباع، انتظر الصرف الطبيعي، وسجّل القراءة المستقرّة "
            "كسعة حقليّة."
        ),
    }


def compute_rwc(
    vwc: float,
    soil_type: str = "loam",
    theta_fc: float | None = None,
    theta_wp: float | None = None,
) -> dict:
    """يحوّل قراءة المستشعر (VWC) إلى محتوى رطوبة نسبي RWC + قرار ريّ.

    vwc: الرطوبة الحجميّة من المستشعر (نسبة 0-1، مثلاً 0.20 = 20%).
    soil_type: قوام من جدول FAO-56 (يحدّد θFC/θWP النوعيّة).
    theta_fc/theta_wp: قيم مُعايَرة ميدانيّاً (تتجاوز النوعيّة — الأدقّ).
    """
    if (error := _input_error(vwc, soil_type, theta_fc, theta_wp, None)) is not None:
        return {"ok": False, "error_ar": error}
    st = _soil_params(soil_type) or _UNNAMED_SOIL
    fc = theta_fc if theta_fc is not None else st["theta_fc"]
    wp = theta_wp if theta_wp is not None else st["theta_wp"]
    calibrated = theta_fc is not None or theta_wp is not None

    # تحقّق منطقي
    if fc <= wp:
        return {
            "ok": False,
            "error_ar": "السعة الحقليّة يجب أن تفوق نقطة الذبول — تحقّق من القيم.",
        }

    # المستند يعرض مقياسين:
    #  ١) RWC الكامل = (θ−θWP)/(θFC−θWP) — الأدقّ علميّاً (نطاق الماء المتاح)
    #  ٢) نسبة عمليّة مبسّطة = θ/θFC — يستخدمها المستند في مثاله العملي
    #     (قراءة 20% ÷ سعة حقليّة 35% ≈ 57%)
    # نحسب الاثنين؛ القرار على RWC الكامل (الأدقّ)، ونعرض النسبة المبسّطة أيضاً.
    rwc_raw = (vwc - wp) / (fc - wp)
    rwc = max(0.0, min(1.0, rwc_raw))
    rwc_pct = round(rwc * 100, 1)
    fc_ratio_pct = round(min(1.0, vwc / fc) * 100, 1) if fc > 0 else 0.0

    # التشبّع: θs من جدول العرض النوعيّ (قيمة تقديريّة). لو عُويِرت θFC فوق θs
    # النوعيّة فلا مرجع تشبّع صالح ⇒ لا قرار غدق (يبقى "safe"، أي لا ريّ أيضاً).
    theta_s = st["theta_s"]
    wl_threshold = waterlogged_threshold(fc, theta_s)

    # قرار الريّ حسب العتبات الموثّقة
    if wl_threshold is not None and vwc >= wl_threshold:
        decision = "waterlogged"
        decision_ar = "تشبّع/غدق — لا تروِ"
        reason_ar = (
            f"الرطوبة الحجميّة {round(vwc * 100, 1)}% تجاوزت عتبة الغدق "
            f"{round(wl_threshold * 100, 1)}% (منتصف المسافة بين السعة الحقليّة "
            f"{round(fc * 100, 1)}% والتشبّع {round(theta_s * 100, 1)}%) — "
            "⚠ خطر اختناق الجذور وتعفّنها. أوقف الريّ وتحقّق من الصرف."
        )
    elif rwc < _RWC_NEED:
        decision = "irrigate"
        decision_ar = "يحتاج ريّاً الآن"
        reason_ar = (
            f"المحتوى النسبي {rwc_pct}% دون عتبة {int(_RWC_NEED * 100)}% — "
            "النبات يقترب من الإجهاد المائي."
        )
    elif rwc < _RWC_SAFE:
        decision = "monitor"
        decision_ar = "إجهاد خفيف — راقب"
        reason_ar = (
            f"المحتوى النسبي {rwc_pct}% في نطاق الإجهاد الخفيف "
            f"({int(_RWC_NEED * 100)}-{int(_RWC_SAFE * 100)}%) — جهّز للريّ قريباً."
        )
    else:
        decision = "safe"
        decision_ar = "آمن — لا حاجة للريّ"
        reason_ar = (
            f"المحتوى النسبي {rwc_pct}% فوق {int(_RWC_SAFE * 100)}% — "
            "قرب السعة الحقليّة. ريّ زائد يتسرّب ويُهدر."
        )

    return {
        "ok": True,
        "vwc": round(vwc, 3),
        "vwc_pct": round(vwc * 100, 1),
        "rwc": round(rwc, 3),
        "rwc_pct": rwc_pct,
        "fc_ratio_pct": fc_ratio_pct,
        "fc_ratio_note_ar": (
            f"نسبة عمليّة مبسّطة (θ/سعة حقليّة) = {fc_ratio_pct}% — "
            "يستخدمها بعض المزارعين كتقدير سريع؛ القرار أعلاه على RWC الأدقّ."
        ),
        "soil_type_ar": st["name_ar"],
        "theta_fc": round(fc, 3),
        "theta_wp": round(wp, 3),
        "theta_s": round(theta_s, 3),
        "waterlogged_threshold_vwc": (round(wl_threshold, 3) if wl_threshold is not None else None),
        "irrigation_allowed": decision in ("irrigate", "monitor"),
        "calibrated": calibrated,
        "decision": decision,
        "decision_ar": decision_ar,
        "reason_ar": reason_ar,
        "disclaimer_ar": (
            "القرار مبنيّ على عتبات نوعيّة. "
            + (
                "القيم مُعايَرة ميدانيّاً (دقّة أعلى)."
                if calibrated
                else "للدقّة، عايِر السعة الحقليّة لحقلك ميدانيّاً."
            )
            + " في الدفيئات عالية التسميد، راقب أيضاً EC وجهد الماء."
        ),
    }


def irrigation_amount_mm(
    vwc: float,
    soil_type: str = "loam",
    crop: str | None = None,
    root_depth_m: float | None = None,
    theta_fc: float | None = None,
) -> dict:
    """يحسب كمّيّة الريّ اللازمة (ملّيمتر) لإعادة التربة للسعة الحقليّة.

    المعادلة الفيزيائيّة القياسيّة (FAO-56):
      كمّيّة الريّ (مم) = (θFC − θ) × عمق منطقة الجذور (مم)
    ليست تخميناً — معادلة حجميّة مباشرة. تُرجع 0 إن كانت التربة عند/فوق
    السعة الحقليّة (لا حاجة للريّ). قوام مجهول بلا ``theta_fc`` ⇒ ``ValueError``.
    """
    fc = theta_fc
    if fc is None:
        st = _soil_params(soil_type)
        if st is None:
            raise ValueError(f"unknown soil texture: {soil_type!r}")
        fc = st["theta_fc"]

    if root_depth_m is not None:
        depth_m = root_depth_m
    elif crop and (crop.lower() in _ROOT_DEPTH_M or crop in _ROOT_DEPTH_M):
        depth_m = _ROOT_DEPTH_M.get(crop.lower()) or _ROOT_DEPTH_M.get(crop)
    else:
        depth_m = _DEFAULT_ROOT_DEPTH_M

    deficit = max(0.0, fc - vwc)
    amount_mm = round(deficit * depth_m * 1000.0, 1)

    return {
        "irrigation_mm": amount_mm,
        "root_depth_m": round(depth_m, 2),
        "deficit_vwc": round(deficit, 3),
        "theta_fc": round(fc, 3),
        "formula_ar": "كمّيّة الريّ = (السعة الحقليّة − الرطوبة الحاليّة) × عمق الجذور",
        "note_ar": (
            f"لإعادة التربة للسعة الحقليّة في منطقة جذور بعمق {depth_m} م، "
            f"يلزم نحو {amount_mm} مم ماء."
            if amount_mm > 0
            else "التربة عند السعة الحقليّة أو فوقها — لا حاجة للريّ."
        ),
        "root_depth_source_ar": (
            "مُدخَل يدويّاً"
            if root_depth_m is not None
            else "جدول المحصول (FAO-56)"
            if (crop and (crop.lower() in _ROOT_DEPTH_M or crop in _ROOT_DEPTH_M))
            else "افتراضي محافظ (المحصول غير محدّد)"
        ),
    }


def irrigation_guidance(
    vwc: float,
    soil_type: str = "loam",
    crop: str | None = None,
    growth_stage: str | None = None,
    theta_fc: float | None = None,
    theta_wp: float | None = None,
    root_depth_m: float | None = None,
) -> dict:
    """إرشاد ريّ متكامل: RWC + سياق المحصول/المرحلة + كمّيّة الريّ (إن لزم)."""
    if (error := _input_error(vwc, soil_type, theta_fc, theta_wp, root_depth_m)) is not None:
        return {"ok": False, "error_ar": error}
    base = compute_rwc(vwc, soil_type, theta_fc, theta_wp)
    if not base.get("ok"):
        return base

    # تنبيه حسّاسيّة المرحلة (المستند يذكر أنّ مرحلة سحب الذكور في الذرة حرجة)
    stage_note_ar = None
    if growth_stage and base["decision"] in ("irrigate", "monitor"):
        sensitive = any(
            k in growth_stage
            for k in ["إزهار", "flower", "سحب", "tassel", "عقد", "fruit_set", "ذروة", "mid"]
        )
        if sensitive:
            stage_note_ar = (
                "⚠ المرحلة الحاليّة حرجة لاستهلاك الماء — تأخّر الريّ قد يخفض "
                "الإنتاج بشكل ملحوظ. أعطِ الريّ أولويّة."
            )

    base["crop_ar"] = crop
    base["growth_stage_ar"] = growth_stage
    base["stage_sensitivity_note_ar"] = stage_note_ar
    # كمّيّة الريّ (حين الحاجة) — معادلة حجميّة FAO-56
    if base["decision"] in ("irrigate", "monitor"):
        amt = irrigation_amount_mm(vwc, soil_type, crop, root_depth_m, theta_fc)
        base["irrigation_amount"] = amt
    base["method_ar"] = (
        "المنهجيّة: قراءة المستشعر (VWC) → المحتوى النسبي RWC → قرار الريّ. "
        "ننظر لما يمتصّه النبات لا لكمّ الماء الخام."
    )
    return base
