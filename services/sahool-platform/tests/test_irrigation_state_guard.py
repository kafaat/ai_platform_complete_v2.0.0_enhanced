"""اختبارات بوّابة اتّساق/نضارة حالة الريّ (WS-D.2) — نقيّة، fail-closed، لا قصّ."""

from api.irrigation_state_guard import assess_irrigation_state


def test_ready_when_consistent_and_fresh():
    out = assess_irrigation_state(
        depletion_mm=48.0, taw_mm=90.0, ledger_age_hours=10.0, taw_source="soil_lab"
    )
    assert out["status"] == "recommendation_ready"
    assert out["available"] is True
    assert out["depletion_fraction"] == round(48.0 / 90.0, 3)
    assert out["limitations"] == []  # مختبر + طازج ⇒ لا قيود


def test_missing_depletion_is_insufficient_not_zero():
    # مفقود ≠ صفر: غياب Dr ⇒ لا توصية (لا يُفترَض استنزاف صفر).
    out = assess_irrigation_state(depletion_mm=None, taw_mm=90.0)
    assert out["status"] == "insufficient_data"
    assert out["available"] is False
    assert "missing_depletion_mm" in out["limitations"]
    assert out["depletion_fraction"] is None


def test_missing_taw_is_insufficient():
    out = assess_irrigation_state(depletion_mm=48.0, taw_mm=None)
    assert out["status"] == "insufficient_data"
    assert out["available"] is False
    assert "missing_taw_mm" in out["limitations"]


def test_depletion_exceeds_taw_is_inconsistent_no_clamp():
    # Dr > TAW (اختلاف طوابع/خطأ تسوية) ⇒ inconsistent_state، unavailable، لا قصّ إلى TAW.
    out = assess_irrigation_state(depletion_mm=120.0, taw_mm=90.0, ledger_age_hours=1.0)
    assert out["status"] == "inconsistent_state"
    assert out["available"] is False
    assert "depletion_exceeds_taw" in out["limitations"]
    # الكسر يُبلَّغ للشفافيّة (>1) لكن لا تُنتَج توصية.
    assert out["depletion_fraction"] == round(120.0 / 90.0, 3)


def test_negative_depletion_is_inconsistent():
    out = assess_irrigation_state(depletion_mm=-5.0, taw_mm=90.0)
    assert out["status"] == "inconsistent_state"
    assert out["available"] is False


def test_taw_zero_is_inconsistent():
    out = assess_irrigation_state(depletion_mm=10.0, taw_mm=0.0)
    assert out["status"] == "inconsistent_state"
    assert out["available"] is False


def test_stale_ledger_is_limitation_not_block():
    # استنزاف قديم (> العتبة) ⇒ قيد مُعلَن، لا حجب (يبقى ready بتحذير).
    out = assess_irrigation_state(
        depletion_mm=48.0, taw_mm=90.0, ledger_age_hours=200.0, taw_source="soil_lab"
    )
    assert out["status"] == "recommendation_ready"
    assert out["available"] is True
    assert "stale_water_ledger" in out["limitations"]


def test_uncalibrated_taw_source_flagged():
    # TAW من نسيج احتياطيّ (غير معايَر) ⇒ قيد taw_uncalibrated (لا حجب).
    out = assess_irrigation_state(
        depletion_mm=48.0, taw_mm=90.0, ledger_age_hours=1.0, taw_source="texture_fallback"
    )
    assert out["available"] is True
    assert "taw_uncalibrated" in out["limitations"]


# ── Ledger bounds: unknown irrigation (upper bound) and unconfirmed forecast rain (lower bound) ──
_RAIN = {"forecast_rain_days": ["2026-11-29"], "forecast_rain_mm": 10.0}


def test_unknown_irrigation_alone_publishes_an_upper_bound():
    from api.irrigation_state_guard import LIMIT_DEPLETION_UPPER_BOUND, unknown_applied_water_state

    state, upper = unknown_applied_water_state(15.0, None, ["applied_water_unrecorded"], "lab")
    assert upper == 15.0 and state["available"] is False
    assert state["limitations"][0] == LIMIT_DEPLETION_UPPER_BOUND


def test_unknown_irrigation_with_forecast_rain_publishes_no_bound():
    """Unknown irrigation pushes the true depletion down, forecast rain that did not fall pushes it
    up: 30 + 5 - 10 (verified) - 10 (forecast) = 15, but with no rain and no extra water the
    field is at 25. The 15 bounds nothing, so no upper bound is published and both are named."""
    from api.irrigation_state_guard import LIMIT_DEPLETION_UNBOUNDED, unknown_applied_water_state
    from api.water_ledger_auto import FORECAST_RAIN_LIMITATION

    state, upper = unknown_applied_water_state(15.0, _RAIN, ["applied_water_unrecorded"], "lab")
    assert upper is None and state["available"] is False
    assert LIMIT_DEPLETION_UNBOUNDED in state["limitations"]
    assert FORECAST_RAIN_LIMITATION in state["limitations"]


def test_forecast_rain_is_named_and_the_verdict_is_judged_on_the_policy_trigger():
    from api.irrigation_state_guard import forecast_rain_bound_state, withhold_unproven_not_due
    from api.water_ledger_auto import FORECAST_RAIN_LIMITATION

    state = assess_irrigation_state(depletion_mm=20.0, taw_mm=100.0, ledger_age_hours=5.0)
    named = forecast_rain_bound_state(state, _RAIN)
    assert named["available"] is True and FORECAST_RAIN_LIMITATION in named["limitations"]
    assert forecast_rain_bound_state(state, None) == state
    defer = {"should_irrigate": False, "trigger_reason": "defer_below_trigger"}
    due = {"should_irrigate": True, "trigger_reason": "depletion_at_or_above_trigger"}
    hold = {"should_irrigate": False, "trigger_reason": "forecast_rain_hold_requires_reassessment"}
    assert withhold_unproven_not_due(defer, _RAIN) is True
    assert withhold_unproven_not_due(due, _RAIN) is False
    assert withhold_unproven_not_due(defer, None) is False
    assert withhold_unproven_not_due(hold, _RAIN) is False  # a forecast hold is its own verdict


def test_the_lowest_plausible_efficiency_is_itself_accepted():
    """20 % on record is a poor field, not a typing error; 19.99 % is refused by name."""
    from decimal import Decimal

    from api.irrigation_closed_loop_runtime import application_efficiency_fraction
    from api.irrigation_state_guard import efficiency_problem, state_depth_to_pump

    lowest = application_efficiency_fraction(Decimal("20.00"))
    below = application_efficiency_fraction(Decimal("19.99"))
    assert efficiency_problem(lowest) is None
    assert efficiency_problem(below) == "application_efficiency_implausible"
    for efficiency, gross in ((lowest, 50.0), (below, None)):
        rec = {"should_irrigate": True, "target_refill_mm": 10.0}
        state_depth_to_pump(rec, {"application_efficiency": efficiency, "source_blocker": None})
        assert rec["application"]["gross_refill_mm"] == gross
