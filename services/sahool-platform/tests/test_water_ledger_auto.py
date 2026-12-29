"""WATER-LEDGER-AUTO — منطق التراكم اليوميّ النقيّ (FAO-56) بلا قاعدة.

يثبت: التراكم Dr_t = clamp(Dr_prev + ETc − P_eff − I, 0, TAW)، والافتراضات
المُعلَنة (bootstrap / قصّ قيد سابق شاذّ / ريّ غير مُقاس / سقف TAW)، وسيادة
القيد اليدويّ، ورفض المدخلات الفاسدة.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from api.water_balance import _effective_rain
from api.water_ledger_auto import (
    AUTO_CREATED_BY,
    CONFIDENCE_AUTO,
    CONFIDENCE_BOOTSTRAP,
    compute_daily_ledger_entry,
    manual_entry_takes_precedence,
)

#: جذرُ المستودع — تُقرأ منه شيفرةُ المُستدعي (مسارٌ مجمَّد لا يُستورَد هنا).
ROOT = Path(__file__).resolve().parents[3]


def test_daily_accumulation_matches_fao56_identity():
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=40.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=6.0,
        kc=1.15,
        rain_mm=2.0,
        irrigation_mm=10.0,
    )
    etc = round(1.15 * 6.0, 2)
    expected = 40.0 + etc - _effective_rain(2.0) - 10.0
    assert entry["etc_mm"] == etc
    assert entry["depletion_mm"] == round(expected, 2)
    assert entry["bootstrap"] is False
    assert entry["confidence"] == CONFIDENCE_AUTO
    assert entry["notes"] == ["daily_rain_using_monthly_scs"]
    assert entry["decision"] == "auto:daily_rain_using_monthly_scs"


def test_bootstrap_is_declared_with_lower_confidence():
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=None,
        taw_mm=100.0,
        raw_mm=50.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
    )
    assert entry["bootstrap"] is True
    assert entry["confidence"] == CONFIDENCE_BOOTSTRAP
    assert "bootstrap_assumed_field_capacity" in entry["notes"]
    # اليوم الأوّل من Dr=0: الاستنزاف = ETc فقط.
    assert entry["depletion_mm"] == 5.0


def test_depletion_clamps_at_zero_and_taw_with_declared_flags():
    # ريّ غزير يدفع الحساب تحت الصفر ⇒ يُقصّ إلى 0 (لا استنزاف سالب).
    wet = compute_daily_ledger_entry(
        prev_depletion_mm=10.0,
        taw_mm=100.0,
        raw_mm=50.0,
        et0_mm=4.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=60.0,
    )
    assert wet["depletion_mm"] == 0.0
    assert wet["deficit_mm"] == 0.0

    # جفاف يتجاوز السعة ⇒ سقف TAW مع علم مُعلَن (إجهاد فوق المتاح لا يُخفى).
    dry = compute_daily_ledger_entry(
        prev_depletion_mm=118.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=8.0,
        kc=1.2,
        rain_mm=0.0,
        irrigation_mm=0.0,
    )
    assert dry["depletion_mm"] == 120.0
    assert "depletion_capped_at_taw" in dry["notes"]
    assert dry["deficit_mm"] == 60.0
    # طلبٌ فوق الماء الباقي: الرقمُ حدٌّ لا ميزانٌ مُغلَق، فلا يحمل ثقةَ يومٍ كامل.
    assert dry["confidence"] == CONFIDENCE_BOOTSTRAP


def test_out_of_range_previous_entry_is_clamped_and_declared():
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=500.0,  # قيد يدويّ قديم شاذّ فوق TAW
        taw_mm=100.0,
        raw_mm=50.0,
        et0_mm=0.0001,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
    )
    assert "previous_depletion_clamped" in entry["notes"]
    assert entry["depletion_mm"] <= 100.0


def test_untracked_irrigation_volume_is_flagged_not_fabricated():
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        taw_mm=100.0,
        raw_mm=50.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        irrigation_volume_untracked=True,
    )
    assert "irrigation_volume_untracked" in entry["notes"]
    assert "irrigation_volume_untracked" in entry["decision"]


def test_invalid_inputs_are_rejected_not_guessed():
    with pytest.raises(ValueError):
        compute_daily_ledger_entry(
            prev_depletion_mm=0.0,
            taw_mm=0.0,
            raw_mm=0.0,
            et0_mm=5.0,
            kc=1.0,
            rain_mm=0.0,
            irrigation_mm=0.0,
        )
    with pytest.raises(ValueError):
        compute_daily_ledger_entry(
            prev_depletion_mm=0.0,
            taw_mm=100.0,
            raw_mm=50.0,
            et0_mm=-1.0,
            kc=1.0,
            rain_mm=0.0,
            irrigation_mm=0.0,
        )


def test_manual_entry_precedence():
    assert manual_entry_takes_precedence("haithm") is True
    assert manual_entry_takes_precedence(AUTO_CREATED_BY) is False
    assert manual_entry_takes_precedence(None) is False


def test_worker_kind_is_wired():
    """العامل مُسجَّل في phase_runtime_workers (kind + CLI) — حارس توصيل ساكن."""
    from pathlib import Path

    src = (Path(__file__).parents[1] / "api" / "phase_runtime_workers.py").read_text()
    assert "async def run_water_ledger_once" in src
    assert '"water_ledger": run_water_ledger_once' in src
    assert "WATER_LEDGER_AUTO_ENABLED" in src
    assert "manual_entry_takes_precedence" in src
    compose = (Path(__file__).parents[3] / "docker-compose.v9.yml").read_text()
    assert "sahool-water-ledger-worker:" in compose
    assert "- water_ledger" in compose


def test_missing_precipitation_is_a_declared_assumption_not_a_silent_zero():
    """هطول مفقود ⇒ يُفترَض 0mm بعلم مُعلَن precipitation_assumed_zero (لا تعبئة صامتة)."""
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=10.0,
        taw_mm=100.0,
        raw_mm=50.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        rain_assumed_zero=True,
    )
    assert "precipitation_assumed_zero" in entry["notes"]
    assert "precipitation_assumed_zero" in entry["decision"]
    assert entry["effective_rain_mm"] == 0.0


def test_measured_rain_does_not_flag_assumption():
    """هطول مقيس (بما فيه 0 مقيس) ⇒ لا علم افتراض (الافتراضيّ False)."""
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=10.0,
        taw_mm=100.0,
        raw_mm=50.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
    )
    assert "precipitation_assumed_zero" not in entry["notes"]
    assert entry["notes"] == []
    assert entry["decision"] == "auto:daily_balance"


def test_worker_distinguishes_missing_precip_from_measured_zero():
    """الحارس الساكن: العامل يميّز الهطول المفقود عن 0 المقيس ويمرّر العلم."""
    from pathlib import Path

    src = (Path(__file__).parents[1] / "api" / "phase_runtime_workers.py").read_text()
    assert "rain_assumed_zero = _precip is None" in src
    assert "rain_assumed_zero=rain_assumed_zero" in src


# ── `UNRECORDED-IRRIGATION-READ-AS-ZERO-APPLIED-WATER-01` — الثقةُ تتبع ما افتُرِض ──


def test_untracked_irrigation_volume_does_not_carry_full_confidence():
    """**العطلُ بعينه:** قيدٌ يُقرّ أنّ حجمَ الريّ مجهول ثمّ يُعلِن ثقةَ يومٍ مقيس.

    الملاحظةُ كانت تُكتب في `notes` ولا يسمعها شيء — ومَن يقرأ الصفَّ يرى `0.7`،
    أي الرقمَ نفسَه ليومٍ قِيست مدخلاتُه كلُّها.
    """
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        irrigation_volume_untracked=True,
    )
    assert "irrigation_volume_untracked" in entry["notes"]
    assert entry["bootstrap"] is False, "المقدّمة: ليست حالةَ bootstrap"
    assert entry["confidence"] == CONFIDENCE_BOOTSTRAP, (
        "يومٌ حدُّ الريّ فيه مفترَضٌ لا مقيس خرج بثقةِ يومٍ مقيسٍ بالكامل"
    )


def test_missing_precipitation_does_not_carry_full_confidence():
    """الهطولُ **المفقود** (لا المقيسُ صفراً) افتراضٌ يُحيّز النتيجة في الاتّجاه نفسِه."""
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        rain_assumed_zero=True,
    )
    assert "precipitation_assumed_zero" in entry["notes"]
    assert entry["confidence"] == CONFIDENCE_BOOTSTRAP


def test_a_measured_dry_day_keeps_full_confidence():
    """**الشاهدُ الإيجابيّ — وبدونه يصير الخفضُ بوّابةً لا تُغلَق بعملٍ صحيح.**

    المُستدعي يفرّق «هطولٌ مقيسٌ = صفر» عن «هطولٌ مفقود» (`_precip is None`). فيومٌ
    جافٌّ **مقيس** بلا ريّ مدخلاتُه كلُّها معلومة، ويجب أن يبقى `CONFIDENCE_AUTO` —
    وإلّا انخفضت ثقةُ أكثر الأيّام بلا سبب وصار الرقمُ بلا معنى.
    """
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
    )
    assert entry["notes"] == []
    assert entry["confidence"] == CONFIDENCE_AUTO


def test_the_two_assumptions_bias_depletion_upward_not_symmetrically():
    """**لماذا الخفضُ مستحقّ:** الافتراضان يرفعان الاستنزاف، فيدفعان نحو ريٍّ زائد.

    حيازةٌ في اتّجاهٍ معروف لا ضجيجٌ متماثل — ولذلك لا يكفي أن تُكتَب ملاحظةٌ نصّيّة.
    """
    base = dict(prev_depletion_mm=30.0, taw_mm=200.0, raw_mm=100.0, et0_mm=5.0, kc=1.0, rain_mm=8.0)
    truthful = compute_daily_ledger_entry(**base, irrigation_mm=12.0)
    untracked = compute_daily_ledger_entry(
        **base, irrigation_mm=0.0, irrigation_volume_untracked=True
    )
    assert untracked["depletion_mm"] > truthful["depletion_mm"], (
        "ريٌّ غيرُ مُقاسٍ يجب أن يُنتِج استنزافاً أعلى — وهو اتّجاه الضرر"
    )
    dry = compute_daily_ledger_entry(**{**base, "rain_mm": 0.0}, irrigation_mm=12.0)
    assert dry["depletion_mm"] > truthful["depletion_mm"]


def test_confidence_is_derived_from_the_notes_not_from_a_second_list():
    """قائمتان تنحرفان: علَمٌ يُضاف إلى `notes` ولا يُحدَّث معه شرطُ الثقة يبيت صامتاً."""
    import inspect

    from api import water_ledger_auto as mod

    source = inspect.getsource(mod.compute_daily_ledger_entry)
    assert "_BIASING_ASSUMPTIONS.intersection(notes)" in source, (
        "الثقةُ لا تُشتقّ من `notes` — فأيُّ علَمٍ جديدٍ لن يُخفّضها"
    )
    assert mod._BIASING_ASSUMPTIONS <= {
        "irrigation_volume_untracked",
        "precipitation_assumed_zero",
        "irrigation_unobserved",
        "et0_reference_unavailable",
        "root_zone_texture_fallback",
        "irrigation_unknown_inherited",
        "missing_days_consumption_estimated",
        "missing_days_irrigation_unobserved",
        "missing_days_irrigation_volume_untracked",
        # emitted through ``calibrated_sensor_notes`` (water_ledger_inputs)
        "calibrated_day_rain_unknown",
        "depletion_capped_at_taw",
    }, "علَمٌ في المجموعة لا تُصدِره الدالّة — حراسةٌ على لا شيء"


# ── `irrigation_unobserved`: «لم يُرصَد سجلٌّ» ≠ «لم يُروَ» ──────────────────────


def test_no_irrigation_row_is_unobserved_not_a_measured_zero():
    """**العطلُ الأصليّ:** صفرُ صفوفٍ كان يدخل الميزانَ ريّاً مقداره صفرٌ مقيس.

    والصادقُ «لم يُرصَد له سجلُّ ريّ» — صحيحةٌ للحقل المطريّ وللمرويّ من بئرٍ بلا
    تسجيل معاً. فلا يُخترَع تمييزٌ لا تسنده البيانات، ولا يُدَّعى قياسٌ لم يقع.
    """
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        irrigation_unobserved=True,
    )
    assert "irrigation_unobserved" in entry["notes"]
    assert entry["confidence"] == CONFIDENCE_BOOTSTRAP


def test_the_ledger_is_still_written_for_an_unobserved_day():
    """**لا يُحرَم الحقلُ المطريُّ الصادقُ من ميزانه** — إلغاءُ اليوم عطلٌ معاكسُ الاتّجاه.

    القيدُ يبقى **أدنى تقديرٍ للماء المضاف**: يُحسَب ويُكتَب، وتُخفَّض ثقتُه فقط.
    """
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        irrigation_unobserved=True,
    )
    assert entry["depletion_mm"] == 35.0, "حسابُ اليوم أُلغي بدل أن تُخفَّض ثقتُه"
    assert entry["etc_mm"] == 5.0


def test_unobserved_and_untracked_are_distinct_claims():
    """**العلَمان يقولان شيئين مختلفين، ودمجُهما يُفقِد التشخيص.**

    `untracked` = صفٌّ **موجود** بحجمٍ غائب (رُصد ريٌّ، جُهِل مقدارُه).
    `unobserved` = **لا صفَّ أصلاً** (لم يُرصَد شيء). شرطُ الأوّل
    `COUNT(*) FILTER (WHERE volume_mm IS NULL)` لا يتحقّق أبداً بلا صفّ — ولهذا
    بالذات لم يكن العطلُ مغطّى.
    """
    untracked = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        irrigation_volume_untracked=True,
    )
    unobserved = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        irrigation_unobserved=True,
    )
    assert untracked["notes"] == ["irrigation_volume_untracked"]
    assert unobserved["notes"] == ["irrigation_unobserved"]
    assert untracked["decision"] != unobserved["decision"], (
        "القراران متطابقان — فُقِد التمييزُ بين «سجلٌّ بلا حجم» و«لا سجلَّ أصلاً»"
    )


def test_a_measured_irrigation_run_keeps_full_confidence():
    """**الشاهدُ الإيجابيّ:** يومٌ له صفُّ ريٍّ بحجمٍ مقيس يبقى `CONFIDENCE_AUTO`.

    بدونه يصير كلُّ يومٍ منخفضَ الثقة، فيفقد الرقمُ معناه — وهي «بوّابةٌ لا تُغلَق
    بعملٍ صحيح».
    """
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=12.0,
    )
    assert entry["notes"] == []
    assert entry["confidence"] == CONFIDENCE_AUTO


def test_the_worker_derives_unobserved_from_a_row_count_not_from_the_sum():
    """`SUM(volume_mm)=0` يقع أيضاً على صفوفٍ حجمُها صفرٌ مقيس — فلا يصلح شرطاً.

    الشرطُ الصحيح `COUNT(*)`؛ ويُقرأ من المصدر لأنّ المُستدعي في مسارٍ مجمَّد.
    """
    source = (ROOT / "services/sahool-platform/api/phase_runtime_workers.py").read_text(
        encoding="utf-8"
    )
    assert "COUNT(*) AS runs" in source, "العدّادُ غائبٌ عن الاستعلام"
    assert 'irrigation_unobserved=not int(irr["runs"] or 0)' in source, (
        "العلَمُ لا يُشتقّ من عدد الصفوف"
    )


# ─── D07/D08 من التدقيق الموحَّد (2026-09-22) ─────────────────────────────────


def _ok(**kw):
    base = dict(
        prev_depletion_mm=10.0,
        taw_mm=100.0,
        raw_mm=50.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=2.0,
        irrigation_mm=0.0,
    )
    base.update(kw)
    return base


@pytest.mark.parametrize("rain", [0, 1, 10, 50, 74.99, 75, 100, 150, 249.99, 250, 250.01, 500])
def test_effective_rain_never_exceeds_the_rain_that_fell(rain):
    """D07 — **ماءٌ من العدم.** الفعّالُ لا يتجاوز المدخلَ في أيّ نقطة.

    كان الحدُّ `75` والثابتُ `92.5`، وكلاهما محرَّفٌ عن USDA-SCS. فـ`75` مم تُرجِع
    **`100`** مم «فعّالة»، و`100` تُرجِع `102.5`. والمطرُ الفعّال يُطرَح من الاحتياج،
    فمُبالَغُه يُنقِص الاستنزافَ ⇒ **ريٌّ دون الحاجة**.
    """
    assert _effective_rain(rain) <= rain + 1e-9, f"مطرٌ فعّالٌ يتجاوز المدخل عند {rain}"


def test_effective_rain_is_continuous_at_the_scs_breakpoint():
    """والقفزةُ زالت لأنّ الحدَّ صار حيث تتّصل الصيغةُ بالبناء لا حيث اتُّفِق.

    كانت القفزةُ عند `75` تساوي **٣٤.٠١ مم**. وعند `250` يُعطي الفرعان `150.0`
    كلاهما — فالاتّصالُ خاصّيّةُ الصيغة. ولم يُقَصَّ الناتجُ عند المدخل: القصُّ
    كان سيُخفي الفرعَ المحرَّفَ ويُبقي القفزةَ تحت غطاء.
    """
    left = _effective_rain(249.999999)
    right = _effective_rain(250.000001)
    assert abs(right - left) < 1e-4, f"قفزةٌ عند الحدّ: {abs(right - left)}"
    assert _effective_rain(250) == pytest.approx(150.0)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("field", ["taw_mm", "et0_mm", "kc", "rain_mm", "irrigation_mm", "raw_mm"])
def test_a_non_finite_input_is_rejected_not_turned_into_a_plausible_number(field, bad):
    """D08 — كلُّ مقارنةٍ مع `NaN` تُرجِع `False`، فكان يمرّ من كلّ الحُرّاس.

    المقيس: `et0_mm=NaN` أنتج نواتجَ `NaN` **بثقة 0.7**، و`Infinity` أنتج `ETc`
    غيرَ منتهٍ ثمّ قُصَّ الاستنزافُ عند `TAW` — برقم الثقة نفسِه. فالحالةُ غيرُ
    المعرَّفةِ كانت تُحوَّل إلى قيمةٍ **تبدو صحيحة**.
    """
    with pytest.raises(ValueError):
        compute_daily_ledger_entry(**_ok(**{field: bad}))


def test_a_boolean_is_not_accepted_where_a_measurement_is_required():
    """و`True` عددٌ في بايثون، فـ`kc=True` كان يُحسَب `ETc = et0 × 1` صامتاً."""
    with pytest.raises(ValueError):
        compute_daily_ledger_entry(**_ok(kc=True))


def test_raw_above_taw_is_rejected_as_an_inverted_capacity_relation():
    """RAW جزءٌ من TAW بالتعريف؛ انقلابُهما يجعل عتبةَ الريّ فوق السعة كلّها."""
    with pytest.raises(ValueError):
        compute_daily_ledger_entry(**_ok(raw_mm=120.0, taw_mm=100.0))


def test_a_sound_day_still_computes_after_the_new_guards():
    """والاتّجاه الآخر: يومٌ سليمٌ يمرّ — وإلّا كان العلاجُ تعطيلَ الدفتر."""
    out = compute_daily_ledger_entry(**_ok())
    assert out["confidence"] == CONFIDENCE_AUTO
    assert out["etc_mm"] == pytest.approx(5.0)


# ── `applied_water_status`: القيدُ يُسمّي حالةَ الريّ لا يكتفي بخفض الثقة ─────────────
#
# بقيّةُ `UNRECORDED-IRRIGATION-READ-AS-ZERO-APPLIED-WATER-01` بعد #1070: الثقةُ هبطت
# رقماً ولا يقول القيدُ لمستهلكه **لماذا** — فالجسرُ المحكوم كان يُنفِّذ آليّاً عجزاً
# بُنِي على ريٍّ قُرِئ صفراً لأنّه مجهول. هذان الشاهدان على القيد نفسِه، وشاهدا الجسر
# والتوصية في ملفّيهما.


@pytest.mark.unit
def test_a_field_without_irrigation_rows_declares_applied_water_unrecorded():
    """صفرُ صفوفٍ ⇒ ``applied_water_status == "unrecorded"`` — لا ريٌّ مقيسٌ صفراً صامتاً."""
    from api.water_ledger_auto import APPLIED_WATER_UNRECORDED

    entry = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        irrigation_unobserved=True,
    )
    assert entry["applied_water_status"] == APPLIED_WATER_UNRECORDED, (
        "القيدُ لا يُسمّي أنّ الريَّ مجهول — يقرؤه المستهلكُ ريّاً صفريّاً مقيساً"
    )
    assert entry["confidence"] < CONFIDENCE_AUTO


@pytest.mark.unit
def test_completed_runs_summing_to_n_keep_the_numeric_balance_and_read_recorded():
    """الاتّجاهُ الآخر: ريّاتٌ مكتملةٌ مجموعُها N تبقى معادلةً رقميّةً كما كانت تماماً."""
    from api.water_ledger_auto import APPLIED_WATER_RECORDED

    entry = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=12.0,
    )
    assert entry["depletion_mm"] == 23.0  # 30 + 5 − 0 − 12
    assert entry["applied_water_status"] == APPLIED_WATER_RECORDED
    assert entry["confidence"] == CONFIDENCE_AUTO
    untracked = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        taw_mm=120.0,
        raw_mm=60.0,
        et0_mm=5.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        irrigation_volume_untracked=True,
    )
    assert untracked["applied_water_status"] == "volume_untracked"


@pytest.mark.unit
def test_stored_decision_round_trips_to_the_same_applied_water_status():
    """مستهلكو الدفتر يقرؤون عمودَ ``decision`` المخزَّن — يجب أن يعيد الحالةَ نفسَها."""
    from api.water_ledger_auto import applied_water_status, ledger_notes_from_decision

    for kw in ({"irrigation_unobserved": True}, {"irrigation_volume_untracked": True}, {}):
        entry = compute_daily_ledger_entry(
            prev_depletion_mm=30.0,
            taw_mm=120.0,
            raw_mm=60.0,
            et0_mm=5.0,
            kc=1.0,
            rain_mm=0.0,
            irrigation_mm=0.0 if kw else 12.0,
            **kw,
        )
        notes = ledger_notes_from_decision(entry["decision"])
        assert notes == entry["notes"]
        assert applied_water_status(notes) == entry["applied_water_status"]
    # قيدٌ يدويٌّ/قديم لا يُدَّعى عنه ما لم يُعلِنه.
    assert ledger_notes_from_decision("manual: farmer log") is None
    assert ledger_notes_from_decision(None) is None


# ── شرطُ الإغلاق (أ): المجهولُ ≠ الصفر، صريحاً ومورَّثاً ────────────────────────────
#
# الخطوةُ الجزئيّة سمّت حالةَ الماء المضاف ليومٍ واحد. وبقي: (١) لا علَمَ صريحٌ يقول إنّ
# الاستنزافَ **حدٌّ أعلى** لا تقدير؛ (٢) العلَمُ يوميٌّ لا يرث — يومٌ مُسجَّلٌ فوق أيّامٍ بلا
# سجلّ يعود «مُسجَّلاً» واستنزافُه الموروث مبنيٌّ على ريٍّ مجهول.

_SOUND = dict(taw_mm=120.0, raw_mm=60.0, et0_mm=5.0, kc=1.0, rain_mm=0.0)


@pytest.mark.unit
def test_unobserved_irrigation_is_explicitly_unknown_and_depletion_an_upper_bound():
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=30.0, irrigation_mm=0.0, irrigation_unobserved=True, **_SOUND
    )
    assert entry["irrigation_known"] is False
    assert entry["depletion_is_upper_bound"] is True
    recorded = compute_daily_ledger_entry(prev_depletion_mm=30.0, irrigation_mm=12.0, **_SOUND)
    assert recorded["irrigation_known"] is True
    assert recorded["depletion_is_upper_bound"] is False


@pytest.mark.unit
def test_a_zero_upper_bound_is_exact_not_a_bound():
    """حدٌّ أعلى صفر ⇒ الحقيقيّ ∈ [0, 0]: مضبوطٌ ولو جُهِل الريّ."""
    entry = compute_daily_ledger_entry(
        prev_depletion_mm=0.0,
        irrigation_mm=0.0,
        irrigation_unobserved=True,
        **{**_SOUND, "rain_mm": 40.0},
    )
    assert entry["depletion_mm"] == 0.0
    assert entry["irrigation_known"] is False
    assert entry["depletion_is_upper_bound"] is False


@pytest.mark.unit
def test_a_recorded_day_inherits_unknown_applied_water_from_yesterday():
    """ريّةٌ مسجّلةٌ اليوم لا تغسل استنزافاً موروثاً بُنِي على ريٍّ مجهول."""
    from api.water_ledger_auto import APPLIED_WATER_INHERITED_UNKNOWN

    entry = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        irrigation_mm=12.0,
        prev_applied_water_status="unrecorded",
        **_SOUND,
    )
    assert entry["depletion_mm"] == 23.0  # الحسابُ نفسُه — الإعلانُ هو ما تغيّر
    assert "irrigation_unknown_inherited" in entry["notes"]
    assert entry["applied_water_status"] == APPLIED_WATER_INHERITED_UNKNOWN
    assert entry["irrigation_known"] is False
    assert entry["depletion_is_upper_bound"] is True
    assert entry["confidence"] == CONFIDENCE_BOOTSTRAP


@pytest.mark.unit
def test_the_inheritance_breaks_at_an_exact_zero_and_at_an_undeclared_caller():
    after_zero = compute_daily_ledger_entry(
        prev_depletion_mm=0.0,
        irrigation_mm=12.0,
        prev_applied_water_status="unrecorded",
        **_SOUND,
    )
    assert after_zero["applied_water_status"] == "recorded"
    assert after_zero["confidence"] == CONFIDENCE_AUTO
    # المُستدعي الذي لا يُعلِن حالةَ الأمس (العاملُ المجمَّد اليوم) لا يتغيّر مخرَجُه.
    undeclared = compute_daily_ledger_entry(prev_depletion_mm=30.0, irrigation_mm=12.0, **_SOUND)
    assert undeclared["notes"] == []
    assert undeclared["confidence"] == CONFIDENCE_AUTO
    # والتهيئةُ بدايةُ سلسلة: لا أمسَ يُورَّث منه.
    boot = compute_daily_ledger_entry(
        prev_depletion_mm=None,
        irrigation_mm=12.0,
        prev_applied_water_status="unrecorded",
        **_SOUND,
    )
    assert "irrigation_unknown_inherited" not in boot["notes"]


@pytest.mark.unit
def test_the_inherited_flag_round_trips_through_the_stored_decision():
    from api.water_ledger_auto import applied_water_status, ledger_notes_from_decision

    entry = compute_daily_ledger_entry(
        prev_depletion_mm=30.0,
        irrigation_mm=12.0,
        prev_applied_water_status="volume_untracked",
        **_SOUND,
    )
    notes = ledger_notes_from_decision(entry["decision"])
    assert applied_water_status(notes) == "inherited_unknown"


def _row(depletion, decision):
    return {"depletion_mm": depletion, "decision": decision}


@pytest.mark.unit
@pytest.mark.parametrize(
    "rows,expected",
    [
        ([], None),
        ([_row(40.0, "manual: farmer")], None),
        ([_row(40.0, "auto:irrigation_unobserved")], "unrecorded"),
        # مُسجَّلٌ حتّى التهيئة بريٍّ مقيس ⇒ مُسجَّل.
        (
            [_row(40.0, "auto:daily_balance"), _row(30.0, "auto:bootstrap_assumed_field_capacity")],
            "recorded",
        ),
        # مُسجَّلٌ فوق يومٍ بلا سجلّ ⇒ موروث.
        (
            [
                _row(40.0, "auto:daily_balance"),
                _row(45.0, "auto:irrigation_unobserved"),
                _row(30.0, "auto:bootstrap_assumed_field_capacity"),
            ],
            "inherited_unknown",
        ),
        # تهيئةٌ ريُّها نفسُه مجهول ⇒ موروث.
        (
            [
                _row(40.0, "auto:daily_balance"),
                _row(30.0, "auto:bootstrap_assumed_field_capacity;irrigation_unobserved"),
            ],
            "inherited_unknown",
        ),
        # استنزافٌ صفرٌ بين اليومين ⇒ مرساةٌ مضبوطة تقطع الإرث.
        (
            [
                _row(40.0, "auto:daily_balance"),
                _row(0.0, "auto:irrigation_unobserved"),
                _row(50.0, "auto:irrigation_unobserved"),
            ],
            "recorded",
        ),
        # قيدٌ يدويٌّ بينهما ⇒ بدايةُ سلسلة (الإنسانُ سيّد الدفتر).
        (
            [
                _row(40.0, "auto:daily_balance"),
                _row(35.0, "manual: probe"),
                _row(50.0, "auto:irrigation_unobserved"),
            ],
            "recorded",
        ),
        # A person's note on a day without a balance is no beginning: the unknown stays.
        (
            [
                _row(40.0, "auto:daily_balance"),
                _row(None, "looks dry"),
                _row(50.0, "auto:irrigation_unobserved"),
            ],
            "inherited_unknown",
        ),
        # Nor is a start the worker assumed on a day whose balance was cleared since.
        (
            [
                _row(40.0, "auto:daily_balance"),
                _row(None, "auto:bootstrap_assumed_field_capacity"),
                _row(50.0, "auto:irrigation_unobserved"),
            ],
            "inherited_unknown",
        ),
        (
            [
                _row(0.0, "auto:daily_balance"),
                _row(None, "looks wet"),
                _row(50.0, "auto:depletion_direction_unknown"),
            ],
            "inherited_unknown",
        ),
        # What the worker's own notes left unknown stays unknown after its balance was cleared.
        (
            [
                _row(40.0, "auto:daily_balance"),
                _row(None, "auto:irrigation_unobserved"),
                _row(50.0, "manual: probe"),
            ],
            "inherited_unknown",
        ),
        (
            [
                _row(0.0, "auto:daily_balance"),
                _row(None, "auto:depletion_direction_unknown"),
                _row(50.0, "manual: probe"),
            ],
            "inherited_unknown",
        ),
        # A cleared day that knew its water hides nothing of the person's balance before it.
        (
            [
                _row(40.0, "auto:daily_balance"),
                _row(None, "auto:daily_balance"),
                _row(50.0, "manual: probe"),
            ],
            "recorded",
        ),
        # The latest balance speaks, not a day noted after it that has none.
        (
            [
                _row(None, "looks dry"),
                _row(40.0, "auto:daily_balance"),
                _row(50.0, "manual: probe"),
            ],
            "recorded",
        ),
        # A start on a cleared day does not make the zero after it exact.
        (
            [
                _row(0.0, "auto:daily_balance"),
                _row(None, "auto:bootstrap_assumed_field_capacity"),
                _row(30.0, "auto:depletion_direction_unknown"),
            ],
            "inherited_unknown",
        ),
        # نفادُ النافذة بلا مرساة ⇒ لا دليلَ على بدايةٍ معلومة.
        ([_row(40.0, "auto:daily_balance"), _row(35.0, "auto:daily_balance")], "inherited_unknown"),
    ],
)
def test_the_ledger_chain_status_walks_back_to_an_anchor(rows, expected):
    from api.water_ledger_auto import ledger_chain_applied_water_status

    assert ledger_chain_applied_water_status(rows) == expected


@pytest.mark.unit
@pytest.mark.parametrize("start", ["none", "person", "bootstrap", "reading"])
def test_a_zero_over_an_unknown_direction_is_exact_only_above_a_start_of_its_own(start):
    from datetime import UTC, datetime

    from api.water_ledger_auto import ledger_chain_applied_water_status
    from api.water_ledger_inputs import MeasuredStart

    note = MeasuredStart(4.0, 2.0, datetime(2026, 12, 1, tzinfo=UTC), "probe-1").note()
    between = {
        "none": "auto:daily_balance",
        "person": "manual: probe",
        "bootstrap": "auto:bootstrap_assumed_field_capacity",
        "reading": f"auto:prior_depletion_from_calibrated_sensor;{note}",
    }[start]
    rows = [
        _row(0.0, "auto:daily_balance"),
        _row(10.0, between),
        _row(30.0, "auto:depletion_direction_unknown"),
    ]
    expected = "inherited_unknown" if start == "none" else "recorded"
    assert ledger_chain_applied_water_status(rows) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("before", "entry", "drier"),
    [
        (None, {"irrigation_mm": 2.0}, False),
        ({"irrigation_mm": 12.0}, {"irrigation_mm": 2.0}, True),
        ({"irrigation_mm": 12.0}, {"irrigation_mm": 12.0}, False),
        ({}, {"irrigation_mm": 2.0}, False),
        ({"rain_mm": 12.0}, {"rain_mm": None}, True),
        ({"rain_mm": 12.0}, {"irrigation_mm": 2.0}, False),  # the rain was not sent
        ({"etc_mm": 5.0}, {"etc_mm": 6.0}, True),
        ({"etc_mm": 5.0}, {"etc_mm": None}, True),
        ({"etc_mm": 5.0}, {"etc_mm": 4.0}, False),
        ({"etc_mm": 5.0}, {"irrigation_mm": 2.0}, False),
        ({}, {"etc_mm": 5.0}, False),
    ],
)
def test_what_makes_a_day_drier(before, entry, drier):
    from api.water_ledger_compute import is_drier

    none = dict.fromkeys(("irrigation_mm", "rain_mm", "etc_mm"))
    stored = None if before is None else {**none, **before}
    assert is_drier(stored, {**none, **entry}, set(entry)) is drier


def test_water_ledger_network_calls_run_outside_any_transaction():
    """Review of the GUC fix: one transaction per field held the ledger row lock across HTTP.

    Weather, ET0 and the decision bridge are network calls. None of them may sit lexically
    inside an ``async with conn.transaction()`` block in ``run_water_ledger_once``; the
    tenant is re-bound at the start of each short transaction instead.
    """
    import ast

    src = (Path(__file__).resolve().parents[1] / "api" / "phase_runtime_workers.py").read_text(
        encoding="utf-8"
    )
    fn = next(
        n
        for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_water_ledger_once"
    )
    network = {
        "get_weather_forecast",
        "get_weather_historical",
        "get_et0_product",
        "process_water_deficit",
    }
    inside: list[str] = []
    transactions = 0
    for node in ast.walk(fn):
        if isinstance(node, ast.AsyncWith) and any(
            isinstance(i.context_expr, ast.Call)
            and isinstance(i.context_expr.func, ast.Attribute)
            and i.context_expr.func.attr == "transaction"
            for i in node.items
        ):
            transactions += 1
            body = ast.Module(body=node.body, type_ignores=[])
            calls = [c for c in ast.walk(body) if isinstance(c, ast.Call)]
            assert any(
                isinstance(c.func, ast.Name) and c.func.id == "_set_tenant" for c in calls
            ), "every water-ledger transaction must bind the tenant inside itself"
            inside += [
                c.func.id for c in calls if isinstance(c.func, ast.Name) and c.func.id in network
            ]
    assert transactions >= 2
    assert inside == [], f"network call inside a transaction: {inside}"


# ── GATE-01 batch 2 (2026-11-07): local day, skipped days, all fields ──────────────────────


def _day(**over):
    from api.water_ledger_auto import compute_daily_ledger_entry

    args = dict(
        prev_depletion_mm=10.0,
        taw_mm=100.0,
        raw_mm=50.0,
        et0_mm=5.0,
        kc=1.2,
        rain_mm=0.0,
        irrigation_mm=0.0,
    )
    args.update(over)
    return compute_daily_ledger_entry(**args)


def test_skipped_days_add_their_estimated_consumption_instead_of_dropping_it():
    """Three days without an entry used to lose ~3 x ETc. They are now estimated and declared."""
    same_day = _day()
    after_gap = _day(missing_prior_days=3)
    etc = 1.2 * 5.0
    assert after_gap["depletion_mm"] == round(same_day["depletion_mm"] + 3 * etc, 2)
    assert "missing_days_consumption_estimated" in after_gap["notes"]
    assert after_gap["confidence"] < same_day["confidence"]


def test_recorded_irrigation_in_the_gap_is_credited_and_capped_at_zero():
    credited = _day(missing_prior_days=2, missing_days_irrigation_mm=5.0)
    assert credited["depletion_mm"] == round(10.0 + 2 * 6.0 - 5.0 + 6.0, 2)
    flooded = _day(missing_prior_days=1, missing_days_irrigation_mm=500.0)
    assert flooded["depletion_mm"] == 6.0  # gap floored at field capacity, then today's ETc


def test_a_gap_never_pushes_depletion_beyond_taw():
    assert _day(missing_prior_days=365)["depletion_mm"] == 100.0


def test_bootstrap_ignores_the_gap_count():
    entry = _day(prev_depletion_mm=None, missing_prior_days=5)
    assert "missing_days_consumption_estimated" not in entry["notes"]
    assert entry["bootstrap"] is True


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("missing_prior_days", -1),
        ("missing_prior_days", True),
        ("missing_prior_days", 1.5),
        ("missing_days_irrigation_mm", -0.1),
        ("missing_days_irrigation_mm", float("nan")),
        ("missing_days_irrigation_mm", True),
    ],
)
def test_gap_inputs_are_validated(field, bad):
    good = {"missing_prior_days": 1, "missing_days_irrigation_mm": 0.0}
    with pytest.raises(ValueError):
        _day(**(good | {field: bad}))


def _worker_src() -> str:
    import inspect

    from api import phase_runtime_workers as mod

    return inspect.getsource(mod.run_water_ledger_once)


def test_the_worker_uses_the_local_field_day_not_the_utc_server_day():
    src = _worker_src()
    assert "today = _dt.date.today()" not in src, (
        "UTC/host-local date: the ledger day must be the field's local day (WATER_LEDGER_TIMEZONE)"
    )
    assert 'os.getenv("WATER_LEDGER_TIMEZONE", "Asia/Aden")' in src
    assert "_dt.datetime.now(ZoneInfo(ledger_tz)).date()" in src
    # irrigation is bucketed by the same calendar, not by the session's UTC date
    assert "started_at::date" not in src, (
        "casting timestamptz to date uses the session zone, not the ledger zone"
    )
    assert "(started_at AT TIME ZONE $3)::date = $2" in src


def test_the_worker_pages_through_every_field_instead_of_the_first_fifty():
    src = _worker_src()
    assert "SELECT DISTINCT ON (f.field_id)" in src
    assert "f.field_id > $2" in src
    assert "ORDER BY f.field_id" in src
    assert 'last_field_id = fields[-1]["field_id"]' in src
    assert "if len(fields) < batch_size:" in src


def test_the_worker_passes_the_gap_to_the_ledger():
    src = _worker_src()
    assert "missing_prior_days=missing_days" in src
    assert "missing_days_irrigation_mm=gap_irrigation_mm" in src
    assert '(today - prev["ledger_date"]).days - 1' in src


# ── Copilot review on #1342: per-day gap recurrence, gap uncertainty, forecast date ──


def _gap_entry(**over):
    kw = dict(
        prev_depletion_mm=10.0,
        taw_mm=100.0,
        raw_mm=50.0,
        et0_mm=6.0,
        kc=1.0,
        rain_mm=0.0,
        irrigation_mm=0.0,
        missing_prior_days=3,
    )
    kw.update(over)
    return compute_daily_ledger_entry(**kw)


def test_early_gap_irrigation_cannot_cancel_later_consumption():
    """Copilot's case: 30 mm on the first of three skipped days.

    Daily recurrence: 10+6-30 → 0, then 6, then 12, and today +6 ⇒ 18 mm. Clamping once after
    the sum gave 10+18-30 → 0 and today 6 mm, understating depletion by 12 mm.
    """
    entry = _gap_entry(missing_days_irrigation_mm=[30.0, 0.0, 0.0])
    assert entry["depletion_mm"] == 18.0


def test_a_gap_total_with_an_unknown_day_is_placed_first_so_it_never_understates():
    per_day_first = _gap_entry(missing_days_irrigation_mm=[30.0, 0.0, 0.0])
    total = _gap_entry(missing_days_irrigation_mm=30.0)
    late = _gap_entry(missing_days_irrigation_mm=[0.0, 0.0, 30.0])
    assert total["depletion_mm"] == per_day_first["depletion_mm"] == 18.0
    assert late["depletion_mm"] <= total["depletion_mm"]


def test_a_per_day_list_must_cover_every_skipped_day():
    import pytest

    with pytest.raises(ValueError):
        _gap_entry(missing_days_irrigation_mm=[1.0, 2.0])


def test_unknown_gap_irrigation_is_not_reported_as_recorded():
    """Today recorded, but a skipped day's irrigation unknown ⇒ the bridge must not auto-approve."""
    from api.water_ledger_auto import (
        APPLIED_WATER_RECORDED,
        APPLIED_WATER_UNRECORDED,
        APPLIED_WATER_VOLUME_UNTRACKED,
    )

    clean = _gap_entry(missing_days_irrigation_mm=[0.0, 5.0, 0.0])
    unobserved = _gap_entry(
        missing_days_irrigation_mm=[0.0, 5.0, 0.0], missing_days_irrigation_unobserved=True
    )
    untracked = _gap_entry(
        missing_days_irrigation_mm=[0.0, 5.0, 0.0], missing_days_irrigation_untracked=True
    )
    assert clean["applied_water_status"] == APPLIED_WATER_RECORDED
    assert unobserved["applied_water_status"] == APPLIED_WATER_UNRECORDED
    assert unobserved["irrigation_known"] is False
    assert untracked["applied_water_status"] == APPLIED_WATER_VOLUME_UNTRACKED
    assert untracked["confidence"] < 0.7


def test_gap_irrigation_by_day_marks_days_without_runs_and_untracked_volumes():
    import datetime as dt

    from api.water_ledger_auto import gap_irrigation_by_day

    d0 = dt.date(2026, 11, 1)
    rows = [
        {"d": dt.date(2026, 11, 2), "mm": 30.0, "untracked": 0, "runs": 1},
        {"d": dt.date(2026, 11, 4), "mm": 0.0, "untracked": 1, "runs": 1},
    ]
    mm, unobserved, untracked = gap_irrigation_by_day(rows, d0, dt.date(2026, 11, 5))
    assert mm == [30.0, 0.0, 0.0]  # 2, 3 (no row), 4 (volume NULL)
    assert unobserved is True and untracked is True
    full = [{"d": dt.date(2026, 11, 2), "mm": 4.0, "untracked": 0, "runs": 2}]
    assert gap_irrigation_by_day(full, d0, dt.date(2026, 11, 3)) == ([4.0], False, False)


def test_the_forecast_day_is_chosen_by_its_date_not_by_position():
    """21:00–24:00 UTC with WATER_LEDGER_TIMEZONE=UTC: Aden's first day is already tomorrow."""
    import datetime as dt

    from api.water_ledger_auto import forecast_day_for_ledger_date

    forecast = {"days": [{"date": "2026-11-08", "temp_max_c": 30}, {"date": "2026-11-09"}]}
    assert forecast_day_for_ledger_date(forecast, dt.date(2026, 11, 8))["temp_max_c"] == 30
    assert forecast_day_for_ledger_date(forecast, dt.date(2026, 11, 7)) is None
    assert forecast_day_for_ledger_date({"days": [{}]}, dt.date(2026, 11, 8)) is None


# ── forecast rain under the latest balance makes depletion a lower bound ──


def _chain_row(
    day,
    *,
    rain_source="reanalysis",
    rain_mm=0.0,
    decision="auto:daily_balance",
    created_by="water-balance-auto",
    depletion_mm=30.0,
    taw_mm=120.0,
):
    return {
        "ledger_date": f"2026-11-{day:02d}",
        "decision": decision,
        "created_by": created_by,
        "rain_source": rain_source,
        "rain_mm": rain_mm,
        "depletion_mm": depletion_mm,
        "taw_mm": taw_mm,
    }


@pytest.mark.unit
def test_forecast_rain_in_the_chain_is_flagged():
    """The worker booked 25 mm of FORECAST rain two days ago; the archive has not confirmed
    it. Today's depletion rests on it, so it is a lower bound, not a measurement."""
    from api.water_ledger_auto import ledger_chain_forecast_rain

    rows = [
        _chain_row(30),
        _chain_row(29),
        _chain_row(28, rain_source="forecast", rain_mm=25.0),
        _chain_row(27),
    ]
    assert ledger_chain_forecast_rain(rows) == {
        "forecast_rain_days": ["2026-11-28"],
        "forecast_rain_mm": 25.0,
    }


@pytest.mark.unit
def test_forecast_rain_stops_at_an_anchor_and_ignores_dry_forecasts():
    from api.water_ledger_auto import ledger_chain_forecast_rain

    wet = _chain_row(25, rain_source="forecast", rain_mm=25.0)
    # zero forecast rain biases nothing
    assert ledger_chain_forecast_rain([_chain_row(30, rain_source="forecast")]) is None
    # a person's entry is the anchor: older forecast rain does not reach today
    manual = _chain_row(28, decision="manual", created_by="u-farmer")
    assert ledger_chain_forecast_rain([_chain_row(30), manual, wet]) is None
    # a balance clipped at TAW is exact, whatever rain the chain counted before it
    full = _chain_row(28, depletion_mm=120.0)
    assert ledger_chain_forecast_rain([_chain_row(30), full, wet]) is None
    # a bootstrap row starts the chain
    boot = _chain_row(28, decision="auto:bootstrap_assumed_field_capacity")
    assert ledger_chain_forecast_rain([_chain_row(30), boot, wet]) is None
    # an uncomputed worker row (a report on a skipped day) and a legacy as-applied row are
    # not anchors
    report = _chain_row(29, decision=None, depletion_mm=None)
    legacy = _chain_row(28, decision="measured_as_applied", created_by="as_applied:" + "a" * 64)
    assert ledger_chain_forecast_rain([_chain_row(30), report, legacy, wet]) is not None
    # nor is a day without a balance, whoever wrote on it; its own forecast may be in a later balance
    for by, said in (
        ("u-farmer", None),
        ("u-farmer", "looks dry"),
        ("water-balance-auto", "auto:bootstrap_assumed_field_capacity"),
    ):
        noted = _chain_row(
            29, decision=said, depletion_mm=None, created_by=by, rain_source="forecast", rain_mm=7.0
        )
        found = ledger_chain_forecast_rain([_chain_row(30), noted, wet])
        assert found == {
            "forecast_rain_days": ["2026-11-29", "2026-11-25"],
            "forecast_rain_mm": 32.0,
        }


# ── the worker settles the past days today's balance rests on ──


def _past_day(day: int, depletion, *notes, etc=5.0, mm=0.0, by=AUTO_CREATED_BY, reporter=None):
    import datetime as dt

    decision = "auto:" + (";".join(notes) or "daily_balance") if by == AUTO_CREATED_BY else None
    return {
        "ledger_date": dt.date(2026, 11, day),
        "depletion_mm": depletion,
        "deficit_mm": 0.0,
        "confidence": 0.7,
        "decision": decision if depletion is not None else None,
        "created_by": by,
        "irrigation_reported_by": reporter,
        "irrigation_source": None,
        "etc_mm": etc,
        "rain_mm": 0.0,
        "rain_source": "observed",
        "irrigation_mm": mm,
        "taw_mm": 100.0,
        "raw_mm": 50.0,
    }


def _caught_up(rows, runs=None):
    import datetime as dt

    from api.water_ledger_compute import plan_catch_up

    runs = {
        dt.date(2026, 11, d): {"mm": mm, "untracked": untracked}
        for d, (mm, untracked) in (runs or {}).items()
    }
    updates, unreached = plan_catch_up(rows, runs)
    return (
        {u["ledger_date"].day: (u["depletion_mm"], u["decision"]) for u in updates},
        [(day.day, note) for day, note in unreached],
        updates,
    )


_START = "bootstrap_assumed_field_capacity"
_INHERITED = "irrigation_unknown_inherited"


@pytest.mark.unit
def test_an_intact_past_is_left_as_it_is():
    rows = [
        _past_day(1, 5.0, _START),
        _past_day(2, 10.0),
        _past_day(3, 3.0, mm=12.0, reporter="u1"),
    ]
    # The person said how much water the whole day had: a run of that day is in it.
    assert _caught_up(rows, {3: (7.0, 0)}) == ({}, [], [])


@pytest.mark.unit
def test_a_report_no_balance_counted_is_counted_and_carried():
    """What the code before this wrote for a report after the day's last pass."""
    rows = [
        _past_day(1, 5.0, _START),
        _past_day(2, 10.0, mm=8.0, reporter="u1"),
        _past_day(3, 15.0),
    ]
    rebuilt, unreached, updates = _caught_up(rows)
    assert rebuilt == {2: (2.0, "auto:daily_balance"), 3: (7.0, "auto:daily_balance")}
    assert unreached == []
    assert [u["expected_depletion_mm"] for u in updates] == [10.0, 15.0]
    assert all("irrigation_mm" not in u for u in updates)


@pytest.mark.unit
def test_a_run_that_ended_after_the_last_pass_is_booked_on_its_day():
    rows = [
        _past_day(1, 5.0, _START),
        _past_day(2, 10.0, "irrigation_unobserved"),
        _past_day(3, 15.0, _INHERITED),
    ]
    rebuilt, _unreached, updates = _caught_up(rows, {2: (6.0, 0)})
    assert rebuilt == {2: (4.0, "auto:daily_balance"), 3: (9.0, "auto:daily_balance")}
    assert updates[0]["irrigation_mm"] == 6.0


@pytest.mark.unit
def test_a_run_without_a_volume_stays_unknown_water():
    rows = [
        _past_day(1, 5.0, _START),
        _past_day(2, 10.0, "irrigation_unobserved"),
        _past_day(3, 15.0, _INHERITED),
    ]
    rebuilt, _unreached, updates = _caught_up(rows, {2: (6.0, 1)})
    assert rebuilt[2] == (4.0, "auto:irrigation_volume_untracked")
    assert rebuilt[3] == (9.0, f"auto:{_INHERITED}")
    assert updates[0]["irrigation_mm"] == 6.0


@pytest.mark.unit
def test_a_persons_balance_is_not_touched_and_starts_the_days_after_it():
    rows = [_past_day(1, 5.0, _START), _past_day(2, 40.0, by="u1"), _past_day(3, 10.0)]
    rebuilt, unreached, _updates = _caught_up(rows, {2: (6.0, 0)})
    assert rebuilt == {3: (45.0, "auto:daily_balance")} and unreached == []


@pytest.mark.unit
def test_a_day_after_skipped_ones_is_estimated_again_with_their_water():
    gap = ("missing_days_consumption_estimated", "missing_days_irrigation_unobserved")
    rows = [
        _past_day(1, 5.0, _START),
        {
            **_past_day(2, None, mm=4.0, reporter="u1"),
            "etc_mm": None,
            "taw_mm": None,
            "raw_mm": None,
        },
        _past_day(3, 15.0, *gap),
    ]
    rebuilt, _unreached, _updates = _caught_up(rows)
    # 5 on day 1, 5 used and 4 applied on day 2, 5 used on day 3; nothing about it is unobserved.
    assert rebuilt == {3: (11.0, "auto:missing_days_consumption_estimated")}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("said", "runs", "depletion", "says"),
    [
        # Nobody recorded water on the skipped day, whatever the row said of it before.
        ("missing_days_irrigation_volume_untracked", {}, 15.0, ["irrigation_unobserved"]),
        # A run of 4 mm beside one without a volume: the 4 count, and the rest stays unknown.
        (
            "missing_days_irrigation_unobserved",
            {2: (4.0, 1)},
            11.0,
            ["irrigation_volume_untracked"],
        ),
        ("missing_days_irrigation_unobserved", {2: (4.0, 0)}, 11.0, []),
    ],
)
def test_a_day_after_skipped_ones_says_what_is_not_known_of_them(said, runs, depletion, says):
    gap = "missing_days_consumption_estimated"
    rows = [_past_day(1, 5.0, _START), _past_day(3, 15.0, gap, said)]
    rebuilt, _unreached, _updates = _caught_up(rows, runs)
    decision = ";".join([gap, *(f"missing_days_{note}" for note in says)])
    assert rebuilt == {3: (depletion, f"auto:{decision}")}


@pytest.mark.unit
def test_a_balance_two_hundredths_off_is_another_one_and_a_rounding_is_not():
    for stored, rebuilt in ((10.01, {}), (9.99, {}), (10.02, {2: (10.0, "auto:daily_balance")})):
        assert _caught_up([_past_day(1, 5.0, _START), _past_day(2, stored)])[0] == rebuilt


@pytest.mark.unit
def test_a_day_that_only_got_its_flag_back_moves_no_balance_after_it():
    """Day 2 is written for its flag, a rounding away. Day 3 cannot be computed, and need not be."""
    rows = [
        _past_day(1, 5.0, _START),
        _past_day(2, 10.01, "irrigation_unobserved"),
        {**_past_day(3, 15.0), "taw_mm": None},
    ]
    rebuilt, unreached, _updates = _caught_up(rows, {2: (0.0, 0)})
    assert rebuilt == {2: (10.0, "auto:daily_balance")} and unreached == []


@pytest.mark.unit
def test_what_rests_on_a_balance_of_unknown_direction_keeps_its_flag():
    """Day 2 cannot be computed again, and may be too low. Its water is recorded all the same."""
    lost = {**_past_day(2, 10.0, "depletion_direction_unknown"), "taw_mm": None}
    rows = [_past_day(1, 5.0, _START), lost, _past_day(3, 15.0, _INHERITED)]
    assert _caught_up(rows) == ({}, [], [])
    known = {**_past_day(2, 10.0), "taw_mm": None}
    assert _caught_up([rows[0], known, rows[2]])[0] == {3: (15.0, "auto:daily_balance")}


@pytest.mark.unit
def test_a_day_with_booked_or_farm_water_does_not_get_its_runs_as_well():
    booked = _past_day(2, 4.0, mm=6.0, reporter="as_applied:" + "a" * 64)
    farm = {**_past_day(3, 2.0, mm=7.0), "irrigation_source": "farm_ledger"}
    rows = [_past_day(1, 5.0, _START), booked, farm]
    assert _caught_up(rows, {2: (3.0, 1), 3: (3.0, 1)}) == ({}, [], [])


@pytest.mark.unit
def test_nothing_unknown_is_inherited_from_a_persons_balance():
    rows = [_past_day(1, 40.0, by="u1"), _past_day(2, 45.0, _INHERITED)]
    assert _caught_up(rows)[0] == {2: (45.0, "auto:daily_balance")}


@pytest.mark.unit
def test_a_person_who_wrote_to_a_skipped_day_without_its_balance_did_so_after_the_estimate():
    """A worker that finds such a day last starts from field capacity, so an estimate is older
    than the entry: what the person says of the day's water is counted, or said to be unknown."""
    gap = "missing_days_consumption_estimated"
    note = {**_past_day(2, None, by="u1"), "irrigation_mm": 4.0}
    rows = [_past_day(1, 5.0, _START), note, _past_day(3, 9.0, gap)]
    assert _caught_up(rows)[:2] == ({3: (11.0, f"auto:{gap}")}, [])
    rows[1] = {**note, "irrigation_mm": None}
    unseen = f"auto:{gap};missing_days_irrigation_unobserved"
    assert _caught_up(rows)[:2] == ({3: (15.0, unseen)}, [])


@pytest.mark.unit
def test_a_balance_given_to_a_skipped_day_reaches_the_day_that_was_estimated_over_it():
    rows = [
        _past_day(1, 5.0, _START),
        _past_day(2, 40.0, by="u1"),
        _past_day(3, 15.0, "missing_days_consumption_estimated"),
    ]
    assert _anchored(rows)[1] == [("ledger_day_not_recomputed", 3)]
    assert _caught_up(rows)[0][3][0] == 45.0


@pytest.mark.unit
def test_a_start_after_skipped_days_stays_as_it_is():
    """The worker found a person's day without a balance last, and started from field capacity."""
    rows = [_past_day(1, 30.0, by="u1"), _past_day(3, 5.0, _START)]
    assert _caught_up(rows) == ({}, [], [])


@pytest.mark.unit
def test_a_day_after_a_computed_day_that_lost_its_balance_cannot_be_estimated_again():
    gap = "missing_days_consumption_estimated"
    lost = {**_past_day(2, None), "decision": "auto:daily_balance"}
    rows = [_past_day(1, 5.0, _START), lost, _past_day(3, 9.0, gap)]
    assert _caught_up(rows) == ({}, [], [])


@pytest.mark.unit
def test_a_report_lowered_behind_a_skipped_day_reaches_the_days_after_it():
    """The route marks the first day it cannot rebuild; the next pass gives it its balance."""
    gap, lost = "missing_days_consumption_estimated", "depletion_direction_unknown"
    rows = [
        _past_day(1, 5.0, _START),
        {**_past_day(2, None, mm=1.0, reporter="u1"), "etc_mm": None, "taw_mm": None},
        _past_day(3, 6.0, gap, lost),  # it had counted 9 mm
        _past_day(4, 11.0),
    ]
    rebuilt, unreached, _updates = _caught_up(rows)
    assert rebuilt == {3: (14.0, f"auto:{gap}"), 4: (19.0, "auto:daily_balance")}
    assert unreached == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("mm", "note"), [(8.0, "irrigation_unknown_inherited"), (0.0, "depletion_direction_unknown")]
)
def test_a_day_that_cannot_follow_a_changed_one_says_which_way_it_errs(mm, note):
    """Its root zone was not stored. Less depletion before it leaves its own an upper bound."""
    stored = 10.0 if mm else 4.0
    rows = [
        _past_day(1, 5.0, _START),
        _past_day(2, stored, mm=mm, reporter="u1"),
        {**_past_day(3, stored + 5.0), "taw_mm": None},
    ]
    rebuilt, unreached, _updates = _caught_up(rows)
    assert list(rebuilt) == [2] and unreached == [(3, note)]


@pytest.mark.unit
def test_a_withdrawn_start_keeps_saying_that_water_may_be_missing():
    gone = "calibrated_sensor_anchor_withdrawn:57.0:irrigation_time_unknown"
    rows = [
        _past_day(1, 5.0, _START),
        _past_day(2, 10.0, gone, _INHERITED),
        _past_day(3, 15.0, _INHERITED),
    ]
    assert _caught_up(rows) == ({}, [], [])


# ── what a row from before entry times were kept can say ──


def _at(day, hour):
    import datetime as dt

    return dt.datetime(2026, 11, day, hour, tzinfo=dt.UTC)


def _read(*rows, since=None):
    """``rows`` oldest first, each with when it was opened and last written."""
    import datetime as dt

    from api.water_ledger_auto import _Balance

    return _Balance(list(reversed(rows)), dt.date(2026, 11, 9), "UTC", since)


def _written(row, opened, last=None, **over):
    return {**row, "created_at": opened, "updated_at": last or opened, **over}


@pytest.mark.unit
def test_an_older_days_total_speaks_only_for_water_from_before_its_day_was_opened():
    row = _written(_past_day(5, 20.0, mm=6.0, reporter="u1"), _at(5, 8), _at(5, 19))
    for since in (None, _at(5, 18), _at(5, 1)):
        for ended, holds in ((_at(5, 7), True), (_at(5, 12), False), (_at(5, 20), False)):
            water = {"source": "run", "day": row["ledger_date"], "ended": ended}
            water |= {"last_day": ended.date(), "volume_mm": None, "completed": True}
            assert _read(row, since=since).holds(water, {}) is holds, (since, ended)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("since", "last_written", "held"),
    [
        (None, _at(5, 19), True),  # the total may have come as late as 19:00, after the balance
        (None, _at(5, 11), False),  # it was entered before the balance, whenever that was
        (_at(5, 11), _at(5, 19), False),  # an older entry is older than the kept times
        (_at(5, 7), _at(5, 19), False),  # its time is kept: 08:00
    ],
)
def test_an_older_total_may_be_as_late_as_its_rows_last_write(since, last_written, held):
    total = _written(_past_day(5, 20.0, mm=6.0, reporter="u1"), _at(5, 8), last_written)
    balance = _written(_past_day(6, 9.0), _at(5, 12), created_by="u1", decision=None)
    names = [f"irrigation_reported_not_in_balance:{total['ledger_date']}"] if held else []
    assert _read(total, balance, since=since).reports_not_reached() == names


@pytest.mark.unit
@pytest.mark.parametrize(
    ("over", "held"),
    [
        ({}, True),
        ({"since": _at(5, 1)}, False),  # the balance was stated through this code
        ({"since": _at(5, 9)}, True),
        ({"updated_at": _at(5, 8)}, False),  # written once: both at the same moment
        ({"irrigation_mm": 0.0}, False),  # no water to miss
        ({"irrigation_mm": None}, False),
        ({"irrigation_source": "farm_ledger"}, False),  # the farm record has a time of its own
    ],
)
def test_an_older_balance_with_irrigation_on_its_day_does_not_say_which_came_first(over, held):
    over = {**over}
    since = over.pop("since", None)
    own = {"created_by": "u1", "decision": None, "irrigation_mm": 6.0, "updated_at": _at(5, 19)}
    row = {**_written(_past_day(5, 20.0), _at(5, 8)), **own, **over}
    names = [f"entry_order_not_kept:{row['ledger_date']}"] if held else []
    assert _read(row, since=since).missing == names
    assert _read(row, since=since).reports_not_reached() == []  # one name for one day
    later = _written(_past_day(6, 9.0), _at(6, 9), created_by="u1", decision=None)
    assert _read(row, later, since=since).missing == []  # a new balance ends it


@pytest.mark.unit
def test_irrigation_known_to_follow_an_older_balance_has_one_name():
    own = {"created_by": "u1", "decision": None, "irrigation_mm": 6.0, "updated_at": _at(5, 19)}
    row = {**_written(_past_day(5, 20.0, reporter="u1"), _at(5, 8)), **own}
    names = [f"irrigation_reported_after_balance:{row['ledger_date']}"]
    assert _read(row).missing == names
    assert _read(row).reports_not_reached() == []  # named once
    ahead = _written(_past_day(6, 60.0, by="u1"), _at(5, 9))
    assert _read(row, ahead, since=_at(5, 1)).reports_not_reached() == names


@pytest.mark.unit
@pytest.mark.parametrize(
    ("over", "held"),
    [
        ({}, True),
        ({"rain_mm": 0.0}, False),  # none fell
        ({"rain_mm": 0.5}, True),  # corrected down: nobody said which amount the balance knew
        ({"rain_provenance": {"stated_at": "2026-11-05T08:00:00+00:00"}}, False),  # said together
        ({"rain_provenance": None}, False),  # of an older row nobody kept the time
        ({"rain_provenance": '{"stated_at": "2026-11-05T19:00:00+00:00"}'}, True),  # jsonb as text
    ],
)
def test_rain_stated_after_a_persons_balance_is_not_in_it(over, held):
    own = {"created_by": "u1", "decision": None, "rain_mm": 30.0, "rain_source": None}
    own["rain_provenance"] = {"stated_at": "2026-11-05T19:00:00+00:00"}
    row = {**_written(_past_day(5, 20.0), _at(5, 8), _at(5, 19)), **own, **over}
    names = [f"rain_reported_after_balance:{row['ledger_date']}"] if held else []
    assert _read(row, since=_at(5, 1)).missing == names
    later = _written(_past_day(6, 9.0), _at(6, 9), created_by="u1", decision=None)
    assert _read(row, later, since=_at(5, 1)).missing == []  # a new balance ends it
    assert _read(row, later, since=_at(5, 1)).reports_not_reached() == []
    # Tomorrow's balance, stated before the day of the rain was over, does not know it either.
    early = _written(_past_day(6, 9.0), _at(5, 9), created_by="u1", decision=None)
    assert _read(row, early, since=_at(5, 1)).reports_not_reached() == names


@pytest.mark.unit
@pytest.mark.parametrize("own", [None, "total", "balance"])
@pytest.mark.parametrize(
    ("rain", "ahead_stated", "held"),
    [
        # Tomorrow's balance was stated at 9; a person stated today's rain at 19, or at 8.
        ({"rain_provenance": {"stated_at": "2026-11-05T19:00:00+00:00"}}, _at(5, 9), True),
        ({"rain_provenance": {"stated_at": "2026-11-05T08:00:00+00:00"}}, _at(5, 9), False),
        # Stated a day late: by the end of its day a balance knew it, not before.
        ({"rain_provenance": {"stated_at": "2026-11-07T08:00:00+00:00"}}, _at(6, 9), False),
        ({"rain_provenance": {"stated_at": "2026-11-07T08:00:00+00:00"}}, _at(5, 23), True),
        ({"rain_mm": 0.0}, _at(5, 9), False),
        ({}, _at(5, 9), False),  # an older entry kept no time
        ({"rain_source": "era5_reanalysis"}, _at(5, 9), False),  # a model's, not seen
    ],
)
def test_rain_a_balance_dated_ahead_did_not_know_is_not_in_it(rain, own, ahead_stated, held):
    """Whether its day has no balance, one the worker computed, or one a person stated with it."""
    row = _written(_past_day(5, None, by="u1"), _at(5, 19))
    if own == "total":
        row = _written(_past_day(5, 20.0), _at(5, 6), _at(5, 20))
    elif own == "balance":
        row = _written(_past_day(5, 20.0, by="u1"), _at(5, 19))
    row |= {"rain_mm": 60.0, "rain_source": None, "rain_provenance": None, **rain}
    ahead = _written(_past_day(6, 60.0, by="u1"), ahead_stated)
    # Stated after its own day's balance too, it keeps the name it has for that: one for one day.
    after_own = own == "balance" and "11-07" in str(rain.get("rain_provenance"))
    name = "rain_reported_after_balance" if after_own else "rain_not_in_balance"
    names = [f"{name}:{row['ledger_date']}"] if held else []
    assert _read(row, ahead, since=_at(5, 1)).reports_not_reached() == names


@pytest.mark.unit
@pytest.mark.parametrize("source", ["station_observed", "field_measured"])
def test_a_gauges_rain_is_known_once_its_day_is_over(source):
    rain = {"rain_mm": 60.0, "rain_source": source}
    computed = _written(_past_day(5, 20.0), _at(5, 6), _at(6, 1), **rain)
    name = f"rain_not_in_balance:{computed['ledger_date']}"
    for stated, names in ((_at(5, 21), [name]), (_at(6, 1), [])):
        ahead = _written(_past_day(6, 60.0, by="u1"), stated)
        assert _read(computed, ahead, since=_at(5, 1)).reports_not_reached() == names
    following = _written(_past_day(6, 9.0), _at(6, 1))
    assert _read(computed, following, since=_at(5, 1)).reports_not_reached() == []
    # A person who took the day over saw the gauge's figure: the worker writes there no more.
    own = _written(_past_day(5, 20.0, by="u1"), _at(5, 12), **rain)
    assert _read(own, following, since=_at(5, 1)).reports_not_reached() == []


@pytest.mark.unit
def test_every_reason_a_field_is_held_for_has_words():
    from api.water_ledger_auto import _water_after_balance, hold_in_words

    row = _past_day(5, 20.0, by="u1", reporter="u1")
    row |= {"created_at": _at(5, 8), "rain_mm": 30.0}
    row["rain_provenance"] = {"stated_at": "2026-11-05T19:00:00+00:00"}
    names = _water_after_balance(row)
    reasons = hold_in_words("f1", "الشرقي", names)["reasons"]
    assert [reason["code"] for reason in reasons] == [name.split(":")[0] for name in names]
    assert "ريٌّ" in reasons[0]["text_ar"] and "مطرُ" in reasons[1]["text_ar"]


@pytest.mark.unit
def test_a_persons_balance_on_a_computed_day_is_no_field_capacity_start():
    """The older route left such a day with the worker: its flags stayed, its root zone did not."""
    from api.water_ledger_auto import ledger_anchor

    day = _past_day(5, 18.2, _START, mm=11.0, reporter="u1")
    row = _written(day, _at(5, 3), _at(5, 19), taw_mm=None, raw_mm=None)
    assert ledger_anchor([row]) == (None, None, [])
    assert _read(row).missing == [f"entry_order_not_kept:{row['ledger_date']}"]
    assert _read({**row, "irrigation_reported_by": None}).missing == []
    computed = {**row, "taw_mm": 100.0, "raw_mm": 50.0, "depletion_mm": 0.0}
    assert ledger_anchor([computed])[0] == row["ledger_date"] and _read(computed).missing == []
    # It is a start of its own all the same: a zero that follows from it is exact.
    unknown = _past_day(4, 9.0, "depletion_direction_unknown")
    zero = _past_day(6, 0.0, mm=30.0, reporter="u1")
    row = {**row, "decision": "auto:daily_balance"}
    assert ledger_anchor([zero, row, unknown])[0] == zero["ledger_date"]
    assert ledger_anchor([zero, {**row, "taw_mm": 100.0}, unknown])[0] is None


@pytest.mark.unit
def test_a_zero_that_follows_from_a_day_since_corrected_is_not_exact():
    """The lab's seeds 2334, 2360 and 2454: 38.4 mm stated for an earlier day, the days after it
    left as they were, and their zero read as a full root zone."""
    from api.water_ledger_auto import ledger_anchor

    def rows(stated):
        return [
            _past_day(1, stated, by="u1"),
            _past_day(2, 5.0, mm=3.0),  # computed from the 3 mm that stood there before
            _past_day(3, 0.0, mm=20.0, reporter="u1"),
        ]

    day, _at, missing = ledger_anchor(list(reversed(rows(38.4))))
    assert missing == ["ledger_day_not_recomputed:2026-11-02"]
    assert day is None
    # Corrected downwards, the zero stands: the field was no drier than the balance it rests on.
    day, _at, missing = ledger_anchor(list(reversed(rows(0.0))))
    assert (str(day), missing) == ("2026-11-03", [])


_GAP = "missing_days_consumption_estimated"


def _anchored(rows, runs=None):
    """``rows`` oldest first: the anchor's day and what is missing, by day."""
    import datetime as dt

    from api.water_ledger_auto import ledger_anchor

    rows = [{"created_at": None, **row} for row in reversed(rows)]
    runs = {dt.date(2026, 11, d): {"mm": mm, "untracked": n} for d, (mm, n) in (runs or {}).items()}
    day, _at, missing = ledger_anchor(
        [r for r in rows if r["depletion_mm"] is not None], rows, runs
    )
    return day and day.day, [(name.split(":")[0], int(name[-2:])) for name in missing]


@pytest.mark.unit
@pytest.mark.parametrize("report", [None, 0.0, 4.0])
def test_a_day_estimated_over_skipped_ones_shows_whether_the_day_before_them_moved(report):
    """Day 1 stated at 30 mm; day 2 skipped, with or without a report; 5 mm a day."""
    between = [] if report is None else [_past_day(2, None, mm=report, reporter="u1")]
    right = 40.0 - (report or 0.0)
    not_recomputed = [("ledger_day_not_recomputed", 3)]

    def read(stored, *later):
        return _anchored(
            [_past_day(1, 30.0, by="u1"), *between, _past_day(3, stored, _GAP), *later]
        )

    assert read(right) == (1, [])  # it rests on the person's balance, as a day after it would
    assert read(right - 20.0) == (None, not_recomputed)  # corrected upwards since
    assert read(right + 20.0) == (None, not_recomputed)  # and downwards
    # A zero that follows from a balance that is too low is not exact; one that is too high, is.
    zero = _past_day(4, 0.0, mm=90.0, reporter="u1")
    assert read(right - 20.0, zero) == (None, not_recomputed)
    assert read(right + 20.0, zero) == (4, [])


@pytest.mark.unit
def test_the_runs_of_a_skipped_day_are_in_the_estimate():
    rows = [_past_day(1, 30.0, by="u1"), _past_day(3, 34.0, _GAP)]
    assert _anchored(rows, {2: (6.0, 0)}) == (1, [])
    assert _anchored(rows) == (None, [("ledger_day_not_recomputed", 3)])


@pytest.mark.unit
def test_a_day_whose_past_cannot_be_told_is_named_and_a_zero_after_it_is_not_exact():
    unread = [
        [_past_day(2, None), _past_day(3, 40.0, _GAP)],
        [{**_past_day(2, 35.0), "irrigation_mm": None}],
        [{**_past_day(2, 35.0), "etc_mm": None}],
    ]
    unread[0][0]["decision"] = "auto:daily_balance"  # computed, and its balance withdrawn since
    zero = _past_day(4, 0.0, mm=90.0, reporter="u1")
    for days in unread:
        rows = [_past_day(1, 30.0, by="u1"), *days]
        named = [("ledger_day_not_recomputed", rows[-1]["ledger_date"].day)]
        assert _anchored(rows) == (None, named)
        assert _anchored([*rows, zero]) == (None, named)
        # A new balance ends it, whatever is behind.
        assert _anchored([*rows, _past_day(4, 20.0, by="u1")]) == (4, [])


@pytest.mark.unit
def test_an_as_applied_row_from_before_reports_is_named_when_the_day_before_it_was_written_later():
    legacy = {"created_by": "as_applied:x", "decision": "measured_as_applied"}
    booked = {**_past_day(2, 35.0, mm=9.0), **legacy, "updated_at": _at(2, 12)}
    zero = _past_day(3, 0.0, mm=90.0, reporter="u1")
    for hour, named in ((11, []), (13, [("ledger_day_not_recomputed", 2)])):
        rows = [{**_past_day(1, 30.0, by="u1"), "updated_at": _at(2, hour)}, booked]
        assert _anchored(rows) == (None, named)
        assert _anchored([*rows, zero]) == (None if named else 3, named)

    # It is no start of its own: what stood too low before it still does.
    low = {**_past_day(1, 30.0, "depletion_direction_unknown"), "updated_at": _at(2, 11)}
    assert _anchored([low, booked, zero])[0] is None


@pytest.mark.unit
def test_a_day_with_a_start_of_its_own_or_the_oldest_one_is_not_asked_what_came_before():
    from api.water_ledger_auto import CALIBRATED_ANCHOR_NOTE

    first = _past_day(1, 30.0, by="u1")
    own = [
        {**_past_day(3, 40.0), "taw_mm": None},  # a person's figure on the older code
        _past_day(3, 40.0, CALIBRATED_ANCHOR_NOTE),  # a reading, from before starts were stored
        _past_day(3, 5.0, _START),
    ]
    for row in own:
        assert _anchored([first, row])[1] == []
    assert _anchored([_past_day(3, 40.0, _GAP)]) == (None, [])
    assert _anchored([_past_day(3, 40.0)]) == (None, [])


@pytest.mark.unit
def test_a_day_that_lost_its_balance_leaves_the_next_on_an_estimate():
    """The person withdrew day 2's 60 mm: day 3 stands on nothing that is in the ledger."""
    rows = [_past_day(1, 30.0, by="u1"), _past_day(2, None, by="u1"), _past_day(3, 65.0)]
    assert _anchored(rows) == (None, [("ledger_day_not_recomputed", 3)])
    unseen = f"auto:{_GAP};missing_days_irrigation_unobserved"
    rows[1]["irrigation_mm"] = None
    assert _caught_up(rows)[:2] == ({3: (40.0, unseen)}, [])


# ── what a held field says to a person ──


@pytest.mark.unit
def test_a_hold_names_the_field_every_reason_and_what_frees_it():
    from api import water_ledger_auto as auto

    names = ["entry_order_not_kept:2026-11-05", "irrigation_run:7", "plan-1"]
    hold = auto.hold_in_words("field-1", "حقل الوادي", names)
    assert hold["field_id"] == "field-1" and hold["freed_by"] == "new_depletion_entry"
    assert hold["field_name"] == "حقل الوادي" and hold["entry_column"] == "depletion_mm"
    # A person reads the sentence: no id, no column name, and what to do about each open water.
    said = " ".join([hold["message_ar"], *(r["text_ar"] for r in hold["reasons"])])
    assert "حقل الوادي" in said and "2026-11-05" in said
    assert not any(raw in said for raw in ("field-1", "depletion_mm", "irrigation_run", "plan-1"))
    assert all(words in said for words in ("صمّام", "ريٍّ يدويٍّ بدأ", "هدفُ الريّ اليدويّ"))
    assert "field-1" in auto.hold_in_words("field-1", None, names)["message_ar"]
    assert [(r["code"], r.get("ledger_date"), r.get("record")) for r in hold["reasons"]] == [
        ("entry_order_not_kept", "2026-11-05", None),
        ("water_not_in_balance", None, "irrigation_run:7"),
        ("water_not_in_balance", None, "plan-1"),
    ]
    notes = auto.applied_water_limitation_notes(auto.APPLIED_WATER_VOLUME_UNTRACKED, hold)
    assert len(notes) == 2 and hold["message_ar"] in notes[1]
    assert auto.hold_in_words("field-1", None, []) is None


@pytest.mark.unit
@pytest.mark.parametrize("note", [_INHERITED, "depletion_direction_unknown"])
def test_a_marked_day_is_a_reason_until_a_later_start(note):
    from api.water_ledger_auto import marked_days

    def named(*rows):
        return [int(name[-2:]) for name in marked_days(list(reversed(rows)))]

    first, marked, today = _past_day(1, 5.0, _START), _past_day(2, 9.0, note), _past_day(3, 14.0)
    assert named(first, marked, today) == [2]
    assert named(first, marked, {**today, "decision": f"auto:{note}"}) == [3, 2]
    assert named(first, marked, _past_day(3, None, mm=4.0, reporter="u1")) == [2]
    assert named(first, marked, _past_day(3, 14.0, _START)) == []
    assert named(first, marked, _past_day(3, 14.0, by="u1")) == []
    assert named(first, marked, {**today, "taw_mm": None}) == []  # a person's, on the older code
    assert named(first, _past_day(2, 9.0, "irrigation_unobserved"), today) == []
    # A zero is exact over an upper bound, and not over a balance that may be too low.
    zero = _past_day(3, 0.0, mm=90.0, reporter="u1")
    assert named(first, marked, zero) == ([] if note == _INHERITED else [2])


@pytest.mark.unit
def test_every_name_that_holds_a_field_by_day_has_words_for_a_person():
    import re

    from api import water_ledger_auto as auto

    source = Path(auto.__file__).read_text(encoding="utf-8")
    found = set(re.findall(r'f"\{?(\w+)\}?:\{(?:day|row\[.ledger_date.\])\}"', source))
    names = {getattr(auto, name, name) for name in found}
    assert len(names) >= 4 and names <= set(auto._HOLD_REASON_AR)


def test_a_capped_day_stored_with_a_full_confidence_is_graded_again():
    from api.water_ledger_compute import plan_catch_up

    persons = _past_day(1, 98.0, by="person")
    capped = _past_day(2, 100.0, "depletion_capped_at_taw", etc=10.0, mm=1.0, reporter="person")
    capped["deficit_mm"] = 50.0
    updates, unreached = plan_catch_up([persons, capped], {})
    assert unreached == [] and [u["ledger_date"] for u in updates] == [capped["ledger_date"]]
    assert updates[0]["confidence"] == CONFIDENCE_BOOTSTRAP
    assert (updates[0]["depletion_mm"], updates[0]["deficit_mm"]) == (100.0, 50.0)
    graded = {**capped, "confidence": CONFIDENCE_BOOTSTRAP}
    assert plan_catch_up([persons, graded], {}) == ([], []), "the same day is written every pass"


@pytest.mark.parametrize("path", ["daily", "rebuilt", "sensor"])
def test_a_dry_field_is_never_stored_drier_than_its_soil_can_be(path):
    """TAW has four decimals and the balance two: 100.006 was stored as 100.01, and the driest
    field then got no advice at all (``depletion_exceeds_taw``)."""
    from api.irrigation_state_guard import assess_irrigation_state
    from api.water_ledger_inputs import depletion_from_vwc, rebuild_ledger_row

    def stored(taw):
        if path == "daily":
            row = compute_daily_ledger_entry(**_ok(prev_depletion_mm=99.0, taw_mm=taw, et0_mm=9.0))
        elif path == "rebuilt":
            day = {"decision": "auto:daily_balance", "etc_mm": 9.0, "irrigation_mm": 0.0}
            row = rebuild_ledger_row(
                day,
                start_depletion_mm=99.0,
                rain_mm=0.0,
                rain_source="observed",
                taw_mm=taw,
                raw_mm=50.0,
            )
        else:
            row = depletion_from_vwc(
                5.0, field_capacity=0.3, wilting_point=0.1, taw_mm=taw, rmse_vwc_pct=0.5
            )
        return row["depletion_mm"]

    assert (stored(100.006), stored(100.004), stored(100.0)) == (100.006, 100.0, 100.0)
    state = assess_irrigation_state(
        depletion_mm=stored(100.006), taw_mm=100.006, taw_source="canonical"
    )
    assert "depletion_exceeds_taw" not in state["limitations"] and state["available"]


@pytest.mark.unit
def test_a_stored_day_drier_than_its_soil_is_put_right_however_little_it_is():
    """100.01 in a soil that holds 100.006: advice is refused on it, and it is within rounding."""
    from api.water_ledger_compute import plan_catch_up

    start = _past_day(1, 95.0, by="person")
    row = _past_day(2, 100.01, "depletion_capped_at_taw", etc=10.0, reporter="person")
    row.update(taw_mm=100.006, raw_mm=0.0, confidence=0.2)
    updates, unreached = plan_catch_up([start, row], {})
    assert unreached == [] and len(updates) == 1
    assert (updates[0]["depletion_mm"], updates[0]["confidence"]) == (100.006, 0.2)
    assert "irrigation_mm" not in updates[0]
    assert plan_catch_up([start, {**row, **updates[0]}], {}) == ([], [])  # once is enough


@pytest.mark.unit
@pytest.mark.parametrize("depletion", [130.0, -30.0])
def test_an_impossible_balance_that_cannot_be_rebuilt_starts_nothing(depletion):
    from api.water_ledger_auto import DIRECTION_UNKNOWN_NOTE
    from api.water_ledger_compute import plan_catch_up

    impossible = _past_day(1, depletion)
    rows = [impossible, _past_day(2, 100.0), _past_day(3, 10.0, by="person"), _past_day(4, 15.0)]
    assert plan_catch_up(rows, {}) == ([], [(impossible["ledger_date"], DIRECTION_UNKNOWN_NOTE)])
    impossible["decision"] = f"auto:{DIRECTION_UNKNOWN_NOTE}"
    assert plan_catch_up(rows, {}) == ([], [])


@pytest.mark.unit
@pytest.mark.parametrize("depletion", [100.01, -0.01])
def test_a_hair_outside_the_soil_does_not_hold_a_field(depletion):
    """It cannot be rebuilt, and it is as near to the truth as any rounded figure."""
    from api.water_ledger_compute import plan_catch_up

    first = _past_day(1, depletion)
    first.update(taw_mm=100.006)
    assert plan_catch_up([first], {}) == ([], [])


@pytest.mark.unit
def test_a_persons_impossible_balance_is_theirs():
    from api.water_ledger_compute import plan_catch_up

    assert plan_catch_up([_past_day(1, 130.0, by="person")], {}) == ([], [])
