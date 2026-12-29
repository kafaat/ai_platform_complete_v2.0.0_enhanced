"""
api/water_balance.py — توصية ميزان الماء (ET0 + المطر)

خارطة الطريق: المرحلة ٢، البند ١٢. الأعلى صلة بأزمة المياه اليمنيّة
(الزراعة تستهلك ٩٠٪ من سحب المياه؛ القات ٣٠٪).

يحسب الاحتياج المائي:
  ET0 (التبخّر-نتح المرجعي) → ETc = ET0 × Kc (معامل المحصول حسب المرحلة)
  → الاحتياج الصافي = ETc − المطر الفعّال → عمق/فترة الريّ الموصى بها.

طريقتان:
  • FAO-56 Penman-Monteith (الأدقّ) — يحتاج إشعاع/رطوبة/رياح
  • Hargreaves-Samani (احتياطي) — حرارة فقط (مهمّ: المحطّات اليمنيّة قليلة)

المبدأ: "human-in-the-loop" — توصية لا ريّ آلي مغلق (رفضناه سابقاً).

⚠ معاملات Kc تقديريّة من FAO-56 (مرجع علمي) تُقرأ من بطاقة المحصول (المصدر الوحيد)،
لكن يجب معايرتها محلّيّاً. موسومة بمصدرها. الحساب الفيزيائي (Penman-Monteith) معادلة معياريّة لا ثابت مُختلق.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# WS-C.1b Zero-Legacy: لا نواة ET0 محلّيّة هنا. ET0 يُحقَن من **منتج محرّك الطقس**
# (get_et0_product) عبر المُوجِّهات async — المحرّك مصدر ET0 الوحيد للمنصّة.
# مصدر الحقيقة الوحيد لصيغ الملوحة (H5): Ks (Eq.81) + احتياج الغسيل (Eq.82).
# لا نُعيد كتابة الصيغة هنا — نفوّض إلى المحرّك مباشرةً (لا تكرار).
from core.engines.fao56 import (
    leaching_requirement as _fao56_leaching_requirement,
)
from core.engines.fao56 import (
    salinity_stress_ks as _fao56_salinity_stress_ks,
)
from core.season_phenology import (
    GENERIC_STAGE_KC,
    crop_kc_profile,
    resolve_crop_id,
    stage_kc_map,
)

from shared.agronomy.crop_salinity import LEACHING_CHECKS_AR


def kc_map_for_crop(crop: str | None) -> tuple[dict[str, float], bool]:
    """Kc لكلّ مرحلة (initial/development/mid/late) لمحصول ⇒ (الخريطة، هل المحصول مُعرّف).

    PARALLEL-TAW-AND-KC-TABLES-DISAGREE-01: لا جدول Kc هنا. كان ``KC_BY_CROP_STAGE`` نسخةً
    موازية لبطاقات المحاصيل تخالفها (Kc الابتدائيّ للذرة 0.40 مقابل 0.30 في البطاقة)،
    فأعطى مستهلكون مختلفون ETc مختلفاً للحقل نفسه. بقرار المالك (2026-10-15): بطاقة
    المحصول (``core/crop_cards``) عبر ``season_phenology.stage_kc_map`` هي المصدر الوحيد.
    المحصول بلا بطاقة ⇒ ``GENERIC_STAGE_KC`` موسوماً ``False`` (تقدير عامّ، لا يُنسَب له).
    """
    kc_map = stage_kc_map(resolve_crop_id(crop))
    if kc_map is None:
        return dict(GENERIC_STAGE_KC), False
    return kc_map, True


# ─── المحصول المجهول: نطاقٌ استشاريّ لا عمقٌ قابلٌ للتنفيذ ─────────────────────
#
# ``kc_map_for_crop`` يُعيد ``GENERIC_STAGE_KC`` لمحصولٍ بلا بطاقة ويَسِمه ``False``، لكنّ
# الوسمَ كان يُهمَل فيخرج «رُيّ بهذا العمق» بعمقٍ محسوبٍ من Kc لا يخصّ المحصول. Kc_mid في
# FAO-56 Table 12 يتراوح بين المحاصيل من نحو 0.7 إلى 1.25 حول 1.1 العامّ، فالعمقُ المفرد
# دقّةٌ زائفة. فللمحصول المجهول: **نطاقٌ** (Kc العامّ ± ``GENERIC_KC_UNCERTAINTY``) بلا عمقٍ
# موصى به، وقيدٌ مُسمّى ``CROP_UNKNOWN_LIMITATION``. الكسرُ نطاقٌ مُعلَن لا معايَر.
GENERIC_KC_UNCERTAINTY = 0.25
CROP_UNKNOWN_LIMITATION = "crop_unknown_generic_kc"


def generic_kc_advisory_range(
    et0_mm: float, kc: float, effective_rain_mm: float, ks: float = 1.0
) -> tuple[float, float]:
    """``(low_mm, high_mm)`` للاحتياج الصافي بـKc عامّ ± ``GENERIC_KC_UNCERTAINTY`` — نقيّة.

    ``ks`` معامل إجهادٍ يُضرَب في ETc (الملوحة) إن طُبِّق؛ المطر الفعّال يُخصَم من الطرفين.
    """
    lo_kc = kc * (1.0 - GENERIC_KC_UNCERTAINTY)
    hi_kc = kc * (1.0 + GENERIC_KC_UNCERTAINTY)
    low = max(0.0, et0_mm * lo_kc * ks - effective_rain_mm)
    high = max(0.0, et0_mm * hi_kc * ks - effective_rain_mm)
    return round(low, 1), round(high, 1)


@dataclass
class WeatherInput:
    """مدخلات الطقس اليوميّة."""

    t_min_c: float
    t_max_c: float
    t_mean_c: float | None = None
    # لـPenman-Monteith الكامل (اختياريّة — لو غابت نستخدم Hargreaves)
    solar_rad_mj_m2: float | None = None  # الإشعاع الشمسي MJ/m²/يوم
    rh_mean_pct: float | None = None  # الرطوبة النسبيّة %
    wind_2m_ms: float | None = None  # سرعة الرياح عند 2م m/s
    # سياق جغرافي (لـPenman-Monteith و Hargreaves)
    # Provenance only (ET0 comes from the engine). None = not supplied, never 15.5°N / 2000 m.
    latitude_deg: float | None = None
    elevation_m: float | None = None
    day_of_year: int = 100

    @property
    def t_mean(self) -> float:
        return self.t_mean_c if self.t_mean_c is not None else (self.t_min_c + self.t_max_c) / 2


@dataclass
class WaterBalanceResult:
    et0_mm: float
    method: str  # طريقة المحرّك: fao56_penman_monteith|hargreaves_fallback|insufficient
    kc: float
    etc_mm: float  # الاحتياج الكلّي
    effective_rain_mm: float
    net_irrigation_mm: float  # الاحتياج الصافي بعد المطر
    advice_ar: str
    kc_source_ar: str = "محصول مُعرّف"  # هل Kc خاصّ بالمحصول أم عامّ؟
    salinity_applied: bool = False  # هل طُبّق خطّاف الملوحة (Ks/غسيل)؟ افتراضيّاً off
    # المحصول بلا بطاقة ⇒ Kc عامّ: ``net_irrigation_mm`` هنا تقديرٌ داخليّ (للمقارنات
    # النسبيّة) لا عمقٌ يُنفَّذ، والمُسلسَل يُخفيه ويعرض النطاق مع القيد.
    crop_known: bool = True
    advisory_range_mm: tuple[float, float] | None = None
    limitations: list[str] = field(default_factory=list)
    # Salinity path only: leaching and gross apart from net (gated on drainage + efficiency).
    leaching_mm: float | None = None
    gross_irrigation_mm: float | None = None
    salinity_limitations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = {
            "et0_mm": round(self.et0_mm, 2),
            "method": self.method,
            "kc": self.kc,
            "kc_source_ar": self.kc_source_ar,
            "etc_mm": round(self.etc_mm, 2),
            "effective_rain_mm": round(self.effective_rain_mm, 2),
            "net_irrigation_mm": round(self.net_irrigation_mm, 2),
            "advice_ar": self.advice_ar,
        }
        # H5: الحقل يظهر فقط حين تُطبَّق الملوحة — off (الافتراضيّ) يحفظ شكل القاموس
        # القائم تماماً (لا انحدار على المستهلكين/الاختبارات). on ⇒ شفّافيّة opt-in.
        if self.salinity_applied:
            d["salinity_applied"] = self.salinity_applied
            d["leaching_mm"] = None if self.leaching_mm is None else round(self.leaching_mm, 2)
            d["gross_irrigation_mm"] = (
                None if self.gross_irrigation_mm is None else round(self.gross_irrigation_mm, 2)
            )
            d["salinity_limitations"] = list(self.salinity_limitations)
        # المحصول المجهول: لا عمقَ قابلاً للتنفيذ في الحمولة — نطاقٌ + قيدٌ مُسمّى. المحصول
        # المعروف يحفظ شكل القاموس القائم تماماً (لا انحدار على المستهلكين).
        if not self.crop_known:
            d["net_irrigation_mm"] = None
            d["recommended_mm"] = None
            d["crop_known"] = False
            if self.advisory_range_mm is not None:
                low, high = self.advisory_range_mm
                d["advisory_range_mm"] = {"low": low, "high": high}
        if self.limitations:
            d["limitations"] = list(self.limitations)
        return d


# USDA-SCS: نقطةُ انتقال الفرعين. عندها يتساوى الفرعان (150.0) فيكون الانتقالُ متّصلاً.
# القيمةُ ليست اختياراً بل خاصّيّةُ الصيغة: أيُّ حدٍّ آخرَ يُنتِج قفزة.
_SCS_BREAKPOINT_MM = 250.0


def _effective_rain(rain_mm: float) -> float:
    """المطر الفعّال (USDA-SCS): جزء من المطر يصل الجذور — لمجموعٍ **شهريّ** بالمِلِّيمتر.

    **العطلُ الذي وُجِد هذا لأجله (D07):** كان الحدُّ ``75`` والثابتُ ``92.5``، وكلاهما
    محرَّفٌ عن الصيغة المرجعيّة. فأنتجت الدالّةُ **ماءً من العدم**: ``75`` مم مطرٍ تُرجِع
    ``100`` مم «فعّالة»، و``100`` تُرجِع ``102.5``. وعند الحدّ قفزةٌ مقدارُها **٣٤.٠١ مم**
    بين ``74.99`` (⇒ 65.99) و``75`` (⇒ 100).

    **والاتّجاه هو الأسوأ:** المطرُ الفعّال يُطرَح من الاحتياج، فمطرٌ مُبالَغٌ يُنقِص
    الاستنزافَ المحسوب ⇒ ريٌّ دون الحاجة. وخمسةُ مستهلكين يقرؤونها:
    ``root_zone_balance`` · ``irrigation_mpc`` · ``water_ledger_auto`` · ``weather_advice``
    وهذه الوحدةُ نفسُها.

    **والصيغةُ المرجعيّة متّصلةٌ بالبناء** (USDA-SCS، مجموعٌ شهريّ بالمِلِّيمتر):

        Pe = P·(125 − 0.2·P)/125    لـ P ≤ 250
        Pe = 125 + 0.1·P            لـ P > 250

    وعند ``P = 250`` يُعطي الفرعان ``150.0`` كلاهما — فالاتّصالُ خاصّيّةُ الصيغة لا
    مصادفةَ تقريب. ولذلك **لم يُقصَّ الناتجُ عند المدخل**: القصُّ كان سيُخفي الفرعَ
    المحرَّفَ ويُبقي القفزةَ قائمةً تحت غطاء.

    **حدُّ صدقٍ مُعلَن:** المرجعُ يصف مجموعاً **شهريّاً**، والمستهلكون يمرّرون مطرَ
    **يومٍ** (``day.rain_mm``). فالوحدةُ الزمنيّةُ غيرُ متّسقةٍ مع المرجع، وهذا قيدٌ
    قائمٌ **لم تُصلِحه هذه الشريحة** — أُصلِح الثابتان المحرَّفان ولم يُبَتّ في وحدة
    الزمن، لأنّ ذلك يوجب مرجعاً زراعيّاً ومعايرةً لا اشتقاقاً من الشيفرة.
    """
    if rain_mm <= 0:
        return 0.0
    if rain_mm <= _SCS_BREAKPOINT_MM:
        return rain_mm * (125 - 0.2 * rain_mm) / 125
    return 125 + 0.1 * rain_mm


# حدود قصّ Kc الديناميكيّ — ⚠ UNVALIDATED: تحتاج معايرة يمنيّة (القات/البنّ/الذرة الرفيعة).
KC_DYN_MIN = 0.15
KC_DYN_MAX = 1.35


def kc_from_ndvi(ndvi: float | None, kc_map: dict, stage: str) -> tuple[float, float | None]:
    """Kc ديناميكيّ مُعكَس من NDVI عبر الغطاء النباتيّ (fAPAR) — دالّة نقيّة.

    محفوظة السلوك: NDVI غائب ⇒ تُرجِع Kc الثابت بالمرحلة تماماً (FAO-56). متاح ⇒
    تطعّم Kc خطّيّاً بين Kc الابتدائيّ (غطاء ضئيل) وKc الذرويّ (غطاء كامل) حسب fAPAR.
    تُرجِع (kc, fAPAR أو None). fAPAR = 1.24·NDVI−0.168 (Myneni & Williams 1994 —
    نفس صيغة season_simulation.fapar_from_ndvi و raster-service).
    """
    static_kc = kc_map.get(stage, 1.0)
    if ndvi is None:
        return static_kc, None
    fapar = min(1.0, max(0.0, 1.24 * ndvi - 0.168))
    kc_min = kc_map.get("initial", 0.4)
    kc_max = kc_map.get("mid", 1.1)
    kc = kc_min + (kc_max - kc_min) * fapar
    return min(KC_DYN_MAX, max(KC_DYN_MIN, kc)), fapar


# عتبة تأجيل الريّ التنبّؤيّ — ⚠ قرار منتَج قابل للمعايرة: المطر المتوقّع الفعّال ≥ هذه
# النسبة من الاحتياج الصافي ⇒ أجّل. المطر المتوقّع يضبط **التوقيت لا الكمّيّة** (صدق:
# لا نخصم مطراً قد لا يهطل من العمق الموصى به).
FORECAST_DEFER_FRACTION = 1.0
# ترشّح المطر الافتراضيّ (جزء من المطر المتوقّع يصل منطقة الجذور) — ⚠ قابل للمعايرة
# حسب التربة/الشدّة. المطر المتوقّع الفعّال = المتوقّع × ثقة التنبّؤ × الترشّح.
FORECAST_INFILTRATION_DEFAULT = 0.7


def _forecast_defer(
    net_mm: float,
    forecast_rain_mm: float | None,
    window_days: int,
    confidence: float = 1.0,
    infiltration: float = FORECAST_INFILTRATION_DEFAULT,
) -> str:
    """ملاحظة تأجيل عربيّة إن غطّى المطر المتوقّع **الفعّال** الاحتياج، وإلّا "" — نقيّة.

    المطر الفعّال = المتوقّع × ثقة التنبّؤ × عامل الترشّح (أدقّ من عتبة خام — صدق:
    مطر منخفض الاحتماليّة/ضعيف الترشّح لا يُؤجِّل). محفوظة السلوك: forecast_rain_mm
    غائب/≤0 أو لا احتياج (net≤0) ⇒ "" (لا تغيير).
    """
    if not forecast_rain_mm or forecast_rain_mm <= 0 or net_mm <= 0:
        return ""
    eff_fc = forecast_rain_mm * max(0.0, min(1.0, confidence)) * max(0.0, min(1.0, infiltration))
    if eff_fc >= net_mm * FORECAST_DEFER_FRACTION:
        return (
            f"⏸ أجّل الريّ — مطر متوقّع {forecast_rain_mm:.0f} مم (ثقة "
            f"{confidence * 100:.0f}% × ترشّح {infiltration:.1f} = {eff_fc:.1f} فعّال) "
            f"خلال {window_days} يوم يغطّي الاحتياج."
        )
    return ""


def _salinity_hook(
    crop: str,
    etc: float,
    net: float,
    soil_ece: float | None,
    water_ec: float | None,
) -> tuple[float, float, bool, str]:
    """خطّاف ملوحة اختياريّ (H5) — يفوّض لصيغ المحرّك (لا تكرار).

    يُستدعى فقط عند ``apply_salinity=True``. يبني :class:`CropKcProfile` للمحصول
    لقراءة عتبة تحمّل الملوحة، ثمّ:
      • يحسب ``Ks = fao56.salinity_stress_ks(profile, soil_ece)`` (Eq.81) ويُعلِنه وصفاً لـETc
        الفعليّ — ولا يُخفِّض به الاحتياج (الريّ الأقلّ يركّز الأملاح).
      • (اختياريّاً) يضيف احتياج الغسيل ``LR = fao56.leaching_requirement(water_ec,
        threshold)`` فوق الاحتياج الصافي (Eq.82) حين توفّر ``water_ec``.

    صدق: تعذّر بناء البروفايل (بطاقة مفقودة/بلا kc) ⇒ off بصدق (لا ملوحة، لا غسيل،
    لا انحدار). يُرجِع ``(etc_adj, net_adj, applied, note_ar)``.
    """
    profile = crop_kc_profile(resolve_crop_id(crop))
    if profile is None:
        return etc, net, False, ""

    note_parts: list[str] = []
    # Ks describes the stressed crop's ACTUAL ET, not the water to apply: the need stays on the
    # unstressed ETc (cutting irrigation on a saline field concentrates salt further). Measured
    # on main: ECe above threshold LOWERED net (and the leached gross) below the clean field's.
    etc_adj = etc
    if soil_ece is not None:
        ks = _fao56_salinity_stress_ks(profile, soil_ece)
        if ks < 1.0:
            note_parts.append(
                f"إجهاد ملحيّ: ECe={soil_ece} يتجاوز العتبة "
                f"{profile.salt_tolerance_ece} (Ks={ks:.2f}؛ ETc الفعليّ ≈ {etc * ks:.1f} مم). "
                "لا يُخفَّض ماء الريّ بسببه."
            )
    return etc_adj, net, True, " ".join(note_parts)


LEACHING_NEEDS_DRAINAGE = (
    "leaching_not_computed_drainage_unknown — a leaching fraction is only planned when the "
    "field drains (drainage fast|medium): on a field that does not drain it raises the water "
    "table and the salt."
)
LEACHING_NEEDS_EFFICIENCY = (
    "leaching_not_computed_efficiency_unknown — the gross depth needs the irrigation "
    "efficiency (a fraction in (0, 1])."
)


def _leaching_plan(
    crop: str,
    net: float,
    water_ec: float | None,
    drainage: str | None,
    irrigation_efficiency: float | None,
) -> tuple[float | None, float | None, str, list[str]]:
    """Leaching and gross depth, gated like ``recommend_irrigation`` — ``(leach, gross, note, lim)``.

    The water balance added a leaching fraction whenever ``water_ec`` was given (the request
    had no drainage field at all) and returned it inside ``net_irrigation_mm``. Now leaching is
    planned only with ECw, the crop threshold, a draining field and an efficiency; absent ⇒ no
    leaching and a named limitation. Net stays net; leaching and gross are reported apart.
    """
    from api.irrigation_recommendation_policy import _DRAINAGE_OK

    if water_ec is None:
        return None, None, "", []
    profile = crop_kc_profile(resolve_crop_id(crop))
    if profile is None:
        return None, None, "", []
    limitations: list[str] = []
    if (drainage or "").strip().lower() not in _DRAINAGE_OK:
        limitations.append(LEACHING_NEEDS_DRAINAGE)
    if irrigation_efficiency is None:
        limitations.append(LEACHING_NEEDS_EFFICIENCY)
    if limitations:
        return None, None, "", limitations
    lr = _fao56_leaching_requirement(water_ec, profile.salt_tolerance_ece)
    # LR كسرٌ من الماء المُطبَّق: 1 ⇒ قسمة على صفر، وخارج [0,1) لا معنى فيزيائيّاً له.
    if not 0.0 <= lr < 1.0:
        raise ValueError(f"leaching requirement must be in [0, 1); got {lr!r}")
    # FAO-29: المُطبَّق = الصافي / (1 − LR) ⇒ الغسل = الصافي × LR/(1 − LR).
    leaching = net * lr / (1.0 - lr) if net > 0.0 else 0.0
    gross = (net + leaching) / float(irrigation_efficiency)
    note = (
        f"غسيل الأملاح: LR={lr * 100:.0f}% ⇒ غسل {leaching:.1f} مم فوق الصافي (ECw={water_ec})؛ "
        f"الإجماليّ {gross:.1f} مم بكفاءة {float(irrigation_efficiency):g}. "
        f"{LEACHING_CHECKS_AR}."
        if leaching > 0.0
        else ""
    )
    return leaching, gross, note, []


def water_balance(
    w: WeatherInput,
    crop: str,
    stage: str,
    rain_mm: float = 0.0,
    ndvi: float | None = None,
    forecast_rain_mm: float | None = None,
    forecast_window_days: int = 3,
    forecast_confidence: float = 1.0,
    forecast_infiltration: float = FORECAST_INFILTRATION_DEFAULT,
    soil_ece: float | None = None,
    water_ec: float | None = None,
    apply_salinity: bool = False,
    *,
    et0_mm: float,
    et0_method: str = "weather-engine",
    drainage: str | None = None,
    irrigation_efficiency: float | None = None,
) -> WaterBalanceResult:
    """يحسب توصية الريّ ليوم/فترة — **ET0 محقون من محرّك الطقس** (WS-C.1b Zero-Legacy).

    Args:
        w: الطقس (نَسَب/سياق فقط — ET0 لم يعد يُحسب هنا محلّيّاً).
        crop: المحصول. stage: initial|development|mid|late.
        rain_mm: المطر في الفترة. ndvi: إن توفّر ⇒ Kc ديناميكيّ (وإلّا ثابت بالمرحلة).
        soil_ece: ملوحة التربة ECe (dS/m) — تُستخدم فقط مع ``apply_salinity=True``.
        water_ec: ملوحة ماء الريّ ECw (dS/m) — تُفعّل احتياج الغسيل مع الملوحة.
        apply_salinity: خطّاف الملوحة (H5). **افتراضيّاً off**: السلوك القائم تماماً
            (net = ETc − مطر فعّال، بلا Ks ولا غسيل). on ⇒ يطبّق Ks على ETc و(اختياريّاً)
            غسيلاً، بنفس صيغ المحرّك (``fao56``). الملوحة opt-in بقرار المستخدم.
        et0_mm: **مطلوب** — قيمة ET0 المرجعيّة من منتج محرّك الطقس (المصدر الوحيد؛ لا
            نواة محلّيّة). يجلبها المُوجِّه async ويحقنها؛ تعذّر المحرّك ⇒ 503 عند المُوجِّه.
        et0_method: طريقة المحرّك (fao56_penman_monteith|hargreaves_fallback) — للنَّسَب.
    """
    et0 = float(et0_mm)
    method = et0_method
    kc_map, crop_known = kc_map_for_crop(crop)
    kc_source = (
        f"محصول مُعرّف ({crop})"
        if crop_known
        else f"عامّ — '{crop}' غير مُعرّف، استُخدم منحنى Kc افتراضي (تقدير، عايِر ميدانيّاً)"
    )
    kc, kc_fapar = kc_from_ndvi(ndvi, kc_map, stage)
    if kc_fapar is not None:
        kc_source = f"Kc ديناميكيّ من NDVI={ndvi:.2f} (fAPAR={kc_fapar:.2f}) — عايِر يمنيّاً"
    etc = et0 * kc
    eff_rain = _effective_rain(rain_mm)
    net = max(0.0, etc - eff_rain)

    # خطّاف الملوحة (H5) — مُطفأ افتراضيّاً. off ⇒ السلوك أعلاه بلا أيّ تغيير (لا انحدار).
    salinity_note = ""
    salinity_applied = False
    leaching_mm = gross_mm = None
    salinity_limitations: list[str] = []
    if apply_salinity:
        etc, net, salinity_applied, salinity_note = _salinity_hook(
            crop, etc, net, soil_ece, water_ec
        )
        if salinity_applied:
            leaching_mm, gross_mm, leach_note, salinity_limitations = _leaching_plan(
                crop, net, water_ec, drainage, irrigation_efficiency
            )
            salinity_note = " ".join(x for x in (salinity_note, leach_note) if x)

    advisory_range: tuple[float, float] | None = None
    limitations: list[str] = []
    if not crop_known:
        # Kc عامّ (حتّى مع NDVI: مرساتا الاستيفاء من المنحنى العامّ) ⇒ نطاقٌ لا عمق.
        # لا ملوحة هنا: ``_salinity_hook`` يعود بلا أثر لمحصولٍ بلا بطاقة.
        advisory_range = generic_kc_advisory_range(et0, kc, eff_rain)
        limitations = [CROP_UNKNOWN_LIMITATION]

    if advisory_range is not None:
        low, high = advisory_range
        if high <= 0:
            advice = (
                f"لا حاجة للريّ — المطر ({eff_rain:.1f} مم فعّال) يغطّي حتّى الطرف الأعلى "
                "من الاحتياج التقديريّ (المحصول غير مُعرّف)."
            )
        else:
            advice = (
                f"المحصول '{crop}' غير مُعرّف — نطاقٌ تقديريّ للاحتياج {low:.1f}–{high:.1f} مم "
                "بمنحنى Kc عامّ، لا عمقَ ريٍّ للتنفيذ. حدّد المحصول أو قِس رطوبة التربة "
                f"قبل الريّ. الطريقة: {method}."
            )
    elif net <= 0:
        advice = f"لا حاجة للريّ — المطر ({eff_rain:.1f} مم فعّال) يغطّي الاحتياج ({etc:.1f} مم)."
    elif net < 5:
        advice = f"احتياج منخفض: {net:.1f} مم. يُمكن تأجيل الريّ قليلاً."
    else:
        advice = (
            f"الاحتياج الصافي {net:.1f} مم (ETc {etc:.1f} − مطر فعّال {eff_rain:.1f}). "
            f"رُيّ بهذا العمق. الطريقة: {method}."
        )

    # ريّ تنبّؤيّ: المطر المتوقّع يُقدَّم كتأجيل (لا يُخصَم من net) — التوقيت لا الكمّيّة.
    defer_note = _forecast_defer(
        net, forecast_rain_mm, forecast_window_days, forecast_confidence, forecast_infiltration
    )
    if defer_note:
        advice = f"{defer_note} {advice}"

    # ملاحظة الملوحة (إن طُبّقت وكان لها أثر) تُلحَق بالتوصية — شفّافيّة المصدر.
    if salinity_note:
        advice = f"{advice} {salinity_note}"

    if rain_mm > 0:
        limitations.append("daily_rain_using_monthly_scs")
        advice += (
            " تقدير المطر الفعّال بمعادلة شهرية يحتاج إلى تحقق يومي من رطوبة التربة قبل التنفيذ."
        )

    return WaterBalanceResult(
        et0_mm=et0,
        method=method,
        kc=kc,
        etc_mm=etc,
        effective_rain_mm=eff_rain,
        net_irrigation_mm=net,
        advice_ar=advice,
        kc_source_ar=kc_source,
        salinity_applied=salinity_applied,
        crop_known=crop_known,
        advisory_range_mm=advisory_range,
        limitations=limitations,
        leaching_mm=leaching_mm,
        gross_irrigation_mm=gross_mm,
        salinity_limitations=salinity_limitations,
    )


def water_balance_auto(
    w: WeatherInput,
    crop: str,
    stage: str,
    *,
    rain_mm: float = 0.0,
    ndvi: float | None = None,
    forecast_rain_mm: float | None = None,
    forecast_window_days: int = 3,
    forecast_confidence: float = 1.0,
    forecast_infiltration: float = FORECAST_INFILTRATION_DEFAULT,
    soil_ece: float | None = None,
    water_ecw: float | None = None,
    analysis_age_days: int | None = None,
    confidence: float | None = None,
    crop_sensitive: bool = False,
    saline_region: bool = False,
    et0_mm: float,
    et0_method: str = "weather-engine",
    drainage: str | None = None,
    irrigation_efficiency: float | None = None,
) -> tuple[WaterBalanceResult, object]:
    """ميزان الماء مع **تفعيل الملوحة تلقائيّاً** من جودة التحليل المخبريّ (قرار المستخدم).

    يستدعي ``core.salinity_policy.salinity_decision`` ليقرّر ``apply_salinity`` من البيانات
    (ECe/ECw + العمر + الثقة + حساسيّة المحصول + منطقة مالحة)، ثمّ ``water_balance`` بالقرار.
    صدق: لا بيانات/قديمة/منخفضة الثقة ⇒ off (لا تفعيل على افتراض)؛ كلّ قرار بسبب مُعلَن.
    يُرجِع ``(result, decision)`` — والقرار (``SalinityDecision``) يُعرَض شفّافاً في الردّ.
    ET0 محقون من محرّك الطقس (المصدر الوحيد) — يُمرَّر إلى ``water_balance``.
    """
    from core.salinity_policy import salinity_decision

    decision = salinity_decision(
        soil_ece=soil_ece,
        water_ecw=water_ecw,
        analysis_age_days=analysis_age_days,
        confidence=confidence,
        crop_sensitive=crop_sensitive,
        saline_region=saline_region,
    )
    result = water_balance(
        w,
        crop,
        stage,
        rain_mm=rain_mm,
        ndvi=ndvi,
        forecast_rain_mm=forecast_rain_mm,
        forecast_window_days=forecast_window_days,
        forecast_confidence=forecast_confidence,
        forecast_infiltration=forecast_infiltration,
        soil_ece=soil_ece,
        water_ec=water_ecw,
        apply_salinity=decision.enabled,
        et0_mm=et0_mm,
        et0_method=et0_method,
        drainage=drainage,
        irrigation_efficiency=irrigation_efficiency,
    )
    return result, decision
