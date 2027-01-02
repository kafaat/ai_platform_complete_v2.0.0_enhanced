"""اختبارات تتبّع مدخلات الإنتاج من البذرة للحصاد (offline).

يتحقّق من: النَسَب المرتّب (بذرة→مدخلات→حصاد)؛ صدق الكلفة الجزئيّة (لا تأليف
للغائب)؛ كلفة/هكتار وكلفة/طنّ بشروطها؛ وحالات الاكتمال/الجزئيّة/الفراغ.
"""

from core.engines.input_traceability import (
    InputApplication,
    TraceabilityState,
    build_input_ledger,
)


def _seed(cost=None):
    return InputApplication(activity_type="planting", product_name="بذور قمح", cost=cost)


def _fert(cost=None):
    return InputApplication(activity_type="fertilization", product_name="NPK", cost=cost)


def _spray(cost=None):
    return InputApplication(activity_type="spraying", product_name="مبيد فطري", cost=cost)


# ─── الفراغ ───────────────────────────────────────────────────────────────


def test_no_inputs_is_empty_state():
    out = build_input_ledger([], field_id="f1")
    assert out["state"] == TraceabilityState.NO_INPUTS.value
    assert out["total_cost"] == 0.0
    assert out["by_input_type"] == {}


# ─── التجميع + ترتيب النَسَب ──────────────────────────────────────────────


def test_groups_by_input_type_in_seed_to_harvest_order():
    out = build_input_ledger([_spray(cost=100), _seed(cost=500), _fert(cost=300)], field_id="f1")
    # الترتيب يبدأ بالبذرة ثمّ السماد ثمّ المبيد (نَسَب منطقي).
    assert list(out["by_input_type"].keys()) == ["seed", "fertilizer", "pesticide"]
    assert out["total_cost"] == 900.0


# ─── صدق الكلفة الجزئيّة (لا تأليف للغائب) ────────────────────────────────


def test_missing_cost_excluded_and_coverage_reported():
    out = build_input_ledger([_seed(cost=500), _fert(cost=None)], field_id="f1")
    # السماد بلا كلفة ⇒ لا يُضاف للإجمالي، والتغطية 50%.
    assert out["total_cost"] == 500.0
    assert out["cost_coverage"] == 0.5
    assert any("تغطية" in g for g in out["gaps_ar"])


# ─── الاقتصاد بشروطه ──────────────────────────────────────────────────────


def test_cost_per_ha_requires_area():
    no_area = build_input_ledger([_seed(cost=600)], field_id="f1")
    assert no_area["cost_per_ha"] is None
    with_area = build_input_ledger([_seed(cost=600)], field_id="f1", area_ha=3.0)
    assert with_area["cost_per_ha"] == 200.0


def test_cost_per_ton_requires_area_and_harvest():
    # كلفة 900، مساحة 3ha ⇒ 300/ha؛ إنتاجيّة 1.5 t/ha ⇒ 200/طنّ.
    out = build_input_ledger(
        [_seed(cost=500), _fert(cost=400)],
        field_id="f1",
        area_ha=3.0,
        harvest_yield_t_ha=1.5,
    )
    assert out["cost_per_ha"] == 300.0
    assert out["cost_per_ton"] == 200.0


def test_no_harvest_means_no_cost_per_ton():
    out = build_input_ledger([_seed(cost=600)], field_id="f1", area_ha=3.0)
    assert out["cost_per_ton"] is None
    assert any("حصاد" in g for g in out["gaps_ar"])


def test_cost_per_ton_uses_raw_values_not_double_rounded():
    # كلفة/طنّ تُحسب من القيم الخام total/(area·yield)، لا من cost_per_ha المقرّب.
    # total=10, area=3, yield=0.6 ⇒ خام 10/1.8=5.556→5.56 (لا 3.33/0.6=5.55).
    out = build_input_ledger([_seed(cost=10)], field_id="f1", area_ha=3.0, harvest_yield_t_ha=0.6)
    assert out["cost_per_ha"] == 3.33
    assert out["cost_per_ton"] == 5.56


# ─── الاكتمال ─────────────────────────────────────────────────────────────


def test_complete_state_needs_seed_harvest_and_full_cost():
    out = build_input_ledger(
        [_seed(cost=500), _fert(cost=400)],
        field_id="f1",
        area_ha=2.0,
        harvest_yield_t_ha=2.0,
    )
    assert out["state"] == TraceabilityState.COMPLETE.value


def test_partial_when_seed_missing():
    out = build_input_ledger([_fert(cost=400)], field_id="f1", area_ha=2.0, harvest_yield_t_ha=2.0)
    assert out["state"] == TraceabilityState.PARTIAL.value
    assert any("بذر" in g for g in out["gaps_ar"])


def test_one_missing_cost_rounding_to_full_is_partial():
    ledger = build_input_ledger([_seed(1)] * 3000 + [_fert()], field_id="f", harvest_quantity_t=2)
    assert ledger["state"] == "partial"
    assert ledger["cost_coverage"] < 1


def test_weighed_harvest_cannot_fall_back_to_yield_on_zero_or_invalid_mass():
    for mass in [0, -1, True, float("nan"), float("inf")]:
        ledger = build_input_ledger(
            [_seed(1)], field_id="f", area_ha=4, harvest_quantity_t=mass, harvest_yield_t_ha=3
        )
        assert ledger["cost_per_ton"] is None and ledger["state"] == "partial"


def test_unknown_cost_and_explicit_zero_are_distinct():
    for cost, ratio in [(None, None), (True, None), (float("inf"), None), (0, 0)]:
        ledger = build_input_ledger([_seed(cost)], field_id="f", area_ha=4, harvest_quantity_t=2)
        assert ledger["cost_per_ton"] == ledger["cost_per_ha"] == ratio


def test_ledger_rounds_costs_and_amounts_after_aggregation():
    rows = [InputApplication("planting", quantity=0.0004, unit="kg", cost=0.004)] * 10
    ledger = build_input_ledger(rows, field_id="f", harvest_quantity_t=2)
    assert ledger["total_cost"] == 0.04
    assert ledger["quantities"][0]["quantity"] == 0.004
    assert ledger["cost_per_ton"] == 0.02 and ledger["state"] == "complete"


def test_overflow_in_aggregate_never_publishes_a_complete_or_non_json_ledger():
    import json

    huge = InputApplication("planting", quantity=1e308, unit="kg", cost=1e308)
    for rows in ([huge, huge], [huge, _fert(1e308)]):
        ledger = build_input_ledger(rows, field_id="f", area_ha=1, harvest_quantity_t=1)
        assert ledger["state"] == "partial" and ledger["total_cost"] is None
        assert ledger["cost_per_ha"] is None and ledger["cost_per_ton"] is None
        assert ledger["gaps_ar"]
        json.dumps(ledger, allow_nan=False)
    ledger = build_input_ledger([huge, huge, _seed(2)], field_id="f", harvest_quantity_t=1)
    assert ledger["by_input_type"]["seed"]["cost"] is None
    assert ledger["quantities"][0]["quantity"] is None


def test_quantity_overflow_is_local_to_the_group_and_does_not_erase_valid_costs():
    huge = InputApplication("planting", quantity=1e308, unit="kg", cost=2)
    rows = [huge, huge, InputApplication("planting", quantity=2, unit="L", cost=3)]
    ledger = build_input_ledger(rows, field_id="f", area_ha=1, harvest_quantity_t=1)
    assert ledger["state"] == "partial"
    assert ledger["total_cost"] == 7
    assert {r["unit"]: r["quantity"] for r in ledger["quantities"]} == {"L": 2, "kg": None}


def test_unrepresentable_input_amount_is_not_zero_or_complete_cost():
    import json

    row = InputApplication("planting", quantity=10**400, unit="kg", cost=10**400)
    ledger = build_input_ledger([row, _fert(3)], field_id="f", area_ha=1, harvest_quantity_t=1)
    assert ledger["state"] == "partial"
    assert ledger["total_cost"] == 3 and ledger["cost_coverage"] == 0.5
    assert next(r["quantity"] for r in ledger["quantities"] if r["unit"] == "kg") is None
    assert ledger["gaps_ar"]
    json.dumps(ledger, allow_nan=False)
