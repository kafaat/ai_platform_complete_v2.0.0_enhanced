"""سياسة توصية الريّ المشروطة بالملوحة (H5) — دالّة نقيّة قابلة للضبط والاختبار.

توحّد صيغتَي الريّ (مع/بلا ملوحة) في **سياسة واحدة** تختار بحسب **توفّر البيانات**،
وتتدهور بصدق عند نقصها (لا تُضيف ماءً ولا تُخفيه دون أساس):

  1. ``net`` دائماً (FAO-56: ETc − المطر الفعّال) عبر ``weather_advice.irrigation_advice``.
  2. **إجهاد الملوحة Ks** (Maas-Hoffman) يُطبَّق على الاحتياج الصافي حين يتوفّر فحص EC
     مخبريّ موثوق (حديث) + عتبة تحمّل المحصول معروفة.
  3. **كسر الغسل (leaching) مشروط**: يُضاف **فقط** عند توفّر (ECw ماء الريّ + صرف مقبول
     + كفاءة ريّ). نقص أيٍّ منها ⇒ لا غسل (تجنّب إفراط ريّ دون أساس).
  4. **ملوحة حرجة بلا بيانات غسل** ⇒ ``blocked_for_review`` (يحتاج خبيراً — لا نُخرج خطّة
     غسل مسؤولة دون صرف/ECw).

السياسات الأربع: ``net_only`` · ``salinity_adjusted`` · ``salinity_with_leaching`` ·
``blocked_for_review``. كلٌّ يُعيد الأرقام الثلاثة (net/leaching/gross) + ``requires_expert_review``.

**صدق:** هذه السياسة برمجيّة قابلة للضبط، لكنّ ربط القيم بمستوى ملوحة فعليّ يحتاج
**معايرة ميدانيّة** (عيّنات EC أرضيّة) — تبقى ``fixed`` لا ``verified``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import UTC, datetime

from core.engines.fao56 import leaching_requirement
from core.salinity_policy import critical_ece_ar, surface_evidence_ar
from core.thresholds import SALINITY_CRITICAL_ECE, SALINITY_MODERATE_ECE

from shared.agronomy.crop_salinity import LEACHING_CHECKS_AR
from shared.agronomy.numeric_validation import (
    finite_number,
    validate_finite_result,
    validate_optional_numbers,
)
from shared.contracts.soil.moisture_policy import (
    UNIT_AVAILABLE_PCT,
    UNIT_UNDECLARED,
    moisture_eligibility,
)

from .irrigation_policy import IrrigationPolicy, policy_params
from .water_ledger_auto import CONFIDENCE_AUTO, stated_confidence
from .weather_advice import irrigation_advice

# كفاءة ريّ افتراضيّة (تنقيط/رشّ نموذجيّ) حين لا تُمرَّر — مُعلَنة في المخرَج.
DEFAULT_IRRIGATION_EFFICIENCY = 0.85
# نافذة موثوقيّة فحص EC المخبريّ: أقدم منها ⇒ يُعدّ غير موثوق (لا تصحيح ملوحة).
DEFAULT_EC_MAX_AGE_DAYS = 365
# صرفٌ يسمح بالغسل (الغسل يحتاج صرفاً كافياً؛ البطيء يحبس الأملاح فلا نضيف ماءً).
_DRAINAGE_OK = {"fast", "medium"}
# قيم env التي تُجبر المسار الصافي فقط (تعطيل سياسة الملوحة عمداً).
_FORCE_NET_ONLY = {"0", "false", "off", "no", "net_only", "disabled"}

# ── خطر الغَدَق (التشبّع) من تقييم صرف soil-service ──
# ``waterlogging_risk`` في soil-service (``p3_products.build_drainage_assessment``) مجموعٌ
# موزون في [0, 1] لمنسوب الماء الأرضيّ والطبقة الصمّاء والمنخفضات وKsat والفيضان؛ وهو
# يُعلِن ``monitor`` فوق 0.28. العتبة 0.6 هنا **حدٌّ احترازيّ غير معايَر**: أكثر من ضعف
# عتبة المراقبة، أي أنّ أغلب عوامل الغدق قائمة معاً. والحاجةُ إلى صرفٍ تحت سطحيّ أو مركّب
# تعني أنّ الماء محتبَسٌ في منطقة الجذور نفسها — فلا ريّ ولا غسل فوقه أيّاً كانت النسبة.
WATERLOGGING_HOLD_RISK = 0.6
WATERLOGGING_HOLD_DRAINAGE_NEEDS = frozenset({"subsurface", "combined"})
HOLD_WATERLOGGING_RISK = "waterlogging_risk"
LIMIT_DRAINAGE_UNKNOWN = "drainage_unknown"


def waterlogging_blocks_irrigation(waterlogging: dict | None) -> bool | None:
    """هل يمنع تقييمُ الصرف الريَّ؟ ``None`` ⇒ لا تقييم (مجهول، لا يُفترَض آمناً ولا خطراً).

    ``waterlogging``: ``{"risk": float|None, "drainage_need": str|None}`` كما يُعيده
    ``soil_hydraulic_client.parse_drainage_assessment``. تقييمٌ بلا أيٍّ من الحقلين ⇒ ``None``.
    """
    if not isinstance(waterlogging, dict):
        return None
    risk = waterlogging.get("risk")
    need = waterlogging.get("drainage_need")
    risk_ok = isinstance(risk, (int, float)) and not isinstance(risk, bool) and math.isfinite(risk)
    need_ok = isinstance(need, str) and bool(need.strip())
    if not risk_ok and not need_ok:
        return None
    return bool(
        (risk_ok and float(risk) >= WATERLOGGING_HOLD_RISK)
        or (need_ok and need.strip().lower() in WATERLOGGING_HOLD_DRAINAGE_NEEDS)
    )


def salinity_policy_forced_off(env_value: str | None) -> bool:
    """هل تُجبَر سياسة الملوحة على ``net_only`` عبر العلم؟ (افتراضيّ: آليّ بحسب البيانات).

    دالّة نقيّة — تُمرَّر قيمة ``SAHOOL_IRRIGATION_SALINITY_POLICY`` صراحةً (لا وصول env).
    """
    return (env_value or "").strip().lower() in _FORCE_NET_ONLY


def validate_irrigation_efficiency(value: float | None) -> float | None:
    """كفاءة الريّ كسرٌ في (0, 1] أو ``None`` — لا تخمين للنسبة المئويّة (G15).

    85 بدل 0.85 كانت تُقسِّم الاحتياج على 85 (≈1% منه). لا نحوّلها ضمناً: حقل الحقل
    ``irrigation_efficiency_pct`` بالمئة وهذا الحقل كسر، فالخلط خطأ مُدخَل يُرفَض صراحةً.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("irrigation_efficiency must be a number (fraction in (0, 1])")
    eff = finite_number(value, "irrigation_efficiency")
    if not math.isfinite(eff) or not 0.0 < eff <= 1.0:
        hint = (
            f" — looks like a percentage; send {eff / 100:g} (fraction), not {eff:g}"
            if 1.0 < eff <= 100.0
            else ""
        )
        raise ValueError(f"irrigation_efficiency must be a fraction in (0, 1]; got {eff!r}{hint}")
    return eff


def recommend_irrigation(
    *,
    et0_mm: float,
    crop: str | None,
    stage: str = "mid",
    # **لا افتراضَ صفراً هنا.** «لا بياناتِ مطر» ليست «لا مطر»: الصفرُ المُقنَّع يُنقِص
    # المطروحَ من الحاجة فيرفع الكمّيّةَ الموصى بها — أي أنّ الانحياز في اتّجاه
    # **الإذن بالريّ**، وهو الاتّجاه الذي يُغرِق. وقد أُغلِق هذا الصنفُ في
    # `recommendations_hub` (`required_inputs` تضمّ المطرَ) وفي
    # `routers/fields.py` (٥٠٣ عند نقص المطر) — وبقي مفتوحاً هنا.
    #
    # و`None` تصل النواةَ ⇒ **استثناء**، لا حسابٌ بقيمةٍ بديلة: الرفضُ عند الحدّ
    # يجعل كلَّ مسارٍ يُقرّر صراحةً ماذا يفعل بالغياب، بدل أن يرثه صامتاً.
    rain_recent_mm: float | None = None,
    forecast_rain_mm: float | None = None,
    soil_moisture_pct: float | None = None,
    # SOIL-MOISTURE-ELIGIBILITY-01: نسبةٌ عارية بلا وحدة مُعلَنة **غيرُ مُعلَنة** (استشاريّة)،
    # لا «ماء متاح» ضمناً. لا تدخل الإلحاح إلّا إن أجازتها السياسة المشتركة.
    soil_moisture_unit_kind: str | None = None,
    soil_moisture_observed_at: datetime | None = None,
    soil_moisture_quality_status: str | None = None,
    kc_override: float | None = None,
    # ── مدخلات الملوحة (فحص مخبريّ) ──
    soil_ece: float | None = None,
    soil_ec_age_days: int | None = None,
    crop_salt_tolerance_ece: float | None = None,
    salt_slope_pct: float | None = None,
    # ── مدخلات الغسل (مشروطة) ──
    water_ec: float | None = None,
    drainage: str | None = None,
    irrigation_efficiency: float | None = None,
    # ── مدخلات الإجهاد المائيّ / استنزاف منطقة الجذور (FAO-56) — تقود قرار الإطلاق ──
    depletion_mm: float | None = None,
    taw_mm: float | None = None,
    raw_fraction: float = 0.5,
    water_stress_class: str | None = None,
    # ── سياسة الريّ (مقابض الإطلاق/الملء) ──
    policy: IrrigationPolicy | str | None = None,
    water_price_per_m3: float | None = None,
    yield_value_per_ha: float | None = None,
    # ── تقييم الصرف/الغدق (soil-service) — None ⇒ غير متاح (قيد ``drainage_unknown``) ──
    waterlogging: dict | None = None,
    # ── ضبط ──
    force_net_only: bool | None = None,
    ec_max_age_days: int = DEFAULT_EC_MAX_AGE_DAYS,
    now: datetime | None = None,
) -> dict:
    """يُرجِع توصية ريّ موحَّدة تختار الصيغة بحسب توفّر بيانات الملوحة.

    Args (المهمّة):
        et0_mm: التبخّر-نتح المرجعيّ اليوميّ (FAO-56) — محسوب مسبقاً.
        crop/stage/soil_moisture_pct/kc_override: تُمرَّر كما هي إلى ``irrigation_advice``.
        rain_recent_mm/forecast_rain_mm: **إلزاميّتان** (mm). ``None`` ⇒ ``ValueError``
            — لا حسابَ على مطرٍ مفقود، ولا تصفيرَ له. على كلّ مسارٍ أن يُقرّر ما يفعله
            بالغياب صراحةً (٥٠٣ / ``dependency_unavailable``)، لا أن يرثه صامتاً.
        soil_ece: ECe من فحص مخبريّ (dS/m). None ⇒ لا تقييم ملوحة (``net_only``).
        soil_ec_age_days: عُمر الفحص بالأيّام. أقدم من ``ec_max_age_days`` ⇒ غير موثوق.
        crop_salt_tolerance_ece: عتبة المحصول (FAO-56 T23). None ⇒ لا تصحيح ملوحة.
        water_ec: ECw ماء الريّ (dS/m) — مطلوب لحساب الغسل.
        drainage: ``fast``/``medium``/``slow`` — الغسل يحتاج صرفاً غير بطيء.
        irrigation_efficiency: كفاءة الريّ (0..1). None ⇒ افتراضيّ معلَن 0.85.
        depletion_mm: استنزاف منطقة الجذور Dr (من ``water_ledger`` عبر الحالة الكنسيّة).
            None ⇒ لا قرار إطلاق (``no_depletion_data``، لا اختلاق).
        taw_mm: الماء المتاح الكلّيّ TAW (من ``soil_water_params``). ≤0/None ⇒ لا إطلاق.
        raw_fraction: p (نسبة الاستنزاف المسموح قبل الإجهاد، FAO-56، افتراضيّ 0.5).
        water_stress_class: ``normal``/``watch``/``critical`` من ``canonical_water_stress``
            (اختياريّ، يرفع الإلحاح فقط — لا يختلق قراراً).
        policy: سياسة الريّ (enum/نصّ). None ⇒ الأحوط WATER_SAVING. تحدّد مقبضَي
            ``trigger_fraction`` (× RAW) و``refill_fraction`` (× Dr).
        water_price_per_m3/yield_value_per_ha: لـ PROFIT_MAX (غيابها ⇒ تراجع موسوم).
        force_net_only: تجاوز يدويّ (None ⇒ يُقرأ من علم البيئة).
        soil_moisture_unit_kind/soil_moisture_observed_at/soil_moisture_quality_status:
            تُحكَم بـ``shared.contracts.soil.moisture_policy.moisture_eligibility``. قراءةٌ
            غير مؤهَّلة للقرار (وحدة غير مُعلَنة، VWC، قديمة، جودة غير مثبتة) تبقى خارج
            الإلحاح كلّيّاً — لا ترفعه ولا تخفضه — وتُعلَن قيودها في ``limitations``.
        waterlogging: ``{"risk", "drainage_need"}`` من تقييم صرف soil-service. خطر ≥
            ``WATERLOGGING_HOLD_RISK`` أو حاجة صرف تحت سطحيّ/مركّب ⇒ **حجز**:
            ``should_irrigate=False`` و``trigger_reason="waterlogging_risk"`` وغسل = 0.
            ``None`` ⇒ لا حجز، لكن قيد ``drainage_unknown``.

    Returns dict:
        ``net_irrigation_mm`` · ``salinity_leaching_mm`` · ``gross_irrigation_mm`` ·
        ``salinity_ks`` · ``policy`` · ``requires_expert_review`` · ``urgency`` ·
        ``timing_ar`` · ``rationale_ar`` · ``evidence`` (قائمة {source, value, note_ar}) ·
        **(الإجهاد المائيّ)** ``should_irrigate`` (bool|None) · ``trigger_reason`` ·
        ``target_refill_mm`` (= refill_fraction × Dr) · ``raw_mm`` · ``depletion_mm`` ·
        ``water_stress_class`` · ``policy_knobs`` · ``calibrated`` (=False، غير معايَر يمنيّاً).

    صدق: قرار الإطلاق يحتاج Dr+TAW فعليَّين؛ غيابهما ⇒ ``should_irrigate=None`` و
    ``trigger_reason="no_depletion_data"`` (يبقى الصافي معروضاً، لا قرار على غياب).
    """
    # مطرٌ مفقود يقف هنا. صياغةُ `float = 0.0` السابقة كانت تجعل الغيابَ يُحسَب «صفر مطر»
    # في المطروح من الحاجة، فتخرج كمّيّةٌ أعلى بثقةٍ لا تستحقّها — ولا يظهر في المخرَج
    # ما يقول إنّ المطرَ لم يُعرَف. والرفضُ عند الحدّ يمنع وراثةَ الافتراض صامتاً.
    missing_rain = [
        name
        for name, value in (
            ("rain_recent_mm", rain_recent_mm),
            ("forecast_rain_mm", forecast_rain_mm),
        )
        if value is None
    ]
    if missing_rain:
        raise ValueError("recommend_irrigation: مطرٌ مفقود لا يُصفَّر — " + "، ".join(missing_rain))

    # HTTP models do not cover background jobs/internal callers. Reject before
    # ranges, clamping or a policy branch can mistake an invalid value for zero.
    finite_number(et0_mm, "et0_mm")
    finite_number(raw_fraction, "raw_fraction")
    finite_number(ec_max_age_days, "ec_max_age_days")
    validate_optional_numbers(
        rain_recent_mm=rain_recent_mm,
        forecast_rain_mm=forecast_rain_mm,
        soil_moisture_pct=soil_moisture_pct,
        kc_override=kc_override,
        soil_ece=soil_ece,
        soil_ec_age_days=soil_ec_age_days,
        crop_salt_tolerance_ece=crop_salt_tolerance_ece,
        salt_slope_pct=salt_slope_pct,
        water_ec=water_ec,
        irrigation_efficiency=irrigation_efficiency,
        depletion_mm=depletion_mm,
        taw_mm=taw_mm,
        water_price_per_m3=water_price_per_m3,
        yield_value_per_ha=yield_value_per_ha,
    )

    # سياسة الإطلاق/الملء تُلتقَط الآن: المتغيّر ``policy`` يُعاد استخدامه لاحقاً لتصنيف
    # سياسة الملوحة (net_only/…)، فلا نقرأ منه بعد ذلك لمقابض الإطلاق.
    irrigation_strategy = policy

    if force_net_only is None:
        force_net_only = salinity_policy_forced_off(os.getenv("SAHOOL_IRRIGATION_SALINITY_POLICY"))

    # موثوقيّة فحص EC: موجود + ليس قديماً + لم تُعطَّل السياسة.
    ec_reliable = (
        not force_net_only
        and soil_ece is not None
        and (soil_ec_age_days is None or int(soil_ec_age_days) <= int(ec_max_age_days))
    )
    ece = float(soil_ece) if ec_reliable else None

    evidence: list[dict] = []
    if soil_ece is not None and not ec_reliable:
        evidence.append(
            {
                "source": "soil_lab_tests",
                "value": float(soil_ece),
                "note_ar": "فحص ملوحة قديم أو السياسة معطّلة ⇒ يُهمَل (صافٍ فقط).",
            }
        )

    limitations: list[str] = []
    # رطوبة التربة عبر السياسة المشتركة: المؤهَّلة للقرار وحدها تصل الإلحاح.
    moisture_for_urgency: float | None = None
    if soil_moisture_pct is not None:
        eligibility = moisture_eligibility(
            soil_moisture_unit_kind or UNIT_UNDECLARED,
            soil_moisture_quality_status,
            soil_moisture_observed_at,
            now or datetime.now(UTC),
        )
        if eligibility.decision_eligible:
            moisture_for_urgency = float(soil_moisture_pct)
        else:
            limitations.extend(eligibility.limitations)
            evidence.append(
                {
                    "source": "soil_moisture_reading",
                    "value": float(soil_moisture_pct),
                    "note_ar": "قراءة رطوبة استشاريّة (وحدة/حداثة/جودة غير مثبتة) — خارج الإلحاح.",
                }
            )

    # (1)+(2) الصافي + Ks عبر المصدر الموحَّد (irrigation_advice يطبّق Ks فقط عند EC≥العتبة).
    base = irrigation_advice(
        et0_mm=et0_mm,
        crop=crop,
        stage=stage,
        rain_recent_mm=rain_recent_mm,
        forecast_rain_mm=forecast_rain_mm,
        soil_moisture_pct=moisture_for_urgency,
        kc_override=kc_override,
        soil_ece=ece,
        crop_salt_tolerance_ece=crop_salt_tolerance_ece if ec_reliable else None,
        salt_slope_pct=salt_slope_pct,
        soil_moisture_unit_kind=UNIT_AVAILABLE_PCT,
    )
    # محصول مجهول (Kc عامّ): ``recommended_mm=None`` + نطاقٌ استشاريّ — لا صافٍ يُبنى عليه
    # غسلٌ أو إجماليّ. يبقى ``None`` حتّى المُخرَج بدل ``float(None)`` أو عمقٍ مُختلَق.
    net: float | None = None if base["recommended_mm"] is None else float(base["recommended_mm"])
    salinity_ks = float(base["salinity_ks"])

    # (3) شروط الغسل المشروط.
    checked_eff = validate_irrigation_efficiency(irrigation_efficiency)
    eff = DEFAULT_IRRIGATION_EFFICIENCY if checked_eff is None else checked_eff
    # الغدق يُقرَّر قبل الغسل: لا ماء إضافيّ فوق منطقة جذور مشبَعة.
    waterlogging_block = waterlogging_blocks_irrigation(waterlogging)
    if waterlogging_block is None:
        limitations.append(LIMIT_DRAINAGE_UNKNOWN)
    drainage_assessment = (
        waterlogging.get("owner_evidence") if isinstance(waterlogging, dict) else None
    )
    if drainage_assessment is not None:
        # Preserve the owner's diagnostic caveats even when the risk does not trigger a hold.
        limitations.extend(f"soil_drainage:{item}" for item in drainage_assessment["limitations"])
    leaching_possible = (
        waterlogging_block is not True
        and ec_reliable
        and crop_salt_tolerance_ece is not None
        and water_ec is not None
        and irrigation_efficiency is not None
        and (drainage or "").strip().lower() in _DRAINAGE_OK
    )

    leaching_mm = 0.0
    if leaching_possible and net is not None:
        lr = leaching_requirement(float(water_ec), float(crop_salt_tolerance_ece))
        # LR كسرٌ من الماء المُطبَّق: 1 ⇒ قسمة على صفر، وخارج [0,1) لا معنى فيزيائيّاً له.
        if not 0.0 <= lr < 1.0:
            raise ValueError(f"leaching requirement must be in [0, 1); got {lr!r}")
        # FAO-29: المُطبَّق = الصافي / (1 − LR) ⇒ الغسل = الصافي × LR/(1 − LR)، لا الصافي × LR
        # الذي يُنقِص الماء (LR=0.5 ⇒ +50% بدل +100%) — كإصلاح water_balance (G14).
        leaching_mm = round(net * lr / (1.0 - lr), 1)

    gross = None if net is None else round((net + leaching_mm) / eff, 1)

    # ── تصنيف السياسة + هل يلزم خبير ──
    requires_expert_review = False
    if ece is None:
        policy = "net_only"
    elif leaching_mm > 0:
        policy = "salinity_with_leaching"
        requires_expert_review = ece >= SALINITY_CRITICAL_ECE
    elif ece >= SALINITY_CRITICAL_ECE:
        # ملوحة حرجة لكن بيانات الغسل ناقصة ⇒ لا خطّة غسل مسؤولة ⇒ مراجعة خبير.
        policy = "blocked_for_review"
        requires_expert_review = True
    elif salinity_ks < 1.0:
        policy = "salinity_adjusted"
    else:
        # فحص موثوق لكنّ ECe دون العتبة المتوسّطة ⇒ لا أثر ملوحة (صافٍ فعليّاً).
        policy = "net_only"

    # أدلّة + تبرير.
    if ece is not None:
        evidence.append(
            {
                "source": "soil_lab_tests",
                "value": ece,
                "note_ar": (
                    f"ECe={ece:.1f} dS/m (عتبة متوسّطة {SALINITY_MODERATE_ECE}، "
                    f"حرجة {SALINITY_CRITICAL_ECE})."
                ),
            }
        )
    if salinity_ks < 1.0:
        evidence.append(
            {
                "source": "fao56.salinity_stress_ks",
                "value": salinity_ks,
                "note_ar": (
                    "إجهاد ملوحة (Maas-Hoffman): Ks يصف ETc الفعليّ للميزان، ولا يُخفِّض "
                    "الصافي ولا الإجماليّ (الريّ الأقلّ يركّز الأملاح)."
                ),
            }
        )
    if leaching_mm > 0:
        evidence.append(
            {
                "source": "fao56.leaching_requirement",
                "value": leaching_mm,
                "note_ar": f"غسل مشروط +{leaching_mm} مم (ECw + صرف {drainage} + كفاءة {eff}). "
                f"{LEACHING_CHECKS_AR}.",
            }
        )

    # ── قرار الإطلاق المُشتقّ من استنزاف منطقة الجذور (FAO-56) ──
    # الفجوة المُغلَقة: منتِج التوصية كان يحسب الصافي (ETc − مطر) فقط ويتجاهل Dr
    # المخزَّن رغم توفّره؛ هنا نُدخِل مقبضَي السياسة: نُطلق حين Dr ≥ trigger×RAW،
    # ونملأ refill×Dr. غياب Dr/TAW ⇒ لا قرار (fail-safe، لا اختلاق).
    pp = policy_params(
        irrigation_strategy if irrigation_strategy is not None else IrrigationPolicy.WATER_SAVING,
        water_price_per_m3=water_price_per_m3,
        yield_value_per_ha=yield_value_per_ha,
    )
    should_irrigate: bool | None = None
    trigger_reason = "no_depletion_data"
    target_refill_mm: float | None = None
    raw_mm: float | None = None
    dr_out: float | None = None
    taw_v = float(taw_mm) if taw_mm is not None else None
    if depletion_mm is not None and taw_v is not None and taw_v > 0:
        dr_out = max(0.0, float(depletion_mm))
        p_frac = max(0.0, min(1.0, float(raw_fraction)))
        raw_mm = round(p_frac * taw_v, 1)
        trigger_mm = pp.trigger_fraction * raw_mm
        should_irrigate = dr_out >= trigger_mm
        trigger_reason = (
            "depletion_at_or_above_trigger" if should_irrigate else "defer_below_trigger"
        )
        target_refill_mm = round(pp.refill_fraction * dr_out, 1)
        evidence.append(
            {
                "source": "fao56.root_zone_depletion",
                "value": dr_out,
                "note_ar": (
                    f"Dr={dr_out:.1f} مم مقابل عتبة الإطلاق {trigger_mm:.1f} مم "
                    f"(RAW={raw_mm} مم × trigger {pp.trigger_fraction}) — "
                    f"{'إطلاق' if should_irrigate else 'تأجيل'}؛ ملء الهدف "
                    f"{target_refill_mm} مم (refill {pp.refill_fraction}×Dr)."
                ),
            }
        )

    # ── حجزُ المطر المتوقَّع: **حجزٌ معرفيّ لا قرارٌ زراعيّ جديد** ────────────────
    #
    # `irrigation_advice` يحكم منذ كُتِب بأنّ مطراً متوقَّعاً ≥٥مم/٤٨ساعة **يؤجّل** الريّ
    # (`forecast_hold`). وكان ذلك الحكمُ يعيش في `urgency` وحدَه — فيبتلعه هنا قرارُ
    # الإطلاق من الاستنزاف ورفعُ الإجهاد، ويخرج المُخرَجُ يقول «اروِ ٤٨ مم» عشيّةَ مطرٍ
    # لا يُذكَر. مقيس: `forecast_rain_mm=25` لا يُغيّر حرفاً في الاستجابة.
    #
    # **ولا يُتَّخَذ هنا قرارٌ زراعيّ جديد:** لا عتبةَ مُخترَعة، ولا «لا تروِ». اجتماعُ
    # حكمين متعارضين — الاستنزافُ يقول أطلِق، والتوقّعُ يقول انتظِر — يُنتِج **امتناعاً**:
    # `should_irrigate=None` و`target_refill_mm=None`، وهو تحديداً ما تعنيه `None` في
    # هذا الحقل أصلاً («لا قرارَ مُختلَق»، كما عند غياب Dr). و`net_irrigation_mm` يبقى
    # **معلومةً حسابيّة** لأنّه احتياجٌ مقيس لا أمرٌ بالتنفيذ.
    #
    # فالتصعيدُ إلى إنسان، لا استبدالُ حكمٍ بآخر. وتبقى معايرةُ عتبة المطر ميدانيّاً
    # فجوةً مفتوحة: هذا يمنع الأمرَ الصامت، ولا يُثبِت أنّ ٥مم هي العتبة الصحيحة.
    forecast_hold = bool(base.get("forecast_hold"))
    if forecast_hold and should_irrigate is True:
        should_irrigate = None
        target_refill_mm = None
        trigger_reason = "forecast_rain_hold_requires_reassessment"

    # ── حجز الغدق: حجزٌ صلب يعلو على الإطلاق وعلى حجز المطر ──
    # التقييم يقول إنّ الماء محتبَس في منطقة الجذور؛ الاستنزافُ المحسوب من الدفتر لا يرى
    # منسوب الماء الأرضيّ، فلا يُترَك يُصدِر «اروِ» فوق تربةٍ مشبَعة.
    if waterlogging_block:
        should_irrigate = False
        target_refill_mm = None
        trigger_reason = HOLD_WATERLOGGING_RISK
        evidence.append(
            {
                "source": "soil_service.drainage_assessment",
                "value": waterlogging.get("risk") if isinstance(waterlogging, dict) else None,
                "note_ar": (
                    f"خطر غدق/حاجة صرف ({(waterlogging or {}).get('drainage_need')}) ⇒ حجز الريّ "
                    f"والغسل (عتبة {WATERLOGGING_HOLD_RISK}، غير معايَرة)."
                ),
            }
        )

    # الإلحاح (مفردات irrigation_advice: none|low|moderate|high): الإجهاد الحرج يرفعه
    # صراحةً؛ لا يختلق قراراً (يبقى should_irrigate كما هو).
    urgency = base.get("urgency")
    if water_stress_class == "critical":
        urgency = "high"
    elif water_stress_class == "watch" and urgency in (None, "none", "low"):
        urgency = "moderate"
    timing_ar = base.get("timing_ar")
    if waterlogging_block:
        urgency = "none"
        timing_ar = "مؤجَّل — خطر غدق؛ لا ريّ قبل معالجة الصرف"

    rationale_ar = str(base.get("rationale_ar", ""))
    if trigger_reason == HOLD_WATERLOGGING_RISK:
        rationale_ar += (
            " ⚠ تقييم الصرف يُظهر خطر غدق/احتباس ماء في منطقة الجذور — **لا ريّ ولا غسل** "
            "حتّى يُعالَج الصرف أو يُعاد التقييم."
        )
    elif trigger_reason == "forecast_rain_hold_requires_reassessment":
        rationale_ar += (
            " الاستنزاف بلغ عتبة الإطلاق ومطرٌ متوقَّعٌ يؤجّل الريّ — **حكمان متعارضان**، "
            "فلا أمرَ ريٍّ تلقائيّ. أعِد التقييم بعد المطر أو راجِعه بشراً."
        )
    elif should_irrigate is None:
        rationale_ar += " (قرار الإطلاق غير محسوب — لا استنزاف Dr/TAW موثوق للحقل.)"
    elif should_irrigate:
        rationale_ar += (
            f" الاستنزاف بلغ عتبة الإطلاق ({pp.policy.value}) — يُوصى بريّ ملء "
            f"≈{target_refill_mm} مم (غير معايَر يمنيّاً)."
        )
    else:
        rationale_ar += (
            f" الاستنزاف دون عتبة الإطلاق ({pp.policy.value}) — يُفضَّل التأجيل ومراقبة Dr."
        )
    if policy == "blocked_for_review":
        rationale_ar += (
            f" ⚠ ملوحة حرجة (ECe={ece:.1f}) ونقص بيانات الغسل (ECw/صرف/كفاءة) — "
            "التوصية الصافية فقط؛ يلزم مراجعة خبير لخطّة غسل/صرف."
        )
    elif policy == "salinity_with_leaching":
        rationale_ar += f" الإجماليّ يحوي غسلاً قدره {leaching_mm} مم. {LEACHING_CHECKS_AR}."
    elif policy == "salinity_adjusted":
        rationale_ar += " (تقييم الملوحة: Ks مُطبَّق؛ الغسل غير محسوب لنقص ECw/صرف/كفاءة.)"
    elif policy == "net_only" and soil_ece is None:
        rationale_ar += _NO_LAB_EC_AR
    if soil_moisture_pct is not None and moisture_for_urgency is None:
        rationale_ar += " (قراءة رطوبة التربة استشاريّة — لم تُستعمل في الإلحاح.)"

    result = {
        "net_irrigation_mm": net,
        "salinity_leaching_mm": leaching_mm,
        "gross_irrigation_mm": gross,
        "irrigation_efficiency": eff,
        "salinity_ks": salinity_ks,
        "policy": policy,
        "requires_expert_review": requires_expert_review,
        "urgency": urgency,
        "timing_ar": timing_ar,
        "rationale_ar": rationale_ar,
        "evidence": evidence,
        # ── قرار الإطلاق المُشتقّ من الاستنزاف (FAO-56) ──
        "should_irrigate": should_irrigate,
        "trigger_reason": trigger_reason,
        "forecast_hold": forecast_hold,
        "target_refill_mm": target_refill_mm,
        "raw_mm": raw_mm,
        "depletion_mm": round(dr_out, 1) if dr_out is not None else None,
        "water_stress_class": water_stress_class,
        "policy_knobs": pp.to_dict(),
        "waterlogging_hold": bool(waterlogging_block),
        **({"drainage_assessment": drainage_assessment} if drainage_assessment is not None else {}),
        # قيود السياسة (أهليّة الرطوبة/الصرف) + قيود الأساس (محصول مجهول…) بلا تكرار
        "limitations": list(dict.fromkeys([*limitations, *(base.get("limitations") or [])])),
        "calibrated": False,
        "crop_known": bool(base.get("crop_known", True)),
        "advisory_range_mm": base.get("advisory_range_mm"),
    }
    validate_finite_result(result)
    return result


# ── Decision provenance (what produced a submitted irrigation candidate) ──────────────────
#: Version of the rule set in ``recommend_irrigation`` + ``irrigation_candidate_confidence``.
#: Bump it whenever the trigger/refill/salinity rules or the confidence heuristic change, so a
#: stored decision names the rules it ran under.
IRRIGATION_RULE_VERSION = "irrigation-recommendation-policy/2"
IRRIGATION_PRODUCER_ID = "sahool-platform/irrigation-recommendation"
#: The confidence below is a transparent heuristic, NOT a calibrated probability.
IRRIGATION_CONFIDENCE_METHOD = (
    "heuristic_uncalibrated: stored depletion confidence, at most 0.7 (0.5 when absent, "
    "0 when invalid) - 0.15 per declared state/soil limitation - soil provenance penalty, "
    "floored at 0"
)


_NO_LAB_EC_AR = " (تقييم الملوحة غير مكتمل — لا فحص EC مخبريّ.)"
LIMIT_CRITICAL_SOIL_SALINITY = "critical_soil_salinity_requires_human_review"


def state_soil_salinity(rec: dict, salinity: dict, *, by_a_person: bool) -> None:
    """Say what the laboratory knows of the soil's salinity beside an amount that does not count
    it (in place). ``salinity``: ``lab_store.soil_ece_evidence``.

    A standing critical ECe of any depth asks a person: advice nobody asked for in person is
    held for an expert (never opened automatically); an irrigation a person asks for keeps its
    own approval and carries the warning to whoever approves it. No amount changes here, and
    no leaching is added."""
    if not salinity["layers"]:
        return
    surface, critical = salinity["ece"], salinity["critical_ece"]
    told = (
        f" (ملوحة سطح التربة {float(surface['value']):g} dS/m بتاريخ {surface['sampled_on']}؛ "
        "لم تُحسب في الكمّيّة.)"
        if surface
        else f" ({surface_evidence_ar(salinity['surface_status'], salinity['layers'])})"
    )
    text = str(rec.get("rationale_ar") or "").replace(_NO_LAB_EC_AR, "") + told
    if critical:
        text += " ⚠ " + critical_ece_ar(critical)
        rec["limitations"] = [*(rec.get("limitations") or []), LIMIT_CRITICAL_SOIL_SALINITY]
        rec["requires_expert_review"] = bool(rec.get("requires_expert_review")) or not by_a_person
    rec["rationale_ar"] = text


def irrigation_candidate_confidence(
    depletion_confidence: float | None, limitations: list, soil_penalty: float
) -> float:
    """The confidence named by ``IRRIGATION_CONFIDENCE_METHOD`` (pure, deterministic)."""
    # A higher figure can only be a person's own estimate: no balance here is measured well enough
    # to say more than the ledger says of a complete day.
    stated = stated_confidence(depletion_confidence)
    base = 0.5 if depletion_confidence is None else min(stated or 0.0, CONFIDENCE_AUTO)
    return round(max(0.0, base - 0.15 * len(limitations) - soil_penalty), 2)


def irrigation_drainage_evidence(rec: dict) -> dict:
    """Expose the owner assessment in both response and candidate provenance."""
    return (
        {"drainage_assessment": rec["drainage_assessment"]} if "drainage_assessment" in rec else {}
    )


def irrigation_evidence_refs(rec: dict, evidence_refs: list) -> list:
    """Keep the existing evidence list and append the owner product reference once."""
    assessment = rec.get("drainage_assessment")
    if assessment is None:
        return list(evidence_refs)
    ref = f"soil-service:drainage-assessment:{assessment['assessment_id']}"
    return list(evidence_refs) if ref in evidence_refs else [*evidence_refs, ref]


def irrigation_decision_provenance(rec: dict, *, evidence_refs: list) -> dict:
    """The typed provenance decision-service persists inside the candidate's decision_value."""
    knobs = rec.get("policy_knobs") or {}
    return {
        "producer_id": IRRIGATION_PRODUCER_ID,
        "model_or_rule_version": IRRIGATION_RULE_VERSION,
        "policy_version": (
            f"irrigation-policy:{knobs.get('policy') or 'unresolved'}"
            f"/salinity:{rec.get('policy') or 'unresolved'}"
        ),
        "explanation": str(rec.get("rationale_ar") or rec.get("trigger_reason") or "")[:4000]
        or None,
        "confidence_method": IRRIGATION_CONFIDENCE_METHOD,
        "evidence_refs": [str(ref) for ref in irrigation_evidence_refs(rec, evidence_refs)],
    }


def irrigation_candidate_record(
    rec: dict,
    *,
    field_id: str,
    season_id: str | None,
    confidence: float | None,
    evidence_ids: list[str],
    et0_snapshot_id: str | None,
    et0_product: dict,
    weather_valid_time: str | None,
    taw_source: str | None,
    applied_status: str | None,
) -> dict:
    """The governed irrigation candidate (``decision_value``) — the registrar's contract.

    Moved verbatim from the field route (no shape change) so the route stays under the router
    size ratchet. The candidate is not a decision: ``approval_required`` and
    ``status=pending_approval`` hold until decision-service records an approval.
    """
    return {
        "decision_type": "irrigation",
        "field_id": field_id,
        "season_id": season_id,
        "status": "pending_approval",
        "approval_required": True,
        "recommendation": {
            "should_irrigate": rec["should_irrigate"],
            "trigger_reason": rec["trigger_reason"],
            "net_irrigation_mm": rec["net_irrigation_mm"],
            "target_refill_mm": rec["target_refill_mm"],
            "urgency": rec["urgency"],
            # `timing_ar`/`rationale_ar` هما الموضعان الوحيدان اللذان يذكران المطرَ
            # المتوقَّع للمزارع. حجبُهما كان يجعل الحجزَ صامتاً: قرارٌ يُمتنَع عنه بلا سبب.
            "timing_ar": rec["timing_ar"],
            "rationale_ar": rec["rationale_ar"],
            "forecast_hold": rec["forecast_hold"],
        },
        "confidence": confidence,
        "evidence_ids": irrigation_evidence_refs(rec, evidence_ids),
        "provenance": {
            "et0": et0_snapshot_id,
            "et0_product": et0_product,
            "weather": weather_valid_time,
            "taw_source": taw_source,
            "applied_water_status": applied_status,
            **irrigation_drainage_evidence(rec),
        },
        "calibrated": False,
        "policy": rec.get("policy"),
        "requires_expert_review": bool(rec.get("requires_expert_review")),
    }


def seal_irrigation_candidate(candidate: dict, *, tenant_key: str, field_id: str) -> str:
    """Stamp the candidate's content identity and return its deterministic ``decision_id``.

    ARCH-03: the identity rule is domain policy, not routing. The digest covers the whole
    candidate as it stands when sealed, including ``timing_ar``, ``rationale_ar`` and any
    ``manual_execution_source``, so everything that belongs to the candidate must be set
    before this call; changing the wording changes the digest, the lineage and the id.
    Resubmitting identical content yields the same id (a replay, not a second candidate).
    """
    content_digest = hashlib.sha256(
        json.dumps(candidate, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    candidate["content_digest"] = content_digest
    candidate["candidate_lineage_id"] = "irr_" + content_digest[:16]
    return (
        "dec_irr_"
        + hashlib.sha256(f"{tenant_key}:{field_id}:{content_digest}".encode()).hexdigest()[:24]
    )
