"""
api/recommendations_hub.py — مُجمِّع التوصيات الموحَّد لكلّ حقل (Sprint — recommendations).

# DECISION-PATH: legacy — مُجمِّع توصيات heuristic للعرض (ريّ/تسميد/أمراض/غلّة).
# استشاريّ فقط: لا يُوزَّع للتنفيذ ولا يمرّ ببوّابة الحَوكمة. التنفيذ يمرّ بالمسار
# القانونيّ (canonical) core.field_intelligence_coordinator.run_field_intelligence.

الهدف: عمود توصيات موحَّد لكلّ حقل يجمع في مكان واحد:
  • الريّ (irrigation) — من api.weather_advice.irrigation_advice (FAO-56).
  • التسميد (fertilizer) — إرشاد N/P/K مبسّط بحسب محصول الموسم النشط ومرحلته.
  • الأمراض (disease) — من api.weather_advice.disease_risk (agro-met).
  • الحصاد/الإنتاج (yield) — نافذة حصاد تقديريّة من تاريخ البذار + طول دورة المحصول.

المبدأ (نفس فلسفة weather_advice):
  • المنطق هنا **نقيّ** بالكامل (لا شبكة، لا قاعدة) — يُختبَر offline.
  • النواة (main.py) تجمع السياق (الطقس من Open-Meteo، الموسم من القاعدة) ثمّ
    تمرّره هنا. عند غياب جزء من السياق (طقس متعذّر مثلاً) نتخطّى التوصيات التي
    تحتاجه ولا نلفّق — صدق: لا رقم وهميّ.
  • كلّ heuristic موسوم بمصدره في الحقل source. معاملات تقديريّة تحتاج معايرة محليّة.

⚠ هذه heuristics زراعيّة مبسّطة (ليست نموذجاً مُعايَراً). راجِعها مع مهندس زراعي
قبل الاعتماد عليها في قرارات حقيقيّة.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime

from core.authorization import Permission
from core.canonical_field_state import DecisionScope, _digest
from core.data_quality import measurement
from core.salinity_policy import critical_ece_ar
from core.season_phenology import resolve_crop_id, stage_kc
from fastapi import HTTPException

from api import weather_service_client as weather
from api.crop_cycle import cycle_days_to_maturity, is_perennial_crop
from api.execution_feedback import extension_enabled
from api.farm_scope import allowed_on_stored_farm, require_server_farm_scope
from api.field_context import _historical_rain_3d_mm, _load_recommendation_policy, _season_stage
from api.persisted_canonical_repositories import decode_jsonb
from api.weather_advice import disease_risk, irrigation_advice, irrigation_rain_window
from shared.agronomy.crop_salinity import LEACHING_CHECKS_AR

# ─── نموذج التوصية الموحَّد ────────────────────────────────────────

# ترتيب الأولويّة للفرز (الأعلى أولاً).
PRIORITY_ORDER: dict[str, int] = {"high": 0, "medium": 1, "low": 2}

# الفئات المعروفة (للواجهة: أيقونة لكلّ فئة).
CATEGORIES = ("irrigation", "fertilizer", "disease", "yield")


@dataclass
class Recommendation:
    """توصية واحدة موحَّدة عبر الفئات. كلّها نصوص عربيّة جاهزة للعرض."""

    category: str  # irrigation|fertilizer|disease|yield
    priority: str  # high|medium|low
    title_ar: str
    detail_ar: str
    source: str  # مرجع/أصل التوصية (heuristic موسوم — لا تلفيق)
    safety: bool = False  # تنبيه سلامة من الحالة الموحّدة — يتصدّر عند تعادل الأولويّة

    def to_dict(self) -> dict:
        import hashlib

        rec_id = (
            "rec_"
            + hashlib.sha256(
                f"{self.category}|{self.priority}|{self.source}|{self.title_ar}|{self.detail_ar}".encode()
            ).hexdigest()[:16]
        )
        return {
            "rec_id": rec_id,
            "category": self.category,
            "priority": self.priority,
            "title_ar": self.title_ar,
            "detail_ar": self.detail_ar,
            "source": self.source,
            "safety": self.safety,
        }


@dataclass
class RecommendationContext:
    """السياق الذي تجمعه النواة وتمرّره للمُجمِّع (كلّه اختياريّ — تدهور رشيق).

    أيّ جزء غائب (None) يعني أنّ مصدره غير متاح؛ نتخطّى توصيته بدل التلفيق.
    """

    field_id: str
    crop: str | None = None
    stage: str | None = None
    today: date | None = None  # لحساب نافذة الحصاد (افتراضيّاً اليوم الفعليّ)
    sowing_date: date | None = None
    # سياق الطقس (من Open-Meteo) — None ⇒ غير متاح، نتخطّى توصيات الطقس.
    et0_mm: float | None = None
    # **حقولُ المطر صارت `float | None` كأخواتها.** كانت `float = 0.0` — أي عقدٌ
    # يمنع الغياب فيُقرأ المفقودُ «لا مطر»، والصفرُ يُنقِص الاحتياجَ المحسوب
    # ويُنقِص خطرَ المرض ⇒ انحيازٌ إلى الريّ وإلى **عدم** التحذير معاً. والملفُّ
    # يعرف النمطَ سلفاً: `et0_mm` و`temp_c` و`humidity_pct` كلُّها `| None`
    # وقواعدُها تصمت عند الغياب — فبقيت حقولُ المطر وحدَها مُصفَّرةً بالعقد.
    rain_recent_mm: float | None = None
    forecast_rain_mm: float | None = None
    soil_moisture_pct: float | None = None
    temp_c: float | None = None
    humidity_pct: float | None = None
    rain_mm_3d: float | None = None
    # Stage F (تغذية آمنة): مرجعيّة من الحالة القانونيّة الموحّدة (النواة الزراعيّة)
    # — تُستخدَم للتصعيد/التنبيه فقط، لا تُغيّر أرقام التوصيات الأخرى.
    salinity_class: str | None = None  # critical|moderate|low (compose_field_state)
    # ECe حرجةٌ لا يُظهرها صنفُ السطح: من عمقٍ آخر أو تجاوزت عمرها (soil_lab.critical_ece).
    critical_ece: dict | None = None
    crop_vigor: float | None = None  # 0..1 (مرجعيّة فقط)
    rain_from_forecast: bool = False

    def apply_operational_truths(self, field_state: dict) -> None:
        """Stage F: يملأ الحقول أعلاه من الحالة القانونيّة؛ الغياب ⇒ None."""
        truths = (field_state.get("agronomic") or {}).get("operational_truths") or {}
        self.salinity_class = truths.get("salinity_class")
        self.crop_vigor = truths.get("crop_vigor")
        soil_lab = field_state.get("soil_lab") or {}
        critical = soil_lab.get("critical_ece")
        self.critical_ece = critical if isinstance(critical, dict) else None


# ─── التسميد: إرشاد N/P/K مبسّط بحسب المرحلة ───────────────────────
# المرجع: مبادئ تغذية النبات العامّة (FAO Fertilizer & Plant Nutrition Bulletin) —
# الاحتياج النيتروجينيّ يبلغ ذروته في النموّ الخضريّ (development/mid)، والفوسفور
# مهمّ مبكّراً لتأسيس الجذور (initial)، والبوتاسيوم يدعم الامتلاء/الجودة متأخّراً
# (late). هذه توقيتات إرشاديّة عامّة لا كمّيّات — الكمّيّة تحتاج تحليل تربة (انظر
# nutrient_4r مع بيانات مختبر). موسومة كتقدير يحتاج معايرة.
_FERT_STAGE_GUIDANCE: dict[str, tuple[str, str, str]] = {
    # stage -> (priority, title_ar, detail_ar)
    "initial": (
        "medium",
        "تسميد التأسيس: ركّز على الفوسفور (P)",
        "في مرحلة التأسيس المبكّر يدعم الفوسفور نموّ الجذور. "
        "طبّق سماداً فوسفاتيّاً عند/قرب البذار، ونيتروجيناً ابتدائيّاً خفيفاً.",
    ),
    "development": (
        "high",
        "تسميد النموّ الخضريّ: ركّز على النيتروجين (N)",
        "النموّ الخضريّ النشط يستهلك أكبر قدر من النيتروجين. "
        "طبّق دفعة نيتروجين مقسّمة لدعم تكوين المجموع الخضريّ.",
    ),
    "mid": (
        "high",
        "تسميد منتصف الموسم: نيتروجين + بوتاسيوم متوازن",
        "في منتصف الموسم استمرّ بالنيتروجين مع بدء البوتاسيوم (K) لدعم "
        "التزهير/العقد. وازِن الدفعات وتجنّب الإفراط النيتروجينيّ المتأخّر.",
    ),
    "late": (
        "low",
        "تسميد متأخّر: ركّز على البوتاسيوم (K)، خفّف النيتروجين",
        "قرب النضج يدعم البوتاسيوم امتلاء الحبّة/الثمرة والجودة. "
        "قلّل النيتروجين لتفادي تأخير النضج وزيادة الإصابة المرضيّة.",
    ),
}

_FERT_SOURCE = (
    "إرشاد تسميد مبسّط بحسب المرحلة — مبادئ تغذية النبات (FAO). "
    "توقيتات عامّة لا كمّيّات؛ الكمّيّة تحتاج تحليل تربة. تقدير يحتاج معايرة محليّة."
)


# ─── الحصاد: نافذة حصاد تقديريّة من طول دورة المحصول ───────────────
# طول دورة المحصول (أيّام من البذار للنضج) صار يُحلّ عبر api.crop_cycle
# (resolver طبقيّ: مستأجِر ← منطقة افتراضيّة ← بطاقة محصول محايدة ← None)، فلم
# يَعُد هنا قاموس مُصلَّب. ملاحظة: yield_heuristics.CROP_TYPICAL_GROWING_DAYS
# مقياس مختلف (أيّام النموّ الخضريّ ≈ مجموع المراحل الثلاث الأولى) سيُشتقّ من
# البطاقة في تتبُّع لاحق — موثَّق هنا ولا يُمسّ في هذه المرحلة.

# نافذة الحصاد: ±هامش حول يوم النضج التقديريّ.
_HARVEST_WINDOW_MARGIN_DAYS = 10


def _normalize_crop(crop: str | None) -> str | None:
    if not crop:
        return None
    return crop.strip().lower() or None


# ─── بنّاء كلّ فئة (دوالّ نقيّة صغيرة قابلة للاختبار) ────────────────


def _irrigation_rec(ctx: RecommendationContext) -> Recommendation | None:
    """توصية ريّ من irrigation_advice — تتطلّب ET₀ **والمطر**. None إن غاب أيّهما."""
    if (
        ctx.stage is None
        or ctx.et0_mm is None
        or ctx.rain_recent_mm is None
        or ctx.forecast_rain_mm is None
    ):
        return None
    # G1: Kc اليوميّ (FAO-56) من عمر المحصول — لا قيمة المرحلة الواحدة لكامل المرحلة.
    days_since_sowing = (
        ((ctx.today or date.today()) - ctx.sowing_date).days
        if ctx.sowing_date is not None
        else None
    )
    advice = irrigation_advice(
        et0_mm=ctx.et0_mm,
        crop=ctx.crop,
        stage=ctx.stage,
        rain_recent_mm=ctx.rain_recent_mm,
        forecast_rain_mm=ctx.forecast_rain_mm,
        soil_moisture_pct=ctx.soil_moisture_pct,
        kc_override=stage_kc(resolve_crop_id(ctx.crop), days_since_sowing),
    )
    # تعيين urgency (none/low/moderate/high) → priority (low/medium/high).
    urgency = advice["urgency"]
    priority = {"none": "low", "low": "low", "moderate": "medium", "high": "high"}.get(
        urgency, "medium"
    )
    mm = advice["recommended_mm"]
    advisory = advice.get("advisory_range_mm")
    detail = advice["rationale_ar"]
    if mm is None and advisory is not None and advisory["high"] > 0:
        # محصول مجهول (Kc عامّ): نطاقٌ استشاريّ لا عمقٌ يُنفَّذ — العنوان لا يحمل رقماً مفرداً.
        title = (
            f"احتياج ريّ تقديريّ {advisory['low']:.1f}–{advisory['high']:.1f} مم "
            f"(المحصول غير مُعرّف) — {advice['timing_ar']}"
        )
    elif mm is not None and mm > 0:
        # ETc − المطر الفعّال بلا ميزان منطقة جذور: تقديرُ استهلاك لا جدولةُ ريّ، فلا
        # يُسمّى «ريّاً مُوصى به» ولا يحمل العنوانُ موعداً؛ والناقصُ يُسمّى برموزه.
        title = f"تقدير استهلاك المحصول المائيّ: {mm:.1f} مم — ليس جدولةَ ريّ"
        detail += (
            " هذا تقديرُ استهلاك (ETc − المطر الفعّال) لا يسنده ميزانُ ماء منطقة الجذور؛"
            " ينقص جدولةَ الريّ: "
            + "، ".join(advice.get("irrigation_schedule_missing_inputs") or [])
            + "."
        )
    else:
        title = f"لا حاجة للريّ الآن — {advice['timing_ar']}"
    return Recommendation(
        category="irrigation",
        priority=priority,
        title_ar=title,
        detail_ar=detail,
        source="api.weather_advice.irrigation_advice (FAO-56، نقيّ ومُختبَر)",
    )


def _fertilizer_rec(ctx: RecommendationContext) -> Recommendation | None:
    """إرشاد تسميد مبسّط بحسب المرحلة. يتطلّب مرحلة معروفة."""
    if ctx.stage not in _FERT_STAGE_GUIDANCE:
        return None  # no stage-specific fertilizer advice without a known season phase
    stage = ctx.stage
    priority, title, detail = _FERT_STAGE_GUIDANCE[stage]
    crop = _normalize_crop(ctx.crop)
    if crop:
        detail = f"المحصول: {crop}. " + detail
    return Recommendation(
        category="fertilizer",
        priority=priority,
        title_ar=title,
        detail_ar=detail,
        source=_FERT_SOURCE,
    )


def _disease_rec(ctx: RecommendationContext) -> Recommendation | None:
    """توصية أمراض من disease_risk — تتطلّب حرارة + رطوبة **ومطراً**. None إن غاب."""
    if ctx.temp_c is None or ctx.humidity_pct is None or ctx.rain_mm_3d is None:
        return None
    risk = disease_risk(
        temp_c=ctx.temp_c,
        humidity_pct=ctx.humidity_pct,
        rain_mm_3d=ctx.rain_mm_3d,
        crop=ctx.crop,
    )
    level = risk["risk_level"]
    priority = {"low": "low", "moderate": "medium", "high": "high"}.get(level, "medium")
    level_ar = {"low": "منخفض", "moderate": "متوسّط", "high": "مرتفع"}.get(level, level)
    diseases = risk["diseases_ar"]
    if diseases:
        title = f"خطر أمراض {level_ar}: " + "، ".join(diseases[:2])
    else:
        title = f"خطر الأمراض الفطريّة: {level_ar}"
    return Recommendation(
        category="disease",
        priority=priority,
        title_ar=title,
        detail_ar=(
            "تقدير مبني على المطر المتوقع لغياب سجل الأيام الثلاثة الماضية. "
            if ctx.rain_from_forecast
            else ""
        )
        + risk["advice_ar"],
        source="api.weather_advice.disease_risk (agro-met، نقيّ ومُختبَر)",
    )


def _yield_rec(ctx: RecommendationContext) -> Recommendation | None:
    """نافذة حصاد تقديريّة من تاريخ البذار + طول دورة المحصول. None إن غاب أحدهما."""
    crop = _normalize_crop(ctx.crop)
    if ctx.sowing_date is None or crop is None:
        return None
    # المُعمِّر لا يُحصَد مرّة واحدة بعد «دورة» من تاريخ الغرس — لا نافذة ولا «تأخّر حصاد».
    if is_perennial_crop(crop):
        return None
    cycle = cycle_days_to_maturity(crop)
    if cycle is None:
        return None
    today = ctx.today or date.today()
    maturity = ctx.sowing_date.fromordinal(ctx.sowing_date.toordinal() + cycle)
    days_to_maturity = (maturity - today).days
    win_start = maturity.fromordinal(maturity.toordinal() - _HARVEST_WINDOW_MARGIN_DAYS)
    win_end = maturity.fromordinal(maturity.toordinal() + _HARVEST_WINDOW_MARGIN_DAYS)
    window_ar = f"النافذة التقديريّة للحصاد: {win_start.isoformat()} إلى {win_end.isoformat()}"

    if days_to_maturity < -_HARVEST_WINDOW_MARGIN_DAYS:
        priority = "high"
        title = f"تأخّر الحصاد: مرّ النضج التقديريّ ({-days_to_maturity} يوماً)"
        detail = (
            f"بحسب البذار ({ctx.sowing_date.isoformat()}) ودورة {crop} (~{cycle} يوماً)، "
            f"تجاوز المحصول نافذة النضج. افحص الحقل وحُصُّ لتفادي تدهور الجودة. {window_ar}."
        )
    elif days_to_maturity <= _HARVEST_WINDOW_MARGIN_DAYS:
        priority = "high"
        title = f"اقتراب الحصاد: ~{max(0, days_to_maturity)} يوماً للنضج التقديريّ"
        detail = (
            f"بحسب البذار ({ctx.sowing_date.isoformat()}) ودورة {crop} (~{cycle} يوماً)، "
            f"الحقل يقترب من النضج. جهّز الحصاد وراقب مؤشّرات النضج. {window_ar}."
        )
    elif days_to_maturity <= 30:
        priority = "medium"
        title = f"الحصاد بعد ~{days_to_maturity} يوماً (تقديريّ)"
        detail = (
            f"بحسب البذار ({ctx.sowing_date.isoformat()}) ودورة {crop} (~{cycle} يوماً)، "
            f"اقترب موعد الحصاد. خطّط للعمالة والمعدّات والتسويق. {window_ar}."
        )
    else:
        priority = "low"
        title = f"الحصاد بعد ~{days_to_maturity} يوماً (تقديريّ)"
        detail = (
            f"بحسب البذار ({ctx.sowing_date.isoformat()}) ودورة {crop} (~{cycle} يوماً)، "
            f"لا يزال أمام المحصول وقت قبل النضج. تابِع الإدارة المعتادة. {window_ar}."
        )
    return Recommendation(
        category="yield",
        priority=priority,
        title_ar=title,
        detail_ar=detail,
        source=(
            "تقدير نافذة الحصاد من تاريخ البذار + طول دورة المحصول — "
            "أطوال تقديريّة تحتاج معايرة بحسب الصنف/الموسم/الارتفاع."
        ),
    )


def _salinity_caution_rec(ctx: RecommendationContext) -> Recommendation | None:
    """Stage F (تغذية آمنة): تصعيد مرجعيّ من الحالة القانونيّة الموحّدة.

    حين تحكم النواة الزراعيّة بملوحة تربة حرجة (salinity_class=critical عبر تحكيم
    Salinity>Vigor)، نُضيف تنبيهاً عالي الأولويّة يربط التوصيات بحالة الحقل الموحّدة:
    ريّ بماء هامشيّ قد يفاقم الملوحة؛ يُراجَع كسر التملّح (leaching fraction)/الصرف
    واختيار أصناف متحمّلة — إرشاد عامّ (FAO 29) لا كمّيّة مخترعة. لا يغيّر أرقام
    التوصيات الأخرى — يُضيف تصعيد سلامة فقط (يحترم قيد عدم تغيير الأرقام).
    """
    if ctx.salinity_class != "critical":
        if not ctx.critical_ece:
            return None
        told = critical_ece_ar(ctx.critical_ece)
        return Recommendation(
            category="irrigation",
            priority="high",
            title_ar="قياسٌ حرج لملوحة التربة — مراجعة بشريّة قبل زيادة الريّ",
            detail_ar=told + " استشِر المهندس الزراعيّ.",
            source="canonical_field_state:soil_lab(critical_ece)",
            safety=True,
        )
    return Recommendation(
        category="irrigation",
        priority="high",
        title_ar="تنبيه ملوحة تربة حرجة — راجِع الريّ والصرف",
        detail_ar=(
            "الحالة الموحّدة للحقل تشير إلى ملوحة تربة حرجة (تحكُم رغم خُضرة المؤشّر "
            "الطيفيّ). الريّ بماء هامشيّ قد يزيد تراكم الأملاح. وفضّل أصنافاً متحمّلة "
            f"للملوحة، واستشِر المهندس الزراعيّ قبل زيادة الريّ. {LEACHING_CHECKS_AR}."
        ),
        source="canonical_field_state:arbitration(salinity>vigor) — إرشاد FAO 29 عامّ",
        safety=True,
    )


# ─── سجلّ المحرّكات (Recommendation Engine Registry) ───────────────
# نمط السجلّ: بدل قائمة بنّائين مُصلَّبة (hardcoded)، نَصِف كلّ بنّاء بـ«محرّك»
# يحمل metadata قابلة للاستبطان: مُعرّف ثابت (id)، اسم عربيّ، فئة، المدخلات التي
# يحتاجها فعليّاً (required_inputs)، وعلَم تفعيل افتراضيّ (default_enabled). الفائدة:
#   • «سجّل محرّكاً ⇐ يشارك تلقائيّاً» دون تعديل حلقة البناء.
#   • تفعيل/تعطيل لكلّ محرّك بالمُعرّف (enabled_ids) — أساس سياسة لكلّ مستأجر لاحقاً.
#   • استبطان نقيّ (list_engines) لكتالوج/واجهة دون قاعدة.
# ملاحظة توافق خلفيّ: required_inputs هي metadata فقط (للاستبطان والسياسة المستقبليّة)
# ولا تُستخدَم للبوّابة (gating) — البنّاء نفسه يبوّب ذاتيّاً ويُرجع None عند غياب
# مدخلاته، فيبقى السلوك مطابقاً تماماً حين تُفعَّل كلّ المحرّكات (enabled_ids=None).
# الخطوة التالية المُخطَّطة (ليست في هذا الـPR — نُبقيه منطقاً نقيّاً): قراءة سياسة
# التفعيل/التعطيل لكلّ مستأجر من جدول settings وتمريرها كـ enabled_ids — لا قاعدة هنا.


@dataclass(frozen=True)
class RecommendationEngine:
    """وصف محرّك توصية واحد ضمن السجلّ (metadata قابلة للاستبطان).

    required_inputs are conjunctive. any_input describes alternative evidence.
    Builders retain the domain-specific tests (e.g. applicable crop and stage).
    """

    id: str
    name_ar: str
    category: str
    builder: Callable[[RecommendationContext], Recommendation | None]
    required_inputs: tuple[str, ...] = ()
    default_enabled: bool = True
    any_input: tuple[str, ...] = ()


# السجلّ — يحفظ نفس ترتيب تشغيل البنّائين السابق (قبل الفرز) كي لا يتغيّر الإخراج.
_REGISTRY: list[RecommendationEngine] = [
    RecommendationEngine(
        id="irrigation",
        name_ar="الريّ",
        category="irrigation",
        builder=_irrigation_rec,
        # يبوّب على ET₀ **والمطر**. وضُمَّ المطرُ إلى الإعلان في الشريحة نفسِها التي
        # ضمّته إلى الإنفاذ: إعلانٌ أضيقُ من الإنفاذ هو عين العطل الذي تُغلقه هذه
        # الشريحة — قاعدةٌ حقيقيّةٌ تحت وصفٍ يُطمئن. وكان الوصفُ «بقيّة المدخلات لها
        # قيم افتراضيّة» صادقاً حين كانت `rain_recent_mm: float = 0.0`، وذلك
        # الافتراضُ نفسُه هو الكذبة: «لا بيانات مطر» تُقرأ «لا مطر».
        required_inputs=("stage", "et0_mm", "rain_recent_mm", "forecast_rain_mm"),
    ),
    RecommendationEngine(
        id="fertilizer",
        name_ar="التسميد",
        category="fertilizer",
        builder=_fertilizer_rec,
        required_inputs=("stage",),
    ),
    RecommendationEngine(
        id="disease",
        name_ar="الأمراض",
        category="disease",
        builder=_disease_rec,
        # يبوّب على الحرارة والرطوبة **والمطر** — والمطرُ يدخل تهديفَ الخطر، فتصفيرُه
        # يُنقِص الخطرَ المُبلَّغ أي ينحاز إلى **عدم** التحذير.
        required_inputs=("temp_c", "humidity_pct", "rain_mm_3d"),
    ),
    RecommendationEngine(
        id="yield",
        name_ar="الحصاد/الإنتاج",
        category="yield",
        builder=_yield_rec,
        # يبوّب على تاريخ البذار والمحصول (ثمّ توفّر دورة المحصول).
        required_inputs=("sowing_date", "crop"),
    ),
    RecommendationEngine(
        id="salinity_caution",
        name_ar="تنبيه الملوحة",
        category="irrigation",
        builder=_salinity_caution_rec,
        # يبوّب على صنف الملوحة (critical) من الحالة الموحّدة.
        any_input=("salinity_class", "critical_ece"),
    ),
]

# اسم متوارَث مُشتَقّ من السجلّ (لمن قد يستورده) — نفس ترتيب البنّائين السابق.
_BUILDERS = [e.builder for e in _REGISTRY]


def list_engines() -> list[dict]:
    """استبطان نقيّ لكلّ محرّكات السجلّ (metadata فقط — لا قاعدة، لا أثر جانبيّ).

    يُرجع لكلّ محرّك: id, name_ar, category, required_inputs, default_enabled —
    لكتالوج/واجهة مستقبليّة أو سياسة تفعيل لكلّ مستأجر.
    """
    return [
        {
            "id": e.id,
            "name_ar": e.name_ar,
            "category": e.category,
            "required_inputs": list(e.required_inputs),
            "any_input": list(e.any_input),
            "default_enabled": e.default_enabled,
        }
        for e in _REGISTRY
    ]


@dataclass(frozen=True)
class EngineResult:
    id: str
    status: str
    missing: tuple[str, ...] = ()
    reason_code: str | None = None

    def to_dict(self) -> dict:
        row = {"id": self.id, "status": self.status, "missing": list(self.missing)}
        if self.reason_code:
            row["reason_code"] = self.reason_code
        return row


@dataclass
class Evaluation:
    recommendations: list[Recommendation]
    engines: list[EngineResult]

    @property
    def partial(self) -> bool:
        return any(
            e.status in {"missing_data", "failed", "unavailable", "blocked"}
            or e.reason_code == "forecast_rain_fallback"
            for e in self.engines
        )


def evaluate_recommendations(
    ctx: RecommendationContext,
    *,
    enabled_ids: set[str] | None = None,
    unavailable: frozenset[str] = frozenset(),
) -> Evaluation:
    """Isolate pure builders only. Database, authorization and scope errors belong upstream."""
    recs: list[Recommendation] = []
    results: list[EngineResult] = []
    for engine in _REGISTRY:
        enabled = engine.default_enabled if enabled_ids is None else engine.id in enabled_ids
        if not enabled:
            results.append(EngineResult(engine.id, "disabled"))
            continue
        missing = tuple(k for k in engine.required_inputs if getattr(ctx, k) is None)
        if engine.any_input and not any(getattr(ctx, k) for k in engine.any_input):
            missing += engine.any_input
        if missing:
            if unavailable.intersection(missing):
                results.append(
                    EngineResult(engine.id, "unavailable", missing, "source_unavailable")
                )
            else:
                results.append(EngineResult(engine.id, "missing_data", missing))
            continue
        try:
            rec = engine.builder(deepcopy(ctx))
            if rec is None:
                status = "not_applicable" if engine.id in {"yield", "fertilizer"} else "no_action"
            else:
                if not isinstance(rec, Recommendation) or rec.category != engine.category:
                    raise ValueError("invalid_engine_result")
                recs.append(rec)
                status = "ready"
            fallback = engine.id == "disease" and ctx.rain_from_forecast and status == "ready"
            results.append(
                EngineResult(
                    engine.id, status, reason_code="forecast_rain_fallback" if fallback else None
                )
            )
        except (PermissionError, MemoryError, RecursionError):
            raise
        except Exception as error:
            # No remote calls or permissions inside a builder. Do not return exception text.
            logging.error("recommendation engine %s failed (%s)", engine.id, type(error).__name__)
            results.append(EngineResult(engine.id, "failed", reason_code="engine_failed"))

    if any(e.id == "salinity_caution" and e.status == "failed" for e in results):
        recs = [r for r in recs if r.category != "irrigation" or r.safety]
        results = [
            EngineResult(e.id, "blocked", reason_code="salinity_check_failed")
            if e.id == "irrigation" and e.status == "ready"
            else e
            for e in results
        ]
    cat_order = {c: i for i, c in enumerate(CATEGORIES)}
    # الفرز: الأولويّة، ثمّ تنبيهات السلامة (من الحالة الموحّدة) أوّلاً عند التعادل،
    # ثمّ ترتيب الفئة — كي لا يُدفَن تنبيه السلامة تحت توصية ريّ بنفس الأولويّة.
    recs.sort(
        key=lambda r: (
            PRIORITY_ORDER.get(r.priority, 99),
            0 if r.safety else 1,
            cat_order.get(r.category, 99),
        )
    )
    return Evaluation(recs, results)


def build_recommendations(
    ctx: RecommendationContext, *, enabled_ids: set[str] | None = None
) -> list[Recommendation]:
    """Compatibility view for consumers that only render cards."""
    return evaluate_recommendations(ctx, enabled_ids=enabled_ids).recommendations


# ─── persistence helpers for the recommendations router (S-H2; router size ceiling) ───
def recommendation_issued_at(value) -> datetime | None:
    """The engine's ``timestamp`` as an aware ``datetime`` for the timestamptz column.

    S-H2: the ISO string was passed straight to ``$11::timestamptz``; asyncpg rejects a ``str``
    for a timestamptz parameter at execute time, the best-effort ``except`` swallowed it, and
    every recommendation answered 200 with nothing stored. The engine stamps
    ``datetime.now().isoformat()`` (naive, local clock), so a naive value is read as local time.
    An unparseable stamp is stored as NULL (the column is nullable) rather than dropping the row.
    """
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            logging.getLogger(__name__).warning(
                "recommendation timestamp is not ISO-8601: %r", value
            )
            return None
    return parsed if parsed.tzinfo is not None else parsed.astimezone()


def with_persisted_flag(body, persisted: bool):
    """Add the truthful ``persisted`` flag to a JSON object body (other bodies pass through)."""
    return {**body, "persisted": persisted} if isinstance(body, dict) else body


# ─── Pure helpers of the recommendations router (moved here to keep it under 800 lines) ───


def record_canonical_context(enriched: dict, canonical_context: dict) -> None:
    """File the canonical context as decision EVIDENCE, never as a feature.

    Its home is ``provenance.input_snapshot`` — the persisted record of what was read
    when the decision was made. It must not enter ``current_indicators``: every
    consumer of that map coerces values with ``float()`` and compares them key by key,
    so a nested object there does not raise — it silently changes what similarity,
    ranking and clustering measure.
    """
    provenance = enriched.setdefault("provenance", {})
    if not isinstance(provenance, dict):
        return
    # An upstream/replayed result cannot retain a prior attestation. A fresh
    # canonical read on this request is the sole authority for the season.
    provenance.pop("extension_issued_season_id", None)
    input_snapshot = provenance.setdefault("input_snapshot", {})
    if isinstance(input_snapshot, dict):
        input_snapshot["canonical_agronomic_context"] = canonical_context
        # A caller's indicators can populate input_snapshot on the legacy route.
        # Only the field reader may attest a season outside that input map.
        season_id = canonical_context.get("season_id")
        if isinstance(season_id, str) and season_id.strip() and extension_enabled():
            provenance["extension_issued_season_id"] = season_id


# ────────────────────────────────────────────────────────────────────────────
# Read the field's decision inputs under RLS. No database lease during weather calls.
# ────────────────────────────────────────────────────────────────────────────

# Keep season selection deterministic and consistent with field_material_digest.
# Do not put raw boundaries or coordinates in the client-facing snapshot.
_INPUTS = """
SELECT f.field_id, f.farm_id, f.lat, f.lon, f.crop, f.area_ha, f.irrigation_type,
       COALESCE(ST_AsEWKB(f.geom)::text, f.geometry::text) AS boundary,
       s.season_id, s.crops, s.cultivar, s.sowing_date, s.irrigation_type AS season_irrigation_type
  FROM fields f
  LEFT JOIN LATERAL (
      SELECT season_id, crops, cultivar, sowing_date, irrigation_type FROM seasons
      WHERE field_id=f.field_id AND tenant_id=f.tenant_id AND status='active'
      ORDER BY created_at DESC, season_id LIMIT 1
  ) s ON true
 WHERE f.tenant_id=$1::uuid AND f.field_id=$2
"""


@dataclass(frozen=True)
class FieldInputs:
    scope: DecisionScope
    lat: float | None
    lon: float | None
    crop: str | None
    cultivar: str | None
    sowing_date: date | None
    area_ha: float | None
    enabled_ids: frozenset[str] | None

    def context(self, today: date) -> RecommendationContext:
        sown = self.sowing_date if self.sowing_date and self.sowing_date <= today else None
        stage = _season_stage(self.crop, (today - sown).days) if sown else None
        return RecommendationContext(
            field_id=self.scope.field_id,
            crop=self.crop,
            today=today,
            stage=stage,
            sowing_date=sown,
        )


async def read_field_inputs(
    conn, user, field_id: str, *, permission=Permission.FIELD_VIEW
) -> FieldInputs:
    row = await conn.fetchrow(_INPUTS, str(user.tenant_id), field_id)
    if row is None:
        raise HTTPException(404, "field_not_found")
    await require_server_farm_scope(conn, user, refresh=True)
    if not allowed_on_stored_farm(user, permission, row["farm_id"]):
        raise HTTPException(403, "farm_access_denied")
    enabled = await _load_recommendation_policy(conn)
    scope = DecisionScope(
        tenant_id=str(user.tenant_id),
        farm_id=row["farm_id"],
        field_id=field_id,
        season_id=str(row["season_id"]) if row["season_id"] is not None else None,
        material_digest=_digest(dict(row)),
        policy_digest=_digest(None if enabled is None else sorted(enabled)),
    )
    crops = decode_jsonb(row["crops"], [])
    crop = crops[0] if isinstance(crops, list) and crops else row["crop"]
    return FieldInputs(
        scope,
        float(row["lat"]) if row["lat"] is not None else None,
        float(row["lon"]) if row["lon"] is not None else None,
        crop if isinstance(crop, str) else None,
        row["cultivar"],
        row["sowing_date"],
        float(row["area_ha"]) if row["area_ha"] is not None else None,
        frozenset(enabled) if enabled is not None else None,
    )


async def _optional(name, fetch, deadline):
    try:
        async with asyncio.timeout_at(deadline):
            return await fetch()
    except (PermissionError, MemoryError):
        raise
    except Exception as exc:
        if getattr(exc, "status_code", None) in (401, 403) or getattr(
            getattr(exc, "response", None), "status_code", None
        ) in (401, 403):
            raise HTTPException(503, "weather_authorization_failed") from exc
        logging.warning("recommendation weather %s unavailable (%s)", name, type(exc).__name__)
        return None


async def load_weather(
    ctx: RecommendationContext, lat: float | None, lon: float | None, *, timeout: float = 8.0
) -> tuple[bool, frozenset[str]]:
    """Read each independent source once. A failed current reading cannot erase ET0."""
    lat = measurement(lat, minimum=-90, maximum=90)
    lon = measurement(lon, minimum=-180, maximum=180)
    if lat is None or lon is None:
        return False, frozenset()

    async def forecast():
        days = await weather.forecast_readings(lat, lon, days=3)
        if not days:
            return None
        recent, expected, _ = irrigation_rain_window(
            [getattr(d, "precipitation_mm", None) for d in days[:3]]
        )
        return measurement(getattr(days[0], "et0_mm", None), minimum=0), recent, expected

    async def current():
        reading = await weather.current_reading(lat, lon)
        return (
            measurement(getattr(reading, "temperature_c", None)),
            measurement(getattr(reading, "humidity_pct", None), minimum=0, maximum=100),
        )

    deadline = asyncio.get_running_loop().time() + timeout
    tasks = [
        asyncio.create_task(_optional(name, fetch, deadline))
        for name, fetch in (
            ("forecast", forecast),
            ("current", current),
            ("history", lambda: _historical_rain_3d_mm(lat, lon, None)),
        )
    ]
    try:
        daily, now, rain = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    unavailable = set()
    if daily is not None:
        ctx.et0_mm, ctx.rain_recent_mm, ctx.forecast_rain_mm = daily
    else:
        unavailable.update(("et0_mm", "rain_recent_mm", "forecast_rain_mm"))
    if now is not None:
        ctx.temp_c, ctx.humidity_pct = now
    else:
        unavailable.update(("temp_c", "humidity_pct"))
    # Preserve the established forecast fallback for an incomplete archive.
    rain = measurement(rain, minimum=0)
    ctx.rain_from_forecast = rain is None and ctx.forecast_rain_mm is not None
    ctx.rain_mm_3d = rain if rain is not None else ctx.forecast_rain_mm
    if ctx.rain_mm_3d is None and daily is None:
        unavailable.add("rain_mm_3d")
    complete = all(
        value is not None
        for value in (ctx.et0_mm, ctx.forecast_rain_mm, ctx.temp_c, ctx.humidity_pct, rain)
    )
    return complete, frozenset(unavailable)
