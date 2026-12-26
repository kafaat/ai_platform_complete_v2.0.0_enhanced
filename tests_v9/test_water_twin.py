"""اختبار وحدة لمحرّك Water Twin (مسار رطوبة التربة الأماميّ، FAO-56) — نقيّ بلا قاعدة.

يقفل الفيزياء: ميزان نضوب الجذور، Ks تحت الإجهاد (ETa=Ks·ETc)، القصّ [0,TAW]، محوّلات «ماذا لو»
(تأجيل/تحجيم الريّ)، والمقارنة الصادقة (أيّام إجهاد/استهلاك ماء — لا غلّة مُلفّقة).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLATFORM = Path(__file__).resolve().parent.parent / "services" / "sahool-platform"
if str(_PLATFORM) not in sys.path:
    sys.path.insert(0, str(_PLATFORM))

from api.water_twin import (  # noqa: E402
    DayPlan,
    compare_scenarios,
    delay_irrigation,
    scale_irrigation,
    simulate_trajectory,
)


def test_depletion_increases_with_etc_no_water():
    """بلا مطر/ريّ، النضوب يزداد بمقدار ETc يوميّاً (طالما لا إجهاد)."""
    days = [DayPlan(etc_mm=5.0) for _ in range(3)]
    traj = simulate_trajectory(0.0, taw_mm=100.0, raw_mm=50.0, days=days)
    # 3 أيّام × 5مم، لا إجهاد (Dr يبقى ≤ RAW=50) ⇒ Ks=1 ⇒ ETa=5 كاملة.
    assert traj.states[0].depletion_mm == pytest.approx(5.0)
    assert traj.states[2].depletion_mm == pytest.approx(15.0)
    assert traj.stress_days == 0
    assert traj.total_eta_mm == pytest.approx(15.0)


def test_irrigation_and_rain_reduce_depletion():
    """المطر والريّ يخفّضان النضوب؛ الفائض لا يجعل النضوب سالباً (قصّ عند 0)."""
    days = [DayPlan(etc_mm=4.0, rain_mm=2.0, irrigation_mm=10.0)]
    traj = simulate_trajectory(5.0, taw_mm=100.0, raw_mm=50.0, days=days)
    # Dr = 5 + 4 - 2 - 10 = -3 ⇒ يُقصّ إلى 0.
    assert traj.states[0].depletion_mm == pytest.approx(0.0)
    assert traj.final_soil_moisture_pct == pytest.approx(100.0)


def test_stress_reduces_eta_via_ks():
    """عند تجاوز RAW: Ks<1 فيُخفَّض ETa، ويُعلَّم اليوم إجهاداً."""
    # نبدأ قرب RAW كي يدخل الإجهاد سريعاً. TAW=100 RAW=40، Dr0=40.
    days = [DayPlan(etc_mm=20.0)]
    traj = simulate_trajectory(40.0, taw_mm=100.0, raw_mm=40.0, days=days)
    s = traj.states[0]
    # بداية اليوم Dr=40=RAW ⇒ Ks=1 ⇒ ETa=20 ⇒ Dr=60 > RAW ⇒ stressed.
    assert s.eta_mm == pytest.approx(20.0)
    assert s.depletion_mm == pytest.approx(60.0)
    assert s.stressed is True
    # اليوم التالي يبدأ Dr=60>RAW ⇒ Ks=(100-60)/(100-40)=0.667 ⇒ ETa مُخفَّض.
    traj2 = simulate_trajectory(60.0, taw_mm=100.0, raw_mm=40.0, days=[DayPlan(etc_mm=20.0)])
    assert traj2.states[0].ks == pytest.approx((100 - 60) / (100 - 40), rel=1e-3)
    assert traj2.states[0].eta_mm < 20.0


def test_depletion_clamped_to_taw():
    """النضوب لا يتجاوز TAW (الذبول التامّ) مهما زاد ETc."""
    traj = simulate_trajectory(90.0, taw_mm=100.0, raw_mm=40.0, days=[DayPlan(etc_mm=50.0)])
    assert traj.states[0].depletion_mm <= 100.0
    assert traj.states[0].soil_moisture_pct >= 0.0


def test_delay_irrigation_shifts_events():
    """تأجيل الريّ ينقل العمق لأيّام لاحقة؛ المنزاح خارج الأفق يُفقَد."""
    days = [DayPlan(etc_mm=5, irrigation_mm=20), DayPlan(etc_mm=5), DayPlan(etc_mm=5)]
    delayed = delay_irrigation(days, 1)
    assert delayed[0].irrigation_mm == 0
    assert delayed[1].irrigation_mm == 20
    # تأجيل يتجاوز الأفق ⇒ يُفقَد الريّ.
    lost = delay_irrigation(days, 5)
    assert sum(d.irrigation_mm for d in lost) == 0


def test_scale_irrigation():
    """تحجيم الريّ يضرب العمق؛ المعامل السالب يرفع خطأ."""
    days = [DayPlan(etc_mm=5, irrigation_mm=20)]
    assert scale_irrigation(days, 0.8)[0].irrigation_mm == pytest.approx(16.0)
    with pytest.raises(ValueError):
        scale_irrigation(days, -0.1)


def test_compare_reports_water_vs_stress_tradeoff():
    """المقارنة تُظهِر مقايضة الماء مقابل الإجهاد دون ادّعاء غلّة."""
    base = [DayPlan(etc_mm=8, irrigation_mm=8) for _ in range(5)]  # ريّ يطابق ETc ⇒ نضوب ثابت
    scen = scale_irrigation(base, 0.5)  # نصف الريّ ⇒ نضوب متزايد ⇒ إجهاد محتمل
    out = compare_scenarios(100.0, 40.0, 10.0, base, scen)
    assert out["scenario_type"] == "water_twin_trajectory"
    metrics = {c["metric_ar"]: c for c in out["comparisons"]}
    # البديل يستهلك ريّاً أقلّ.
    assert metrics["إجماليّ الريّ"]["scenario"] < metrics["إجماليّ الريّ"]["baseline"]
    # البديل لا يقلّ إجهاداً عن الأساس (نصف الريّ).
    assert metrics["أيّام الإجهاد"]["scenario"] >= metrics["أيّام الإجهاد"]["baseline"]
    # صدق: لا مقياس غلّة في المخرَج.
    assert all(
        "غلّة" not in c["metric_ar"] and "إنتاج" not in c["metric_ar"] for c in out["comparisons"]
    )
    assert "الغلّة" in out["summary_ar"]  # يصرّح بعدم نمذجة الغلّة


@pytest.mark.parametrize(
    "taw,raw,init",
    [
        (0.0, 10.0, 0.0),  # TAW غير موجب
        (100.0, 0.0, 0.0),  # RAW غير موجب
        (100.0, 120.0, 0.0),  # RAW > TAW
        (100.0, 40.0, 150.0),  # نضوب ابتدائيّ > TAW
    ],
)
def test_invalid_inputs_raise(taw, raw, init):
    """مدخلات فيزيائيّة غير صالحة ⇒ ValueError (لا حساب مُلفّق)."""
    with pytest.raises(ValueError):
        simulate_trajectory(init, taw_mm=taw, raw_mm=raw, days=[DayPlan(etc_mm=5)])


def test_negative_day_value_raises():
    """قيمة يوميّة سالبة (ETc/مطر/ريّ) ⇒ ValueError."""
    with pytest.raises(ValueError):
        simulate_trajectory(0.0, 100.0, 40.0, days=[DayPlan(etc_mm=-1.0)])


def test_fao56_example_37_reference():
    # FAO Irrigation and Drainage Paper 56, Ch. 8, Example 37 (computed reference).
    expected = [61.0, 67.0, 72.8, 78.3, 83.4, 88.2, 92.6, 96.9, 100.8, 104.5]
    result = simulate_trajectory(55, 160, 64, [DayPlan(6)] * 10)
    assert [s.depletion_mm for s in result.states] == pytest.approx(expected, abs=0.1)


def test_fao56_example_38_early_wetting_closes_mass_balance():
    # Example 38, first day: net irrigation before ET, 17 mm excess drains.
    result = simulate_trajectory(
        23, 39, 23, [DayPlan(4.5 * 1.21, irrigation_mm=40, wetting_before_et=True)]
    )
    day = result.states[0]
    assert day.deep_percolation_mm == pytest.approx(17)
    assert day.depletion_mm == pytest.approx(5.445)
    assert day.depletion_mm == pytest.approx(23 + day.eta_mm - 40 + day.deep_percolation_mm)
    assert result.to_dict()["model_assumptions"]["capillary_rise"] == "not_modelled"
    assert day.to_dict()["wetting_order"] == "before_et"


def test_stress_is_judged_after_the_early_wetting_not_before_it():
    """Above RAW before the water and below it after: the day transpires its whole demand."""
    day = simulate_trajectory(
        80, 100, 50, [DayPlan(6, irrigation_mm=60, wetting_before_et=True)]
    ).states[0]
    assert (day.ks, day.eta_mm, day.depletion_mm) == (1.0, 6.0, 26.0)


def test_late_wetting_conserves_water_without_inventing_et():
    day = simulate_trajectory(90, 100, 40, [DayPlan(100, irrigation_mm=20)]).states[0]
    assert day.eta_mm == pytest.approx(10)
    assert day.depletion_mm == pytest.approx(80)
    assert day.deep_percolation_mm == 0
    assert day.to_dict()["wetting_order"] == "after_et_assumed"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), True])
@pytest.mark.parametrize("which", ["start", "taw", "raw", "etc", "rain", "irrigation", "scale"])
def test_nonfinite_or_boolean_physical_input_refused(bad, which):
    args = {"initial_depletion_mm": 1.0, "taw_mm": 100.0, "raw_mm": 40.0}
    plan = {"etc_mm": 5.0, "rain_mm": 1.0, "irrigation_mm": 1.0}
    if which == "scale":
        with pytest.raises(ValueError):
            scale_irrigation([DayPlan(**plan)], bad)
        return
    if which in {"start", "taw", "raw"}:
        args[{"start": "initial_depletion_mm", "taw": "taw_mm", "raw": "raw_mm"}[which]] = bad
    else:
        plan[which + "_mm"] = bad
    with pytest.raises(ValueError):
        simulate_trajectory(**args, days=[DayPlan(**plan)])


def test_explicit_wetting_order_survives_scenario_transform_until_delay():
    base = [DayPlan(5, 0, 10, wetting_before_et=True), DayPlan(5)]
    assert scale_irrigation(base, 0.5)[0].wetting_before_et is True
    assert delay_irrigation(base, 0)[0].wetting_before_et is True
    # Delayed water has no evidence of the original date's early timing.
    shifted = delay_irrigation(base, 1)
    assert shifted[1].wetting_before_et is False


def test_seeded_mass_conservation_and_effective_water_limits():
    import random

    rng = random.Random(56085)
    for _ in range(1000):
        taw = rng.uniform(10, 300)
        raw = taw * rng.uniform(0.05, 0.95)
        prev = taw * rng.random()
        et = rng.uniform(0, 100)
        irrigation, rain = rng.uniform(0, 200), rng.uniform(0, 100)
        early = rng.choice([False, True])
        day = simulate_trajectory(
            prev, taw, raw, [DayPlan(et, rain, irrigation, wetting_before_et=early)]
        ).states[0]
        assert day.depletion_mm == pytest.approx(
            prev - irrigation - rain + day.eta_mm + day.deep_percolation_mm, abs=1e-10
        )
        assert 0 <= day.depletion_mm <= taw
        available = taw - prev if not early else min(taw, taw - prev + irrigation + rain)
        assert 0 <= day.eta_mm <= min(et, available) + 1e-10
        assert day.deep_percolation_mm >= 0


def test_delay_refuses_ambiguous_mixed_wetting_order():
    # Delaying irrigation into an early-rain day must never shift its rain to late.
    with pytest.raises(ValueError, match="wetting"):
        delay_irrigation([DayPlan(5, 0, 10), DayPlan(5, 20, wetting_before_et=True)], 1)


def test_irrigation_moved_onto_a_day_wetted_early_counts_as_late():
    moved = delay_irrigation([DayPlan(5, 0, 10), DayPlan(5, wetting_before_et=True)], 1)
    assert (moved[1].irrigation_mm, moved[1].wetting_before_et) == (10, False)


@pytest.mark.parametrize(
    ("days", "refused"),
    [
        ([DayPlan(5, 1e308, 1e308)], "Total wetting"),
        ([DayPlan(0, 0, 1e308), DayPlan(0, 0, 1e308)], "totals"),
        ([DayPlan(5, 0, 10, wetting_before_et="false")], "boolean"),
    ],
)
def test_a_plan_that_cannot_be_summed_or_ordered_is_refused(days, refused):
    with pytest.raises(ValueError, match=refused):
        simulate_trajectory(10, 100, 40, days)
