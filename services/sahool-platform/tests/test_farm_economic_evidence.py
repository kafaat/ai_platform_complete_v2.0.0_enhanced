"""Synthetic Farm180 evidence; absent and partial observations are not measured zero."""

import asyncio
from dataclasses import replace

from core.farm_closed_loop import build_economic_state
from core.farm_operations_ledger import (
    EnergyRecord,
    EnergySource,
    LedgerSummary,
    WaterRecord,
    ai_feature_row,
    fetch_ledger_summary_for_season,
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


class _ReadOnlyRows:
    def __init__(self, *, cost, total, measured, kwh):
        self.cost = cost
        self.total = total
        self.measured = measured
        self.kwh = kwh

    async def fetchrow(self, query, *args):
        return {
            "operation_count": 2,
            "total_cost": 0,
            "indirect_cost": 0,
            "syncable_cost": 0,
            "water_volume_m3": 100,
            "water_records_total": 2,
            "water_records_measured": 2,
            "energy_kwh": self.kwh,
            "energy_records_total": self.total,
            "energy_records_measured": self.measured,
            "diesel_liters": 0,
            "equipment_hours": 0,
            "labor_hours": 0,
        }

    async def fetch(self, query, *args):
        return [{"category": "water", "amount": self.cost}]


def _read(**kwargs):
    summary = asyncio.run(
        fetch_ledger_summary_for_season(
            _ReadOnlyRows(**kwargs), "synthetic-tenant", "synthetic-season", "USD"
        )
    )
    return build_economic_state("synthetic-season", summary, area_ha=50)


def test_null_water_cost_and_missing_energy_are_not_measured_zero():
    state = _read(cost=None, total=0, measured=0, kwh=0)
    assert state.water_cost_per_m3 is None
    assert state.energy_kwh_per_m3 is None


def test_explicit_zero_cost_and_energy_survive_reader():
    state = _read(cost=0, total=2, measured=2, kwh=0)
    assert state.water_cost_per_m3 == 0
    assert state.energy_kwh_per_m3 == 0


def test_partial_energy_rows_are_not_a_complete_season_ratio():
    state = _read(cost=0, total=2, measured=1, kwh=100)
    assert state.energy_kwh_per_m3 is None
    assert "energy_per_water_high" not in {r.code for r in state.recommendations}
