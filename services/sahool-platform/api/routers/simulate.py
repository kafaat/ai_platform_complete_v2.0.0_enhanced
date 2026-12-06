"""api/routers/simulate.py — محاكاة what-if (WOFOST Scenario Simulation)
========================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

الاعتماديّات المشتركة (التبعيات/النموذج) تبقى مُعرَّفة في ``api.main`` وتُستورَد من
هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات الاختبارات. استيراد محرّك
WOFOST يبقى كسولاً داخل الدالّة كما كان. لتفادي الاستيراد الدائريّ: ``api.main``
يستورد هذا الموجِّه في نهايته فقط (بعد تعريف كلّ التبعيات/النماذج)، فيُحلّ الاستيراد.

سبعة أعطال مقيسة بتشغيل المحرّك (طقس محقون، ١٥٠ يوماً، بلا شبكة) — كلّها مُغلَقة هنا:

1. ``WOFOST-ENGINE-ERROR-READ-AS-SUCCESS-01`` — المحرّك **يُعيد** ``{"error": ...}``
   عند فشل الطقس ولا يرفع استثناءً، فـ``except`` لم يكن يعمل أبداً والاستجابة تخرج
   ``available: true`` بقيم ``null``. صار الفحص على المخرَج لا على الاستثناء.
2. ``WOFOST-SCENARIO-IS-DECORATIVE-01`` — ``scenario`` كان يُعاد صدىً بينما تُشغَّل
   الحالتان نفساهما. صار لكلّ سيناريو نسبة ريّ تُمرَّر إلى المحرّك وتُعلَن في المخرَج.
3–4. ``WOFOST-SILENT-PARAM-FALLBACK-01`` — «محصول لا وجود له» كان يُحسب قمحاً صلباً
   («٩.٧٨٨ ط/هـ» نفسها بالضبط) وتربة مجهولة تُحسب ``loam``، بينما تعيد الاستجابة اسم
   المستخدم. الاحتياط باقٍ (منعُ محصول غير مُدرَج يكسر نشراً شرعيّاً) لكنّه **مُفصَح**.
5. ``WOFOST-INVALID-DATE-SILENTLY-TODAY-01`` — ``except ValueError: pd = today()``
   يحاكي موسماً غير الذي طُلِب. صار رفضاً ``422``.
6. ``WOFOST-EXCEPTION-TEXT-LEAKS-01`` — نصّ الاستثناء كان يعود إلى العميل. صار رمزاً
   ثابتاً + رسالة عامّة، والتفاصيل في السجلّ مع ``correlation_id``.
7. ``WOFOST-WATER-SAVED-MIXES-QUANTITIES-01`` — ``water_saved_mm`` كان طرح
   ``irrigation_needed_mm`` بين الفرعين: مقدارٌ يخلط ماءً **مطبَّقاً** بعجزٍ **لم
   يُسدَّ** بحسب فرع ``irrigation`` (ويحمل معامل ×1.1 في أحد الفرعين)، فالطرح بلا
   معنى. صار مشتقّاً من ``irrigation_applied_mm`` — المقدار الوحيد المتجانس بين
   الفرعين — مع تسمية الأساس والاتّجاه صراحةً، وبلا قصٍّ عند الصفر.

وG5: طقسٌ ناقص كان يُملأ بثوابت ويُسمّى «حقيقيّاً». المحرّك صار يستوفي الفجوات الصغيرة
ويَسِمها (``weather_provenance``) ويرفض الكبيرة بـ``WEATHER_GAPS_EXCEEDED``؛ الموجِّه
يُمرّر النَّسَب في الاستجابة ويُعيد رمز الرفض المُنمَّط كما هو.

وF-E11 (``FI-SIMULATION-IGNORES-SELECTED-ACTION-01``): حلقة القرار كانت ترسل
``scenario="recommended_action"`` ثابتاً فتُقارَن «ريّ كامل» بـ«بلا ريّ» أيّاً كان الإجراء
المختار، ثمّ يُسمّى الناتج «أثر الإجراء المقترَح». صار الإجراء المختار مُدخَلاً صريحاً
(``selected_action``: النوع · المقدار بوحدته · وقت التطبيق)؛ وما لا يعبّر عنه المحرّك
يُرفَض **بسببٍ مُسمّى** قبل أيّ تشغيل، لا يُستبدَل بسيناريو ثابت. والمقارنة العامّة (بلا
``selected_action``) باقية لمستهلكها لكنّها تُعلن ``comparison_kind`` باسمها.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.api_models import WhatIfRequest
from api.platform_runtime import get_current_user

router = APIRouter()

logger = logging.getLogger("sahool.simulate")

# نسبة الريّ لكلّ سيناريو — بيانات مُعلَنة، لا فرع مخفيّ. الفرع «الإجراء المقترَح»
# يُشغَّل دائماً بـ1.0 (الممارسة الموصى بها)، والفرع الآخر بالنسبة أدناه:
#   no_irrigation      0.0  — بلا ريّ (سلوك ما قبل الإصلاح لكلا السيناريوين)
#   recommended_action 0.0  — «لا إجراء» هو خطّ الأساس الذي يقارنه المُوائم
#   reduce_irrigation  0.5  — تقليل حقيقيّ؛ كان مطابقاً لـ0.0 قبل الإصلاح
SCENARIO_IRRIGATION_FRACTION: dict[str, float] = {
    "no_irrigation": 0.0,
    "recommended_action": 0.0,
    "reduce_irrigation": 0.5,
}
ACTION_IRRIGATION_FRACTION = 1.0


# رموز تعذّر المحرّك المُنمَّطة التي تُمرَّر كما هي (قائمة مغلقة — لا صدى لنصّ المحرّك).
_ENGINE_ERROR_CODES: dict[str, str] = {
    "WEATHER_GAPS_EXCEEDED": "بيانات الطقس المرصود ناقصة بما يتجاوز حدّ الاستكمال — لا محاكاة",
}


def canonical_engine_parameters(crop: str, soil_type: str) -> dict[str, float]:
    """بارامترات المحرّك من المصدر القانونيّ: بطاقة المحصول (Kc · حرارة الأساس) + FAO-56 (θ).

    WOFOST في ``shared/`` يحمل جداوله المدمجة (Kc/tbase/θ تخالف البطاقة وFAO-56)، ولا
    يجوز أن يستورد المنصّة (اتّجاه shared→platform). فالمنصّة تحقنها هنا بالاسم. ما لا
    يعرفه المصدر القانونيّ (محصول بلا بطاقة/قوام خارج FAO-56) لا يُحقَن، فيُعلن المحرّك
    ``parameter_source: wofost_builtin`` لتلك المجموعة — لا قيمة بطاقةٍ مُلفَّقة.
    """
    from core.crop_cards.loader import load_crop_card
    from core.engines.fao56 import canonical_texture, theta_fc_wp_for_texture
    from core.season_phenology import resolve_crop_id

    params: dict[str, float] = {}
    crop_id = resolve_crop_id(crop)
    card = load_crop_card(crop_id) if crop_id else None
    kc = (card or {}).get("kc") or {}
    if all(isinstance(kc.get(k), int | float) for k in ("initial", "mid", "end")):
        params.update(kc_ini=kc["initial"], kc_mid=kc["mid"], kc_end=kc["end"])
    gdd_base = ((card or {}).get("thermal") or {}).get("gdd_base_c")
    if isinstance(gdd_base, int | float) and not isinstance(gdd_base, bool):
        params["tbase"] = float(gdd_base)
    texture = canonical_texture(soil_type)
    if texture is not None:
        params["theta_fc"], params["theta_wp"] = theta_fc_wp_for_texture(texture)
    return params


class SelectedActionAmount(BaseModel):
    """مقدار الإجراء المختار بوحدته — كما خرج من القرار، بلا تحويل ولا قيمة افتراضيّة."""

    value: float = Field(gt=0, allow_inf_nan=False)
    unit: str = Field(min_length=1)


class SelectedAction(BaseModel):
    """الإجراء الذي اختاره القرار: نوعه · مقداره بوحدته · وقت تطبيقه.

    ``amount`` و``apply_at`` اختياريّان في **الطلب** لأنّ القرار قد لا يُنتجهما؛ غيابهما
    يُرفَض بسببٍ مُسمّى في الاستجابة (لا يُملآن بقيمة من عند الخدمة).
    """

    action_type: str = Field(min_length=1)
    amount: SelectedActionAmount | None = None
    apply_at: str | None = None


class SelectedActionWhatIfRequest(WhatIfRequest):
    """``WhatIfRequest`` + الإجراء المختار. بدونه: مقارنة الريّ العامّة (توافق خلفيّ)."""

    selected_action: SelectedAction | None = None


# أنواع الإجراءات التي للمحرّك مُدخَلٌ يقابلها. WOFOST هنا يحاكي الماء فقط (نسبة ريّ
# موسميّة) — لا تسميد ولا غسيل ملوحة ولا مكافحة ولا فحص ميدانيّ.
_ENGINE_MODELLED_ACTION_TYPES: frozenset[str] = frozenset({"irrigation"})

_NOT_SIMULATED_NOTES_AR: dict[str, str] = {
    "action_type_not_modelled": (
        "نوع الإجراء المختار لا يحاكيه المحرّك (يحاكي الريّ فقط) — لم تُشغَّل محاكاة"
    ),
    "action_amount_missing": ("القرار لم يحدّد مقدار الإجراء ووحدته — لم تُشغَّل محاكاة بمقدارٍ مفترَض"),
    "action_time_missing": ("القرار لم يحدّد وقت تطبيق الإجراء — لم تُشغَّل محاكاة بوقتٍ مفترَض"),
    "engine_has_no_dated_application_input": (
        "المحرّك يقبل نسبة ريّ موسميّة فقط، لا مقداراً مؤرَّخاً — "
        "لم يُحاكَ الإجراء المختار ولم يُستبدَل بسيناريو ثابت"
    ),
}


def selected_action_refusal_reason(action: SelectedAction) -> str:
    """لماذا لا يُحاكى هذا الإجراء — رمز من قائمة مغلقة. نقيّة (بلا I/O).

    تُعيد سبباً **دائماً** اليوم: ``simulate_wofost`` لا يملك مُدخَلاً لمقدارٍ مؤرَّخ
    (``irrigation_fraction`` نسبة إعادة ملء على الموسم كلّه). تحويل «٢٥ مم يوم كذا» إلى
    نسبة موسميّة اختلاقٌ لا محاكاة، فحتّى الريّ المكتمل الحقول يُرفَض حتّى يُضاف المُدخَل.
    """
    if action.action_type not in _ENGINE_MODELLED_ACTION_TYPES:
        return "action_type_not_modelled"
    if action.amount is None:
        return "action_amount_missing"
    if not action.apply_at:
        return "action_time_missing"
    return "engine_has_no_dated_application_input"


def _unavailable(field_id: str, code: str, note_ar: str, correlation_id: str) -> dict[str, Any]:
    """استجابة تعذّر موحّدة: رمز ثابت للآلة، نصّ عامّ للإنسان، تفاصيل في السجلّ فقط."""
    return {
        "field_id": field_id,
        "available": False,
        "error_code": code,
        # مُبقًى للتوافق الخلفيّ مع مستهلكين يقرؤون `error`؛ نصّه عامّ الآن.
        "error": note_ar,
        "note_ar": note_ar,
        "correlation_id": correlation_id,
    }


@router.post("/api/v1/simulate/what-if")
async def simulate_what_if(
    req: SelectedActionWhatIfRequest,
    user: UserSchema = Depends(get_current_user),
):
    """يحاكي أثر سيناريو (تقليل/إيقاف الريّ) على المحصول والماء.

    Runtime Cohesion: يغذّي حلقة القرار بأثر متوقّع للإجراء المقترَح. يشغّل
    WOFOST مرّتين (الإجراء الموصى به مقابل السيناريو) ويقارن. صدق: عند تعذّر
    النموذج/الطقس يُعلَن (لا أرقام مخترَعة). lat/lon إلزاميّان للطقس الحيّ.

    مع ``selected_action`` (حلقة القرار): الإجراء المختار هو المُدخَل. إن لم يعبّر عنه
    المحرّك عادت ``selected_action_simulated: false`` بسببها **بلا تشغيل** — و``scenario``
    لا يُقرأ عندها (لا سيناريو ثابت من الباب الخلفيّ).
    """
    correlation_id = uuid.uuid4().hex[:16]

    # getattr: مستدعٍ داخليّ يمرّر ``WhatIfRequest`` الأساس (بلا الحقل) يبقى مقارنةً عامّة.
    chosen: SelectedAction | None = getattr(req, "selected_action", None)
    if chosen is not None:
        if chosen.apply_at:
            from datetime import datetime as _datetime

            try:
                _datetime.fromisoformat(chosen.apply_at)
            except ValueError:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"selected_action.apply_at غير صالح: {chosen.apply_at!r} — "
                        "يُتوقَّع تاريخ/وقت ISO-8601"
                    ),
                ) from None
        reason = selected_action_refusal_reason(chosen)
        out = _unavailable(
            req.field_id,
            "SELECTED_ACTION_NOT_SIMULATED",
            _NOT_SIMULATED_NOTES_AR[reason],
            correlation_id,
        )
        out["selected_action"] = chosen.model_dump()
        out["selected_action_simulated"] = False
        out["not_simulated_reason"] = reason
        return out

    if req.lat is None or req.lon is None:
        return _unavailable(
            req.field_id,
            "MISSING_LOCATION",
            "lat/lon مطلوبان للطقس الحيّ — لا محاكاة بلا موقع",
            correlation_id,
        )
    # استيراد نظاميّ من الحزمة المملوكة (WOFOST Runtime Closure): المحرّك صار في
    # shared/wofost/ — داخل سياق Docker (COPY shared/) — فلا تحميل ديناميكيّ
    # بمسار ملفّ، ولا «غير متاح على هذا المسار» صامت في الإنتاج. يبقى الاستيراد
    # داخل الدالّة حفاظاً على عقدة التهيئة (api.main يستورد هذا الموجِّه أخيراً).
    try:
        from shared.wofost import simulate_wofost as _simulate_wofost
    except ImportError:
        logger.exception("what-if[%s]: تعذّر استيراد shared.wofost", correlation_id)
        return _unavailable(
            req.field_id,
            "ENGINE_IMPORT_FAILED",
            "تعذّر استيراد محرّك المحاكاة",
            correlation_id,
        )

    class _Eng:
        """موائم ضئيل يحفظ شكل الاستدعاء السابق (_eng.simulate_wofost)."""

        simulate_wofost = staticmethod(_simulate_wofost)

    _eng = _Eng()

    from datetime import date as _date

    # تاريخ غير صالح كان يصير `today()` صامتاً — فتُحاكى سَنةٌ غير المطلوبة وتُنسَب
    # نتيجتها إلى تاريخ المستخدم. الرفض هنا أصدق من رقمٍ يخصّ موسماً آخر.
    if req.planting_date:
        try:
            pd = _date.fromisoformat(req.planting_date)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"planting_date غير صالح: {req.planting_date!r} — يُتوقَّع تاريخ ISO (YYYY-MM-DD)"
                ),
            ) from None
    else:
        # كان الافتراض اليوم: «موسم» يومٍ واحد وغلّةٌ تُقارَن. لا تاريخ زراعة ⇒ لا محاكاة.
        raise HTTPException(
            status_code=422,
            detail="planting_date مطلوب (YYYY-MM-DD) — لا محاكاة موسمٍ بتاريخ زراعة مُفترَض",
        )

    scenario_fraction = SCENARIO_IRRIGATION_FRACTION[req.scenario]
    # Kc/tbase من بطاقة المحصول وθFC/θWP من FAO-56 — لا من جداول WOFOST الموازية.
    engine_params = canonical_engine_parameters(req.crop, req.soil_type)

    async def _run(fraction: float):
        return await _eng.simulate_wofost(
            req.field_id,
            req.crop,
            req.soil_type,
            req.lat,
            req.lon,
            pd,
            irrigation=fraction > 0,
            irrigation_fraction=fraction,
            **engine_params,
        )

    try:
        action = await _run(ACTION_IRRIGATION_FRACTION)  # الإجراء المقترَح (ريّ كامل)
        scenario = await _run(scenario_fraction)  # السيناريو المطلوب
    except Exception:  # noqa: BLE001 — صدق: الطقس/النموذج تعذّر
        logger.exception("what-if[%s]: المحاكاة رفعت استثناءً", correlation_id)
        return _unavailable(
            req.field_id, "SIMULATION_FAILED", "تعذّرت المحاكاة (طقس/نموذج)", correlation_id
        )

    # المحرّك **يُعيد** {"error": ...} عند فشل الطقس ولا يرفع — فالفحص على المخرَج.
    # بدونه تخرج الاستجابة `available: true` وكلّ أرقامها `null`: ادّعاء نجاحٍ لم يقع.
    for label, result in (("action", action), ("scenario", scenario)):
        if not isinstance(result, dict) or result.get("error"):
            detail = result.get("error") if isinstance(result, dict) else type(result).__name__
            logger.warning("what-if[%s]: فرع %s أعاد تعذّراً: %s", correlation_id, label, detail)
            code = result.get("error_code") if isinstance(result, dict) else None
            if code in _ENGINE_ERROR_CODES:
                out = _unavailable(req.field_id, code, _ENGINE_ERROR_CODES[code], correlation_id)
                out["weather_provenance"] = result.get("weather_provenance")
                return out
            return _unavailable(
                req.field_id, "SIMULATION_FAILED", "تعذّرت المحاكاة (طقس/نموذج)", correlation_id
            )

    season = _season_status(action, scenario)
    # موسمٌ لم يبلغ النضج (المحرّك يقصّه عند اليوم): «المحصول» كتلةٌ جزئيّة × HI لا غلّة ⇒
    # لا رقم غلّة ولا «الإجراء يرفع المحصول». المقارنة المائيّة حتّى تاريخ المحاكاة تبقى.
    a_yield = action.get("simulation", {}).get("yield_t_ha") if season["complete"] else None
    s_yield = scenario.get("simulation", {}).get("yield_t_ha") if season["complete"] else None
    a_applied = action.get("water_balance", {}).get("irrigation_applied_mm")
    s_applied = scenario.get("water_balance", {}).get("irrigation_applied_mm")

    # الطرح على الماء **المطبَّق** — المقدار المتجانس الوحيد بين الفرعين. لا يُقَصّ
    # عند الصفر: نسبة أقلّ تُشغّل عتبة الإجهاد أكثر، فقد تُطبَّق كمّيّة أكبر إجمالاً؛
    # وقتها الجواب الصادق «زيادة» لا صفرٌ يُخفيها.
    water_saved = None
    direction = None
    if a_applied is not None and s_applied is not None:
        water_saved = round(a_applied - s_applied, 1)
        direction = (
            "reduction" if water_saved > 0 else ("increase" if water_saved < 0 else "unchanged")
        )

    # هل "الإجراء المقترَح" (الريّ) يُجدي؟ مُجدٍ إن رفع المحصول >2% فوق السيناريو.
    helps = None
    if a_yield is not None and s_yield is not None:
        helps = a_yield > s_yield * 1.02

    resolution = action.get("parameter_resolution") or {}
    degraded = bool(resolution.get("degraded"))
    notes: list[str] = []
    if degraded:
        notes.append(
            "مُدخَل غير مُدرَج في جداول المحرّك؛ حُسِبت المحاكاة ببارامترات بديلة "
            f"(محصول: {action.get('resolved_crop')} · تربة: {action.get('resolved_soil_type')}) "
            "— الأرقام تخصّ البديل لا المُدخَل"
        )

    # G5: نَسَب الطقس يصل المستهلك. الفرعان يجلبان الطقس نفسه؛ يُعرَض نَسَب الإجراء،
    # والعلَم يُرفع إن استُكمِل أيّ يوم في أيّ فرع.
    weather_provenance = action.get("weather_provenance")
    gap_filled_days = max(
        int(((r.get("weather_provenance") or {}).get("gap_filled_days")) or 0)
        for r in (action, scenario)
    )
    weather_gap_filled = gap_filled_days > 0
    if weather_gap_filled:
        notes.append(
            f"{gap_filled_days} يوماً من الطقس غير مرصود واستُكمِل بالاستيفاء الخطّيّ — "
            "الأرقام تقديريّة جزئيّاً"
        )
    if not season["complete"]:
        notes.append(
            f"الموسم لم يكتمل (تقدّم {season['progress_pct']}٪ حتّى {season['simulated_through']}) "
            "— لا رقم غلّة؛ أرقام الماء حتّى ذلك التاريخ فقط"
        )
    note_ar = " · ".join(notes) or None

    return {
        "field_id": req.field_id,
        "available": True,
        # محاكاة فرز بنموذج RUE غير معايَر — لا تنبّؤ غلّة ولا رصد.
        "simulated": True,
        "calibrated": False,
        "model_role": "screening_only",
        "model": action.get("model"),
        "season_complete": season["complete"],
        "progress_pct": season["progress_pct"],
        "simulated_through": season["simulated_through"],
        "harvest_date": action.get("harvest_date") if season["complete"] else None,
        "yield_withheld_reason": None if season["complete"] else "season_incomplete",
        # مقارنة ريّ عامّة (ريّ كامل مقابل السيناريو) — ليست محاكاةً لإجراءٍ اختاره قرار.
        "comparison_kind": "generic_irrigation_scenario",
        "selected_action": None,
        "selected_action_simulated": False,
        "scenario": req.scenario,
        "scenario_irrigation_fraction": scenario_fraction,
        "action_irrigation_fraction": ACTION_IRRIGATION_FRACTION,
        # خطّ الأساس = السيناريو المطلوب؛ الإجراء = الريّ الموصى به (قيمتان متمايزتان
        # حتّى تكون recommended_action_helps مقارنةً فعليّةً لا قيمةً بنفسها).
        "baseline_yield_t_ha": s_yield,  # خطّ الأساس (السيناريو) — توافق خلفيّ
        "no_action_yield_t_ha": s_yield,  # مرادف صريح لخطّ الأساس (توافق خلفي)
        "scenario_yield_t_ha": s_yield,  # الاسم الصريح للمقدار نفسه
        "action_yield_t_ha": a_yield,  # الإجراء المقترَح (الريّ الموصى به)
        "action_irrigation_applied_mm": a_applied,
        "scenario_irrigation_applied_mm": s_applied,
        "water_saved_mm": water_saved,
        "water_saved_basis": "irrigation_applied_mm",
        "water_use_direction": direction,
        "recommended_action_helps": helps,
        "parameter_resolution": resolution,
        "parameter_source": action.get("parameter_source"),
        "degraded": degraded,
        "weather_provenance": weather_provenance,
        # مصدر الطقس كما سمّاه المحرّك (اختياريّ؛ None إن لم يُسمِّه) — يعرضه العميل مع النجاح.
        "data_source": action.get("data_source"),
        "weather_gap_filled": weather_gap_filled,
        "note_ar": note_ar,
    }


def _season_status(*arms: dict) -> dict[str, Any]:
    """اكتمال الموسم في الفرعين معاً: ``progress_pct`` ≥ 100 في كلٍّ منهما (غيابه = غير مكتمل).

    المحرّك يقصّ الموسم عند اليوم ويُعيد ``yield_t_ha`` مع ذلك. ``progress_pct`` كان يسقط هنا
    فتُعرَض غلّةٌ لموسمٍ لم ينته، وتقول البطاقة «الإجراء يرفع المحصول >2%»."""
    progress = [(arm.get("simulation") or {}).get("progress_pct") for arm in arms]
    known = [float(p) for p in progress if isinstance(p, int | float)]
    complete = len(known) == len(arms) and all(p >= 100 for p in known)
    return {
        "complete": complete,
        "progress_pct": min(known) if known else None,
        "simulated_through": arms[0].get("simulation_end_date") if arms else None,
    }
