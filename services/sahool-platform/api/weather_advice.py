"""
api/weather_advice.py — منطق صرف (pure) لتوصية الريّ ومخاطر الأمراض من الطقس.

خارطة الطريق: Sprint 5a — الجدولة الذكيّة للريّ + مخاطر الأمراض على مستوى الحقل.

المبدأ:
  • منطق التهديف هنا **نقيّ** (لا شبكة، لا قاعدة) — يُختبَر offline.
  • نُعيد استخدام رياضيّات FAO-56 الموجودة (water_balance.kc_map_for_crop ← بطاقة
    المحصول + _effective_rain) بدل إعادة اختراعها — مصدر واحد للحقيقة لمعاملات Kc.
  • النواة (main.py) تجلب ET₀/الطقس من Open-Meteo (نفس مصدر /api/v1/weather)
    ثمّ تُمرّره لهذه الدوالّ. عند تعذّر الطقس ⇒ 503 صريح في الـendpoint.

⚠ معاملات Kc تقديريّة (FAO-56) — تحتاج معايرة محلّيّة يمنيّة. كلّ heuristic
موسوم بمرجعه. لا ثوابت مُختلقة.
"""

from __future__ import annotations

import json
from uuid import NAMESPACE_URL, uuid5

from core.crop_cards.loader import crop_diseases
from core.data_quality import measurement

# H5 — تصحيح ملوحة محافظ: نُعيد استخدام رياضيّات Maas-Hoffman من نواة FAO-56
# (مصدر واحد للحقيقة) وعتبة الملوحة المتوسّطة الموحّدة من core.thresholds.
# لا نُعيد كتابة الصيغة هنا، ولا نضيف غسيلاً (لا مصدر موثوق لـECw).
from core.engines.fao56 import salinity_stress_ks as _salinity_stress_ks
from core.season_phenology import resolve_crop_id
from core.thresholds import SALINITY_MODERATE_ECE as _SALINITY_MODERATE_ECE
from fastapi import HTTPException

from api.water_balance import (
    CROP_UNKNOWN_LIMITATION,
    _effective_rain,
    generic_kc_advisory_range,
    kc_map_for_crop,
)
from shared.agronomy.numeric_validation import (
    finite_number,
    validate_finite_result,
    validate_optional_numbers,
)
from shared.spray_window import confirmed_spray_window, single_spray_item


class _SaltToleranceShim:
    """غلاف خفيف يحمل سمتَي الملوحة اللتين تحتاجهما salinity_stress_ks فقط
    (salt_tolerance_ece, salt_slope_pct) — كي نُعيد استخدام دالّة النواة بلا
    إعادة كتابة معادلة Maas-Hoffman ولا بناء CropKcProfile كامل."""

    __slots__ = ("salt_tolerance_ece", "salt_slope_pct")

    def __init__(self, salt_tolerance_ece: float, salt_slope_pct: float) -> None:
        self.salt_tolerance_ece = float(salt_tolerance_ece)
        self.salt_slope_pct = float(salt_slope_pct)


# ميل Maas-Hoffman الافتراضيّ (% فقد غلّة لكلّ dS/m فوق العتبة) حين لا يُمرَّر ميل
# المحصول. 7.1 قيمة معتدلة (قمح، FAO-56 T23) — تُستخدم فقط كـfallback محافظ.
_DEFAULT_SALT_SLOPE_PCT = 7.1

# عتبات رطوبة التربة (% من السعة الحقليّة المتاحة) لضبط الإلحاح.
# المرجع: FAO-56 — الريّ يُستحسن قبل استنزاف الماء المتاح المسموح (MAD ~50٪).
_SOIL_CRITICAL_PCT = 30.0  # تحت هذا الحدّ: إجهاد مائيّ وشيك
_SOIL_COMFORTABLE_PCT = 60.0  # فوق هذا الحدّ: التربة رطبة، لا داعي للاستعجال

# ``irrigation_advice`` computes ETc − effective rain. That is a crop water-consumption
# estimate, not an irrigation schedule: FAO-56 Ch. 8 (eq. 85) schedules from a root-zone
# balance — depletion Dr against TAW and the allowable fraction p — and this function reads
# none of them. The payload says so by name; the depletion-triggered decision lives in
# ``irrigation_recommendation_policy.recommend_irrigation``.
QUANTITY_KIND_ETC_ESTIMATE = "etc_consumption_estimate"
ROOT_ZONE_SCHEDULE_MISSING_INPUTS = (
    "root_zone_depletion_mm",
    "total_available_water_mm",
    "depletion_fraction_p",
)


# ─── اكتمالُ المطر — سياسةٌ واحدة، لأنّ الغيابَ هنا يُنتِج أمرَ ريّ ───────
#
# **العطلُ مقيسٌ بالتنفيذ لا موصوفٌ:** مطرٌ غائبٌ يصل الحسابَ صفراً فيُعطي
# `recommended_mm=7.5` و`urgency=moderate` و«خلال ٢٤ ساعة» — **أمرَ ريٍّ صريحاً**؛
# وبالقراءة الحقيقيّة (١٢مم) يُعطي `0.0` و«لا حاجة للريّ». والانحيازُ في اتّجاهِ
# الإذن: غيابُ القياس يُنتِج ريّاً لا منعاً. وأسوأُ من الرقم أنّ `rationale_ar`
# **لا يذكر المطرَ بحرفٍ** عند الصفر، فيُقرأ «حُسِب ولا مطرَ يُخصَم» لا «لا نعلم».
#
# **ولمَ هنا لا في كلّ مسار:** الحكمُ كان مكتوباً في `field_workspace_weather.py`
# وحدَه (`_complete_precipitation_total`)، بينما `fields.py` و`main.py` تجمعان
# `sum(... or 0.0)` بلا حارس — أي **علاجٌ ضيّقٌ تحت فجوةٍ عريضة**. فاستُخرِج
# الحكمُ إلى `list[float | None]` مُجرَّدةٍ من الشكل: القاموسُ والكائنُ المُصنَّف
# يستخرج كلٌّ قراءاتِه ثمّ يسأل **نفسَ** السياسة. تعريفٌ واحد لا ثلاثة تتّفق اليوم.
#
# **و`0.0` الصريح يبقى رصداً** — «لا مطر» قياسٌ مشروع. الناقصُ وحدَه هو `None`
# أو فترةٌ غائبةٌ عن سلسلةٍ أقصر من المتوقَّع.
def complete_rain_total(
    readings: list[float | None], *, expected_count: int
) -> tuple[float | None, list[int]]:
    """مجموعُ مطرٍ **فقط** إذا رُصِدت كلُّ فترةٍ متوقَّعة، وإلّا تُسمّى الفترات الناقصة.

    تُعيد ``(total, missing_indices)``. وجودُ أيّ ناقصٍ ⇒ ``(None, [...])`` —
    فلا يُجمَع نصفُ سلسلةٍ ويُقدَّم مجموعاً كاملاً.
    """
    missing: list[int] = []
    values: list[float] = []
    for index in range(expected_count):
        value = measurement(readings[index], minimum=0) if index < len(readings) else None
        if value is None:
            missing.append(index)
        else:
            values.append(value)
    if missing:
        return None, missing
    total = measurement(sum(values), minimum=0)
    return (total, []) if total is not None else (None, list(range(expected_count)))


def precipitation_incomplete_detail(*, context: str, missing_intervals: list[int]) -> dict:
    """جسمُ الخطأ الفاشل مغلقاً — **بياناً لا استثناءً**، فتبقى هذه الوحدة نقيّة.

    كلُّ مسارٍ يلفّه بـ``HTTPException(503, detail=...)``؛ والشكلُ واحدٌ هنا كي لا
    يُبلَّغ العطلُ نفسُه برمزين مختلفين في مسارين.
    """
    return {
        "code": "WEATHER_PRECIPITATION_INCOMPLETE",
        "message_ar": "بيانات المطر غير مكتملة؛ لا يمكن إصدار تقدير زراعي آمن.",
        "context": context,
        "missing_intervals": missing_intervals,
    }


#: G8 — نافذةُ مطر الريّ تعريفٌ **واحد** تسأله كلُّ المسارات (مساحة العمل، التوصية الموحَّدة،
#: التنبيه، مركز التوصيات). ومراجعة #1329: ``days[0]`` هو ``precipitation_sum`` ليومٍ محلّيٍّ
#: **كامل** من التوقّع (``weather-service/open_meteo.fetch_forecast``، بلا ``past_days``) —
#: يضمّ مطرَ ما تبقّى من اليوم الذي **لم يهطل بعد**. خصمُه «أخيراً» يُسقط الريَّ إلى صفر
#: وتربةٌ طازجةُ القراءة حرجة. ولا فصلَ بين المنقضي والمتبقّي في هذه الحمولة، فالفشلُ مغلق:
#: ``recent = 0.0`` موسوماً ``RAIN_RECENT_NOT_OBSERVED`` (لم يُرصَد ⇒ لم يُخصَم — لا «لا مطر»)،
#: ومطرُ اليوم كلُّه يبقى في نافذة التوقّع (يؤجّل غيرَ الحرِج ولا يُنقِص الكمّيّة). ولا
#: ``current.precipitation_mm`` (آخرُ ربع ساعة) ولا ``_historical_rain_3d_mm`` (ERA5 متأخّر).
RAIN_RECENT_NOT_OBSERVED = "not_observed_not_deducted"


def irrigation_rain_window(
    daily_precipitation_mm: list[float | None],
) -> tuple[float, float | None, list[int]]:
    """``(recent_mm, forecast_mm, missing_intervals)`` من مطر الأيّام اليوميّ للتوقّع.

    ``recent_mm`` دائماً ``0.0`` (المصدر ``RAIN_RECENT_NOT_OBSERVED``): لا مطرَ مرصوداً في
    توقّعٍ يوميّ. ``forecast_mm`` مجموعُ اليوم (ما تبقّى منه لا يُفصَل) واليومين التاليين.
    الفهارسُ نفسُ مخطّط ``precipitation_incomplete_detail``: ``0`` اليوم و``1``/``2``
    التاليان. والغيابُ ``None`` مُسمّى — **لا صفر** (سياسة ``complete_rain_total``).
    """
    forecast, missing = complete_rain_total(list(daily_precipitation_mm[:3]), expected_count=3)
    return 0.0, forecast, missing


def resolve_kc(crop: str | None, stage: str) -> tuple[float, bool, str]:
    """يُرجع (kc, crop_known, kc_source_ar) لمحصول/مرحلة.

    يُعيد استخدام ``kc_map_for_crop`` (بطاقة المحصول، FAO-56). عند غياب المحصول/المرحلة
    يستخدم المنحنى العامّ القانونيّ ويوسمه بصدق (تقدير يحتاج معايرة).
    """
    key = (crop or "").strip().lower()
    kc_map, crop_known = kc_map_for_crop(key)
    kc = kc_map.get(stage, kc_map.get("mid", 1.0))
    if crop_known:
        source = f"محصول مُعرّف ({key}) — FAO-56"
    else:
        source = "منحنى Kc عامّ (المحصول غير مُعرّف) — تقدير، عايِر ميدانيّاً"
    return float(kc), crop_known, source


def irrigation_advice(
    et0_mm: float,
    crop: str | None,
    stage: str = "mid",
    rain_recent_mm: float = 0.0,
    forecast_rain_mm: float = 0.0,
    soil_moisture_pct: float | None = None,
    kc_override: float | None = None,
    soil_ece: float | None = None,
    crop_salt_tolerance_ece: float | None = None,
    salt_slope_pct: float | None = None,
    soil_moisture_unit_kind: str = "undeclared",
) -> dict:
    """توصية ريّ بنمط FAO-56 — دالّة نقيّة (تُختبَر offline).

    الحساب:
      ETc = ET₀ × Kc  (الاحتياج المائي للمحصول)
      الاحتياج الصافي (recommended_mm) = ETc − المطر الفعّال الأخير فقط.
      المطر المتوقّع (forecast_rain_mm) لا يدخل في الكمّيّة — يُستخدم فقط لخفض
      الإلحاح/تأخير الريّ (لتفادي خصم مطر قد لا يهطل). رطوبة التربة تضبط الإلحاح.

    مصدر Kc:
      افتراضيّاً يُشتقّ Kc من (المحصول، المرحلة) عبر resolve_kc (جدول FAO-56
      الخشِن على مستوى المرحلة). عند تمرير kc_override نُفضّله ونستخدمه مباشرةً
      بوصفه معامل المحصول — وهو Kc الدقيق المحسوب من فينولوجيا المحصول حسب العمر
      (FAO-56 phenology-stage، عبر النواة: season_phenology.stage_kc). في هذه
      الحالة يدخل الـoverride في كلّ ما يليه (ETc = ET₀ × Kc، recommended_mm…).
      حين يكون kc_override = None يبقى السلوك مطابقاً تماماً للمسار القديم.

    Args:
        et0_mm: التبخّر-نتح المرجعي اليومي (mm) — من Open-Meteo (FAO-56).
        crop: المحصول (lowercase). None/غير مُعرّف ⇒ منحنى Kc عامّ.
        stage: مرحلة النموّ initial|development|mid|late.
        rain_recent_mm: مطر فعليّ في النافذة الأخيرة (mm).
        forecast_rain_mm: مطر متوقّع خلال ٤٨ ساعة القادمة (mm) — يؤخّر الريّ.
        soil_moisture_pct: رطوبة التربة المتاحة % (اختياري) — يضبط الإلحاح.
        kc_override: معامل المحصول Kc الدقيق من الفينولوجيا (FAO-56 حسب العمر).
            عند تمريره يُستخدم بدل اشتقاق (المحصول، المرحلة). None ⇒ المسار القديم.
        soil_ece: ملوحة التربة المُتحقَّقة ECe (dS/m). None ⇒ لا تصحيح ملوحة.
        crop_salt_tolerance_ece: عتبة تحمّل المحصول للملوحة ECe (dS/m، FAO-56 T23).
            None ⇒ تحمّل المحصول مجهول ⇒ لا تصحيح ملوحة (محافظ، لا نخمّن عتبة).
        salt_slope_pct: ميل Maas-Hoffman (% فقد لكلّ dS/m فوق العتبة). None ⇒
            افتراضيّ محافظ 7.1٪. يُستخدم فقط حين يُطبَّق التصحيح.

    تصحيح الملوحة (H5 — محافظ، بلا غسيل):
        يُطبَّق Ks = salinity_stress_ks(Maas-Hoffman) على ETc (وبالتالي الاحتياج
        الصافي) **فقط** حين تتوفّر ملوحة تربة مُتحقَّقة ≥ العتبة المتوسّطة
        (SALINITY_MODERATE_ECE) **و** عتبة تحمّل المحصول معلومة. الملوحة تخفض
        امتصاص النبات للماء ⇒ احتياج صافٍ أقل (يخدم توفير الماء). لا يُضاف عمق
        غسيل (لا مصدر موثوق لـECw). إن غابت أيّ شرط ⇒ السلوك مطابق تماماً للقديم
        (salinity_ks = 1.0).

    المحصول المجهول (بلا بطاقة ولا ``kc_override``):
        ``recommended_mm=None`` و``advisory_range_mm={"low","high"}`` (Kc عامّ ±
        ``GENERIC_KC_UNCERTAINTY``) و``limitations=["crop_unknown_generic_kc"]`` — نطاقٌ
        استشاريّ لا عمقٌ قابلٌ للتنفيذ. المحصول المعروف: ``advisory_range_mm=None``.

    Returns:
        {recommended_mm, urgency, timing_ar, et0, kc, kc_used, kc_source,
         salinity_ks, rationale_ar, forecast_hold, crop_known, advisory_range_mm,
         limitations, quantity_kind, root_zone_balance_backed,
         irrigation_schedule_missing_inputs}
        quantity_kind: دائماً ``etc_consumption_estimate`` — ``recommended_mm`` هنا
        ETc − المطر الفعّال (تقديرُ استهلاك)، لا عمقُ ريٍّ مجدوَل؛
        ``root_zone_balance_backed=False`` و``irrigation_schedule_missing_inputs`` تسمّي
        ما ينقص جدولةَ FAO-56 (ميزان منطقة الجذور).
        urgency ∈ {none, low, moderate, high}
        kc_used: قيمة Kc المستخدمة فعليّاً في الحساب.
        kc_source: مصدرها — "phenology_fao56" عند تمرير kc_override، وإلّا الوسم
        المعتمِد على المرحلة من resolve_kc.
        salinity_ks: معامل إجهاد الملوحة المُطبَّق (0..1). 1.0 ⇒ لا تصحيح (صريح
        ومُتتبَّع، غير مخفيّ).
    """
    et0 = max(0.0, finite_number(et0_mm, "et0_mm"))
    rain_recent_mm = finite_number(rain_recent_mm, "rain_recent_mm")
    forecast_rain_mm = finite_number(forecast_rain_mm, "forecast_rain_mm")
    validate_optional_numbers(
        soil_moisture_pct=soil_moisture_pct,
        kc_override=kc_override,
        soil_ece=soil_ece,
        crop_salt_tolerance_ece=crop_salt_tolerance_ece,
        salt_slope_pct=salt_slope_pct,
    )
    kc, crop_known, kc_source = resolve_kc(crop, stage)
    if kc_override is not None:
        kc = float(kc_override)
        kc_source = "phenology_fao56"
        # Kc صريح (منحنى البطاقة الطوريّ أو قيمة مُمرَّرة) لم يعد المنحنى العامّ.
        crop_known = True
    etc = finite_number(et0 * kc, "etc_mm")

    reasons: list[str] = [
        f"ETc = ET₀ ({et0:.1f} مم) × Kc ({kc:.2f}) = {etc:.1f} مم؛ {kc_source}.",
    ]

    # ── تصحيح ملوحة محافظ (H5، Maas-Hoffman) — بلا غسيل ──
    # يُطبَّق فقط حين: ملوحة تربة مُتحقَّقة موجودة ≥ العتبة المتوسّطة، وعتبة تحمّل
    # المحصول معلومة. غير ذلك ⇒ Ks = 1.0 (السلوك القديم تماماً، صريح في الـpayload).
    salinity_ks = 1.0
    if (
        soil_ece is not None
        and crop_salt_tolerance_ece is not None
        and float(soil_ece) >= _SALINITY_MODERATE_ECE
    ):
        slope = _DEFAULT_SALT_SLOPE_PCT if salt_slope_pct is None else float(salt_slope_pct)
        shim = _SaltToleranceShim(crop_salt_tolerance_ece, slope)
        # نُعيد استخدام دالّة النواة (مصدر واحد لرياضيّات Maas-Hoffman) ثمّ نُثبّت
        # النتيجة في [0,1] دفاعيّاً (الدالّة تُرجِع ≥0؛ نقصّ السقف احترازاً).
        salinity_ks = max(0.0, min(1.0, _salinity_stress_ks(shim, float(soil_ece))))
        if salinity_ks < 1.0:
            # Ks describes the stressed crop's ACTUAL ET (for the balance), not the water to
            # apply: cutting irrigation on a saline field concentrates salt further. The need
            # stays on the unstressed ETc; leaching is added only where it is gated.
            reasons.append(
                f"إجهاد ملوحة: ECe التربة {float(soil_ece):.1f} dS/m يتجاوز عتبة "
                f"المحصول {float(crop_salt_tolerance_ece):.1f} dS/m ⇒ Ks={salinity_ks:.2f} "
                f"(ETc الفعليّ ≈ {etc * salinity_ks:.1f} مم). لا يُخفَّض ماء الريّ بسببه: "
                "الريّ الأقلّ يركّز الأملاح."
            )

    # المطر الفعّال من المطر الأخير (USDA-SCS مبسّط، مُعاد استخدامه).
    eff_rain = _effective_rain(max(0.0, rain_recent_mm))
    net = max(0.0, etc - eff_rain)

    if eff_rain > 0:
        reasons.append(f"المطر الفعّال الأخير {eff_rain:.1f} مم خُصِم من الاحتياج.")

    # تحديد الإلحاح: يبدأ من حجم الاحتياج الصافي، ثمّ يُعدَّل بالتربة والمطر القادم.
    if net <= 0:
        urgency = "none"
    elif net < 4:
        urgency = "low"
    elif net < 8:
        urgency = "moderate"
    else:
        urgency = "high"

    recommended_mm = round(net, 1)

    # رطوبة التربة (إن توفّرت): التربة الرطبة تخفّض الإلحاح، والجافّة ترفعه.
    # SOIL-MOISTURE-UNIT-IDENTITY-01: العتبتان (٣٠٪/٦٠٪) نسبةُ **ماءٍ متاح**. قراءةٌ
    # حجميّة (VWC) لا تُقارَن بهما بلا معايرة θFC/θWP فلا تُستعمل. ووحدةٌ غيرُ مُعلَنة
    # كانت «تُفسَّر ماءً متاحاً (افتراضٌ موروث)» فترفع `%` عاريةٌ الإلحاحَ إلى high؛
    # والسياسةُ المشتركة (SOIL-MOISTURE-ELIGIBILITY-01) تجعلها استشاريّةً لا تحكم.
    if soil_moisture_pct is not None and soil_moisture_unit_kind == "vwc_pct":
        reasons.append(
            "قراءة رطوبة التربة حجميّة (VWC) بلا معايرة إلى ماءٍ متاح — لم تُستعمل في الإلحاح."
        )
    elif soil_moisture_pct is not None and soil_moisture_unit_kind != "available_pct":
        reasons.append(
            "وحدة قراءة رطوبة التربة غير مُعلَنة ماءً متاحاً — استشاريّة، لم تُستعمل في الإلحاح."
        )
    elif soil_moisture_pct is not None:
        sm = float(soil_moisture_pct)
        if sm >= _SOIL_COMFORTABLE_PCT and urgency in {"low", "moderate"}:
            urgency = "low" if urgency == "moderate" else "none"
            reasons.append(
                f"رطوبة التربة مريحة ({sm:.0f}٪ ≥ {_SOIL_COMFORTABLE_PCT:.0f}٪) — يُمكن تأجيل الريّ."
            )
        elif sm < _SOIL_CRITICAL_PCT and net > 0:
            urgency = "high"
            reasons.append(
                f"رطوبة التربة حرجة ({sm:.0f}٪ < {_SOIL_CRITICAL_PCT:.0f}٪) — "
                "إجهاد مائيّ وشيك، رُيّ عاجلاً."
            )

    # المطر المتوقّع قريباً: يؤجّل الريّ إن كان يغطّي جزءاً معتبراً من الاحتياج.
    #
    # **و`forecast_hold` استخراجٌ لهذا الحكم عينِه، لا حكمٌ ثانٍ.** الشرطُ والعتبةُ
    # كما هما منذ كُتِبا؛ المتغيّرُ الوحيد أنّ نتيجتَهما صارت **حقلاً** بدل أن تعيش في
    # `urgency` و`reasons` وحدَهما. وسببُ الاستخراج أنّ مستهلكاً أعلى (قرارُ الإطلاق
    # من الاستنزاف) كان يبتلع الإلحاضَ المخفوض فيختفي التأجيلُ بلا أثر.
    forecast_hold = forecast_rain_mm >= 5 and net > 0 and urgency != "high"
    if forecast_hold:
        urgency = "low"
        reasons.append(f"مطر متوقّع ({forecast_rain_mm:.0f} مم خلال ٤٨ ساعة) — انتظِر قبل الريّ.")

    timing_map = {
        "none": "لا حاجة للريّ الآن",
        "low": "خلال الأيّام ٢-٣ القادمة",
        "moderate": "خلال ٢٤ ساعة",
        "high": "اليوم — لا تؤخّر",
    }
    timing_ar = timing_map[urgency]

    # المحصول المجهول (Kc عامّ، لا override): الوسمُ كان يُهمَل فيخرج عمقٌ مفرد قابلٌ
    # للتنفيذ من Kc لا يخصّ المحصول. الآن نطاقٌ استشاريّ + ``recommended_mm=None`` + قيدٌ
    # مُسمّى؛ الإلحاح/التوقيت يبقيان (تحكمهما التربة والمطر أيضاً) لكن بلا كمّيّة.
    advisory_range_mm: dict | None = None
    limitations: list[str] = []
    out_mm: float | None
    if not crop_known:
        # Ks does not cut the need (see above): the range stays on the unstressed ETc.
        low, high = generic_kc_advisory_range(et0, kc, eff_rain)
        advisory_range_mm = {"low": low, "high": high}
        limitations = [CROP_UNKNOWN_LIMITATION]
        out_mm = None
        if high <= 0:
            rationale_ar = (
                "لا حاجة للريّ — المطر يغطّي حتّى الطرف الأعلى من الاحتياج التقديريّ. "
                + " ".join(reasons)
            )
        else:
            rationale_ar = (
                f"المحصول غير مُعرّف — نطاقٌ تقديريّ للاحتياج {low:.1f}–{high:.1f} مم بمنحنى "
                "Kc عامّ، لا عمقَ ريٍّ للتنفيذ. حدّد المحصول أو قِس رطوبة التربة قبل الريّ. "
                + " ".join(reasons)
            )
    elif recommended_mm <= 0:
        rationale_ar = "لا حاجة للريّ — المطر يغطّي الاحتياج. " + " ".join(reasons)
        out_mm = 0.0
    else:
        rationale_ar = f"الاحتياج الصافي {recommended_mm:.1f} مم. " + " ".join(reasons)
        out_mm = recommended_mm

    result = {
        "recommended_mm": out_mm,
        "urgency": urgency,
        "timing_ar": timing_ar,
        "et0": round(et0, 2),
        "kc": round(kc, 2),
        "kc_used": round(kc, 2),
        "kc_source": kc_source,
        "salinity_ks": round(salinity_ks, 3),
        "rationale_ar": rationale_ar,
        "forecast_hold": forecast_hold,
        "crop_known": crop_known,
        "advisory_range_mm": advisory_range_mm,
        "limitations": limitations,
        "quantity_kind": QUANTITY_KIND_ETC_ESTIMATE,
        "root_zone_balance_backed": False,
        "irrigation_schedule_missing_inputs": list(ROOT_ZONE_SCHEDULE_MISSING_INPUTS),
    }
    validate_finite_result(result)
    return result


# ─── مخاطر الأمراض الفطريّة (agro-met) ────────────────────────────
# المرجع: مبادئ علم الأوبئة النباتيّة (Agrios, Plant Pathology) — معظم الفطريّات
# تحتاج رطوبة ورقيّة طويلة (رطوبة نسبيّة عالية + ندى) وحرارة معتدلة للإنبات.
# هذه heuristics مبسّطة موسومة بمصدرها — ليست نموذجاً تنبّؤيّاً مُعايَراً.
_HUMID_THRESHOLD = 80.0  # رطوبة نسبيّة عالية تُطيل بلل الورقة
_MILD_TEMP_LOW = 15.0  # نطاق حرارة مثاليّ لإنبات أبواغ كثير من الفطريّات
_MILD_TEMP_HIGH = 28.0
_WET_RAIN_3D = 10.0  # مطر تراكميّ ٣ أيّام يُبقي المظلّة رطبة


def disease_risk(
    temp_c: float,
    humidity_pct: float,
    rain_mm_3d: float = 0.0,
    crop: str | None = None,
) -> dict:
    """تقييم بسيط لمخاطر الأمراض الفطريّة من نوافذ الرطوبة/الحرارة/المطر.

    منطق نقيّ (يُختبَر offline). الحساب يجمع عوامل البيئة المُهيّئة للفطريّات:
      • رطوبة نسبيّة عالية (≥ ٨٠٪) → بلل ورقيّ مُطوَّل.
      • حرارة معتدلة (١٥-٢٨°م) → مثاليّة لإنبات الأبواغ.
      • مطر تراكميّ ٣ أيّام (≥ ١٠ مم) → رطوبة مظلّة مستمرّة.
    كلّ عامل متحقّق يرفع الدرجة. الحرارة العالية جدّاً (> ٣٥°م) تكبح الفطريّات.

    الأسماء عائليّة: تُقرأ من كتلة ``diseases`` في بطاقة المحصول (``crop``) وتُرشَّح
    بنمط الطقس النشط. محصولٌ مجهول أو بلا قائمة ⇒ ``diseases_ar=[]`` و
    ``host_specific=False`` و``limitations=["no_host_disease_list"]``. النصيحة فحصٌ
    ميدانيّ لا رشّ (``spray_recommended`` دائماً ``False``): الطقس لا يؤكّد مُمرِضاً.

    Returns:
        {risk_level, diseases_ar:[...], advice_ar, crop_id, host_specific,
         spray_recommended, limitations}
        risk_level ∈ {low, moderate, high}
    """
    t = float(temp_c)
    rh = float(humidity_pct)
    rain = max(0.0, float(rain_mm_3d))

    score = 0
    factors: list[str] = []

    humid = rh >= _HUMID_THRESHOLD
    mild = _MILD_TEMP_LOW <= t <= _MILD_TEMP_HIGH
    wet = rain >= _WET_RAIN_3D

    if humid:
        score += 1
        factors.append(f"رطوبة نسبيّة عالية ({rh:.0f}٪)")
    if mild:
        score += 1
        factors.append(f"حرارة معتدلة ({t:.0f}°م)")
    if wet:
        score += 1
        factors.append(f"مطر تراكميّ ({rain:.0f} مم/٣ أيّام)")

    # الحرارة العالية جدّاً تكبح أغلب الفطريّات (تجفيف + توقّف الإنبات).
    if t > 35:
        score = max(0, score - 1)
        factors.append("حرارة عالية (> ٣٥°م) تكبح الفطريّات")

    if score >= 3:
        risk_level = "high"
    elif score == 2:
        risk_level = "moderate"
    else:
        risk_level = "low"

    # أمراض محتملة وفق البيئة (موسومة كاحتمال لا تشخيص) — **عائليّةٌ فقط**.
    # كان الاسمُ يُختار من الطقس وحده ويُتجاهَل ``crop``: «اللفحة المتأخّرة» لنخلةٍ أو
    # قمح. الآن تُقرأ أمراض العائل من بطاقة المحصول (``diseases``، كلٌّ بنمط طقسه
    # المُهيِّئ)، ولا يُسمّى مرضٌ لا تُعلنه البطاقة. محصولٌ بلا قائمة ⇒ خطرٌ فطريٌّ عامّ
    # مدفوعٌ بالطقس بلا اسم.
    active_patterns = {
        "humid_mild": humid and mild,
        "humid_wet": humid and wet,
        "humid_warm_dry": rh >= 70 and not wet and 20 <= t <= 30,
    }
    crop_id = resolve_crop_id(crop)
    host_diseases = crop_diseases(crop_id)
    host_specific = host_diseases is not None
    diseases_ar: list[str] = []
    if host_diseases:
        diseases_ar = [
            f"{d['name_ar']} — {d['name_en']}"
            for d in host_diseases
            if active_patterns.get(d["favoured_by"])
        ]
    # إزالة التكرار مع الحفاظ على الترتيب.
    diseases_ar = list(dict.fromkeys(diseases_ar))
    limitations: list[str] = [] if host_specific else ["no_host_disease_list"]

    # **لا رشَّ من الطقس وحده.** الطقس يُهيِّئ ولا يُشخِّص؛ قرارُ المكافحة يلزمه تأكيدُ
    # المُمرِض في الحقل (أعراض/مختبر). فالنصيحة فحصٌ ووقايةٌ زراعيّة لا مبيد.
    generic_note = (
        "" if host_specific else " (لا قائمة أمراض موثّقة لهذا المحصول — خطرٌ فطريٌّ عامّ مدفوعٌ بالطقس.)"
    )
    confirm_ar = "لا ترشّ قبل تأكيد المُمرِض ميدانيّاً أو مخبريّاً."
    if risk_level == "high":
        advice_ar = (
            "خطر مرتفع: "
            + "، ".join(factors)
            + ". افحص الحقل الآن بحثاً عن أعراض الإصابة، وحسّن التهوية، "
            "وتجنّب الريّ المسائيّ الذي يُطيل بلل الورقة. " + confirm_ar + generic_note
        )
    elif risk_level == "moderate":
        advice_ar = (
            "خطر متوسّط: "
            + "، ".join(factors)
            + ". راقب الحقل عن كثب وافحص الحقل إن ساءت الظروف. "
            + confirm_ar
            + generic_note
        )
    else:
        advice_ar = "خطر منخفض حاليّاً — الظروف الجوّيّة غير مُهيّئة لتفشٍّ فطريّ. تابع المراقبة الدوريّة."

    return {
        "risk_level": risk_level,
        "diseases_ar": diseases_ar,
        "advice_ar": advice_ar,
        "crop_id": crop_id,
        "host_specific": host_specific,
        "spray_recommended": False,
        "limitations": limitations,
    }


# Moved from api/routers/weather.py (router size ratchet, wave 3 #1587); the router imports them.


def _weather_runtime_smoke_plan() -> dict:
    """Operator-oriented smoke plan for Docker/Compose/Kubernetes verification.

    This is a contract artifact, not an external probe: it gives deterministic
    commands/endpoints that can be executed after `docker compose up` or after a
    deployment. It intentionally avoids touching Open-Meteo or the database.
    """
    base = "/api/v1/weather"
    return {
        "status": "ok",
        "service": "weather-engine",
        "purpose": "post-deploy smoke verification for MapHub weather runtime",
        "no_external_io": True,
        "service_token_env": "SAHOOL_AGENT_TOKEN",
        "service_token_header": "X-Agent-Token",
        "optional_external_refusal_is_provider_success": False,
        "critical_endpoints": [
            {
                "method": "GET",
                "path": f"{base}/readyz",
                "expected": [200],
                "required_status": "ready",
                "why": "readiness gate; degraded/503 fails acceptance, including an intentionally open breaker",
            },
            {
                "method": "GET",
                "path": f"{base}/self-test",
                "expected": [200],
                "why": "local engine self-checks",
            },
            {
                "method": "GET",
                "path": f"{base}/runtime-contract",
                "expected": [200],
                "requires_service_token": True,
                "why": "UI/API route contract",
            },
            {
                "method": "GET",
                "path": f"{base}/env-doctor",
                "expected": [200],
                "requires_service_token": True,
                "why": "configuration guardrails",
            },
            {
                "method": "GET",
                "path": f"{base}/runtime-smoke-plan",
                "expected": [200],
                "why": "operator smoke contract",
            },
            {
                "method": "GET",
                "path": f"{base}/layers",
                "expected": [200],
                "why": "frontend weather manifest",
            },
            {
                "method": "GET",
                "path": f"{base}/tile-cache/stats",
                "expected": [200],
                "why": "weather-service cache accounting: entries (nullable for Redis) and local_entries",
            },
            {
                "method": "GET",
                "path": f"{base}/observability",
                "expected": [200],
                "why": "platform-local counters and cache diagnostics",
            },
            {
                "method": "GET",
                "path": f"{base}/metrics.prom",
                "expected": [200],
                "requires_service_token": True,
                "why": "Prometheus scrape",
            },
        ],
        "sample_runtime_endpoints": [
            {
                "method": "GET",
                "path": f"{base}/tile-data/8/155/108?layer=temperature&time=now&model=best_match&interpolation=grid",
                "expected": [200, 429, 502],
                "why": "real tile path; 429/502 is an allowed operational refusal, not provider success",
            },
            {
                "method": "GET",
                "path": f"{base}/operation-plan?lat=15.37&lon=44.19&operations=spraying,irrigation&hours=0,3,6&model=best_match",
                "expected": [200, 429, 502],
                "why": "decision path; 429/502 is an allowed operational refusal, not provider success",
            },
        ],
        "frontend_smoke": {
            "route": "/fields/map-center?field_id=00000000-0000-4000-8000-000000000001&index=ndvi&source=my-fields&weather=1",
            "expected_ui_contract": [
                "weather overlay module loads",
                "weather tiles request interpolation=grid",
                "probe popup fetches action recommendation",
                "task and recommendation buttons are present in popup markup",
            ],
        },
        "commands": [
            "python3 scripts/weather_runtime_smoke.py --base-url http://localhost:8000",
            "cd frontend && npm run typecheck && npm run build",
            "cd frontend && npm test -- src/components/maphub/weather/WeatherEngine.static.test.ts",
            "cd frontend && npm run e2e:weather-smoke -- --project=chromium",
        ],
    }


async def _refuse_point_outside_field(conn, user, field_id: str, lat: float, lon: float) -> None:
    """The clicked point must lie in the tenant's stored field geometry (PostGIS ``ST_Covers``).

    The map sends the point from the click and the field from the selection; nothing tied
    them. Unknown field ⇒ 404; no stored geometry ⇒ 422 (cannot be verified); outside ⇒ 422.
    """
    row = await conn.fetchrow(
        """SELECT geom IS NOT NULL AS has_geometry,
                  ST_Covers(geom, ST_SetSRID(ST_MakePoint($3, $4), 4326)) AS covers
             FROM fields
            WHERE field_id = $1 AND tenant_id = $2::uuid""",
        field_id,
        str(user.tenant_id),
        float(lon),
        float(lat),
    )
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={"reason_code": "field_not_found", "message_ar": "الحقل غير موجود."},
        )
    if not row["has_geometry"]:
        raise HTTPException(
            status_code=422,
            detail={
                "reason_code": "field_geometry_missing",
                "message_ar": "لا توجد حدود محفوظة لهذا الحقل؛ لا يمكن التحقّق من النقطة.",
            },
        )
    if row["covers"] is not True:
        raise HTTPException(
            status_code=422,
            detail={
                "reason_code": "point_outside_field",
                "message_ar": "النقطة المختارة خارج حدود الحقل؛ لا يُحفَظ شيء.",
                "field_id": field_id,
                "lat": lat,
                "lon": lon,
            },
        )


async def task_exists_under(conn, user, key: str) -> bool:
    """Whether the task of request ``key`` exists, one request per key at a time.

    The first one keeps the lock until its transaction ends, so equal requests that arrive
    together find its task instead of each recording a decision of its own. They wait for it a
    short time (``take_lock``: 503, nothing written), and give the lock back as soon as they see
    the task: a replay creates nothing, so the replays need not queue behind one another.
    """
    from api.idempotency import take_lock
    from api.routers.tasks import stored_owner_task

    turn = conn.transaction()  # a savepoint: rolling it back releases the lock taken in it
    await turn.start()
    await take_lock(
        conn,
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"weather-task:{user.tenant_id}:{key}",
    )
    exists = await stored_owner_task(conn, user.tenant_id, key) is not None
    await (turn.rollback() if exists else turn.commit())
    return exists


def weather_task_decision_id(user, record: dict, key: str) -> str:
    """The id of ``record`` for request ``key``: another forecast or user is another decision."""
    content = [str(user.tenant_id), key, str(user.user_id), record]
    raw = json.dumps(content, sort_keys=True, ensure_ascii=False, default=str)
    return f"weather-{uuid5(NAMESPACE_URL, raw).hex}"  # the column is VARCHAR(40)


async def decision_of_stored_task(conn, user, record: dict, decision_id: str | None) -> str | None:
    """The decision of a task that already existed (its owner names it); ``record["why_ar"]``
    becomes that decision's reason.

    None when the owner names none, or the platform holds no such record (the owner's answer was
    lost and the platform's row was rolled back). With decision-service as the record's owner the
    id comes without its reason, which the platform does not hold.
    """
    from api.decision_sor_mode import get_platform_decision_sor_mode
    from api.routers.decision_record import stored_decision

    record["why_ar"] = None
    if decision_id is None or get_platform_decision_sor_mode().strict_decision_service_required:
        return decision_id
    row = await stored_decision(conn, decision_id)
    if row is None:
        return None
    value = row["decision_value"]  # text, unless the connection decodes jsonb
    record["why_ar"] = (json.loads(value) if isinstance(value, str) else value).get("why_ar")
    return decision_id


def _operation_plan_save_refusal(
    plan_item: dict | None, *, plan: dict | None = None
) -> dict | None:
    """Why a plan item may not be saved as a task or recommendation; None when it may.

    Both handlers supply the complete plan to check the selected spraying interval against
    its source frames. Standalone summary callers can check recommendation and safety flags.
    """
    if not isinstance(plan_item, dict) or not plan_item:
        return {
            "reason_code": "no_recommended_weather_window",
            "message_ar": "لا توجد نافذة طقس موصى بها لهذه العملية؛ لا يُحفَظ شيء.",
            "operation": None,
            "recommended": False,
            "safe": None,
        }
    best = plan_item.get("best")
    decision = best.get("operation") if isinstance(best, dict) else None
    if not isinstance(decision, dict):
        decision = {}
    facts = {
        "operation": plan_item.get("operation"),
        "suitability": decision.get("suitability"),
        "recommended": plan_item.get("recommended") is True,
        "safe": decision.get("safe") is True,
    }
    if not facts["recommended"]:
        return {
            "reason_code": "weather_window_not_recommended",
            "message_ar": "نافذة الطقس غير موصى بها؛ لا تُحفَظ كمهمّة ولا كتوصية.",
            **facts,
        }
    operation = facts["operation"]
    if (
        not isinstance(operation, str)
        or not operation.strip()
        or decision.get("operation", operation) != operation
    ):
        facts["safe"] = False
    elif operation == "spraying" and (plan is not None or plan_item.get("frames")):
        # The provider serializes separate copies. Equality alone treats True as 1.
        source = single_spray_item(plan) if plan is not None else plan_item
        facts["safe"] = (
            facts["safe"]
            and source is not None
            and source == plan_item
            and source.get("recommended") is True
            and confirmed_spray_window(source.get("frames"), source.get("best"))
            and confirmed_spray_window(plan_item.get("frames"), best)
        )
    if not facts["safe"]:
        return {
            "reason_code": "weather_window_not_safe",
            "message_ar": "نافذة الطقس غير آمنة أو لم تُثبَت سلامتها؛ لا تُحفَظ.",
            **facts,
        }
    return None
