"""Synthetic Farm180 evidence; absent and partial observations are not measured zero."""

from dataclasses import replace

from core.farm_closed_loop import build_economic_state
from core.farm_operations_ledger import (
    EnergyRecord,
    EnergySource,
    LedgerSummary,
    WaterRecord,
    ai_feature_row,
    summarize_operational_records,
)


def _summary(
    *,
    price: dict[str, float],
    volume: float | None = 200_000,
    measured: int = 2,
    unmeasured: int = 0,
) -> LedgerSummary:
    return LedgerSummary(
        total_cost=100_000,
        direct_cost=70_000,
        indirect_cost=30_000,
        currency="USD",
        cost_breakdown=price,
        water_volume_m3=volume,
        energy_kwh=300_000,
        diesel_liters=0,
        equipment_hours=0,
        labor_hours=0,
        input_quantities={},
        record_count=2,
        syncable_cost=0,
        control_only=True,
        water_records_total=measured + unmeasured,
        water_records_measured=measured,
        water_records_unmeasured=unmeasured,
        energy_records_total=2,
        energy_records_measured=2,
    )


def test_pivot_a_unknown_water_price_is_not_zero():
    s = _summary(price={"fertilizer": 15_000})
    state = build_economic_state("synthetic-wheat-a-2026", s, area_ha=50)
    assert state.water_cost_per_m3 is None


def test_pivot_b_recorded_zero_water_price_is_distinct_from_unknown():
    s = _summary(price={"water": 0.0})
    state = build_economic_state("synthetic-wheat-b-2026", s, area_ha=50)
    assert state.water_cost_per_m3 == 0.0


def test_partial_season_water_does_not_become_a_season_total_per_hectare():
    s = _summary(price={"water": 40_000}, measured=1, unmeasured=1)
    state = build_economic_state("synthetic-wheat-a-2027", s, area_ha=50)
    assert state.water_m3_per_ha is None


def test_partial_water_does_not_price_the_full_season_against_a_subtotal():
    s = _summary(price={"water": 40_000}, measured=1, unmeasured=1)
    state = build_economic_state("synthetic-wheat-a-2027", s, area_ha=50)
    assert state.water_cost_per_m3 is None


def test_partial_water_does_not_assert_pumping_inefficiency():
    s = _summary(price={"water": 40_000}, measured=1, unmeasured=1)
    state = build_economic_state("synthetic-wheat-a-2027", s, area_ha=50)
    assert state.energy_kwh_per_m3 is None
    assert "energy_per_water_high" not in {r.code for r in state.recommendations}
    assert "indirect_cost_share_high" in {r.code for r in state.recommendations}


def test_complete_season_retains_water_and_energy_ratios():
    s = _summary(price={"water": 40_000})
    state = build_economic_state("synthetic-wheat-b-2027", s, area_ha=50)
    assert (state.water_m3_per_ha, state.water_cost_per_m3, state.energy_kwh_per_m3) == (
        4000,
        0.2,
        1.5,
    )
    assert "energy_per_water_high" in {r.code for r in state.recommendations}


def test_a_cold_store_does_not_make_the_pump_look_wasteful():
    """300,000 kWh in the season, of which the pump took 100,000 for 200,000 m³."""
    s = replace(_summary(price={"water": 40_000}), pumping_energy_kwh=100_000)
    state = build_economic_state("synthetic-wheat-b-2027", s, area_ha=50)
    assert state.energy_kwh_per_m3 == 0.5
    assert "energy_per_water_high" not in {r.code for r in state.recommendations}


def test_all_unmeasured_and_measured_zero_remain_distinct():
    s = _summary(price={"water": 0}, volume=None, measured=0, unmeasured=2)
    unknown = build_economic_state("synthetic-wheat-a-2028", s, area_ha=50)
    zero = build_economic_state(
        "synthetic-wheat-b-2028",
        replace(s, water_volume_m3=0, water_records_measured=2, water_records_unmeasured=0),
        area_ha=50,
    )
    assert unknown.water_m3_per_ha is None
    assert zero.water_m3_per_ha == 0
    assert unknown.water_cost_per_m3 is zero.water_cost_per_m3 is None


def test_a_season_without_an_area_or_any_water_record_has_no_ratio_and_no_fault():
    s = _summary(price={"water": 5}, volume=None, measured=0)
    for area in (None, 0):
        state = build_economic_state("synthetic-wheat-a-2030", s, area_ha=area)
        assert (state.cost_per_ha, state.water_m3_per_ha, state.water_cost_per_m3) == (None,) * 3
        assert state.energy_kwh_per_m3 is None
        assert "energy_per_water_high" not in {r.code for r in state.recommendations}


def test_a_small_plot_with_little_water_and_cost_keeps_its_ratios():
    """Zero is the limit of every ratio; less than one hectare, m3, kWh or unit of money is not."""
    s = replace(
        _summary(price={"water": 0.25}, volume=0.5),
        total_cost=0.8,
        direct_cost=0.4,
        indirect_cost=0.4,
        energy_kwh=0.75,
    )
    state = build_economic_state("synthetic-plot-2030", s, area_ha=0.5)
    ratios = (state.cost_per_ha, state.water_m3_per_ha, state.water_cost_per_m3)
    assert (*ratios, state.energy_kwh_per_m3) == (1.6, 1, 0.5, 1.5)
    codes = {r.code for r in state.recommendations}
    assert {"energy_per_water_high", "indirect_cost_share_high"} <= codes


def test_high_recorded_water_alone_remains_a_valid_lower_bound_warning():
    s = _summary(price={}, volume=450_000, measured=1, unmeasured=1)
    state = build_economic_state("synthetic-wheat-a-2029", s, area_ha=50)
    assert "water_use_high_per_ha" in {r.code for r in state.recommendations}


def test_partial_pivot_water_is_visible_but_not_a_seasonal_ratio():
    summary = _summary(price={}, measured=1, unmeasured=1)
    row = ai_feature_row(summary, area_ha=50)
    assert row["water_volume_m3"] == 200_000
    assert row["water_measurement"]["complete"] is False
    assert row["water_m3_per_ha"] is None
    assert row["kwh_per_m3"] is None


def test_complete_pivot_preserves_ratios():
    row = ai_feature_row(_summary(price={}), area_ha=50)
    assert row["water_measurement"]["complete"] is True
    assert row["water_m3_per_ha"] == 4000
    assert row["kwh_per_m3"] == 1.5


def test_unknown_and_measured_zero_are_not_conflated():
    summary = _summary(price={}, volume=None, measured=0, unmeasured=2)
    unknown = ai_feature_row(summary, area_ha=50)
    zero = ai_feature_row(
        replace(summary, water_volume_m3=0, water_records_measured=2, water_records_unmeasured=0),
        area_ha=50,
    )
    assert unknown["water_m3_per_ha"] is None
    assert zero["water_m3_per_ha"] == 0
    assert unknown["kwh_per_m3"] is zero["kwh_per_m3"] is None


def _state(energy):
    summary = summarize_operational_records(
        [],
        water=[WaterRecord("op1", "pivot-a", "well-a", "pivot-a", 4, 100, "meter")],
        energy=energy,
    )
    return summary, build_economic_state("synthetic-wheat-a", summary, area_ha=50)


def test_absent_energy_is_not_a_measured_zero():
    summary, state = _state([])
    assert state.energy_kwh_per_m3 is None
    assert ai_feature_row(summary, area_ha=50)["kwh_per_m3"] is None


def test_unmeasured_energy_is_not_a_measured_zero():
    summary, state = _state([EnergyRecord("op1", EnergySource.SOLAR)])
    assert state.energy_kwh_per_m3 is None
    assert ai_feature_row(summary, area_ha=50)["kwh_per_m3"] is None


def test_partial_energy_cannot_drive_efficiency_recommendation():
    summary, state = _state(
        [
            EnergyRecord("op1", EnergySource.SOLAR, kwh=100),
            EnergyRecord("op2", EnergySource.SOLAR),
        ]
    )
    assert summary.energy_kwh == 100
    assert state.energy_kwh_per_m3 is None
    assert "energy_per_water_high" not in {r.code for r in state.recommendations}
    assert ai_feature_row(summary, area_ha=50)["kwh_per_m3"] is None


def test_explicit_zero_energy_remains_zero():
    summary, state = _state([EnergyRecord("op1", EnergySource.SOLAR, kwh=0)])
    assert state.energy_kwh_per_m3 == 0
    assert ai_feature_row(summary, area_ha=50)["kwh_per_m3"] == 0


def test_complete_energy_retains_ratio_and_recommendation():
    summary, state = _state([EnergyRecord("op1", EnergySource.SOLAR, kwh=100)])
    assert state.energy_kwh_per_m3 == 1
    assert "energy_per_water_high" in {r.code for r in state.recommendations}
    assert ai_feature_row(summary, area_ha=50)["kwh_per_m3"] == 1
