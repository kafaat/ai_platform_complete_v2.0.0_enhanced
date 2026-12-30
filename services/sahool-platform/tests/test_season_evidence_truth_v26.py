"""Season RUE/FAO-56 evidence guards: missing data must never become observed zero."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from api.season_simulation import (
    DayWeather,
    SimContext,
    SimWindowError,
    canonical_historical_days,
    plan_simulation_window,
    simulate_season,
)

pytestmark = pytest.mark.unit


def _context(
    *,
    gdd: list[float | None] | None = None,
    et0: list[float | None] | None = None,
    rain: float | None = 0.0,
    irrigation_mm_total: float | None = None,
) -> SimContext:
    n = 10
    return SimContext(
        crop="wheat",
        weather=[
            DayWeather(
                t_min_c=12.0,
                t_max_c=24.0,
                solar_mj_m2=19.0,
                et0_mm=4.0,
                rain_mm=rain,
            )
            for _ in range(n)
        ],
        gdd_daily_override=gdd,
        et0_daily_override=et0,
        irrigation_mm_total=irrigation_mm_total,
    )


def test_observed_zero_gdd_is_not_missing():
    out = simulate_season(_context(gdd=[0.0] * 10, irrigation_mm_total=1000.0))
    assert out.gdd_total == 0.0
    assert out.biomass_kg_ha == 0.0
    assert out.maturity_reached is False
    assert out.yield_kg_ha is None
    assert out.yield_status == "unavailable_immature"


def test_no_gdd_is_not_observed_zero_yield():
    out = simulate_season(_context(gdd=None))
    assert out.gdd_total is None
    assert out.maturity_reached is None
    assert out.lai_max is None
    assert out.biomass_kg_ha is None
    assert out.yield_kg_ha is None
    assert out.yield_low_kg_ha is None
    assert out.yield_status == "unavailable_missing_gdd"
    assert out.confidence == 0.0
    assert "GDD_SERIES_INCOMPLETE" in out.limitations


def test_one_missing_gdd_day_rejects_season_wide_yield():
    out = simulate_season(_context(gdd=[12.0] * 9 + [None]))
    assert out.gdd_total is None
    assert out.yield_kg_ha is None
    assert out.yield_status == "unavailable_missing_gdd"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, True])
def test_invalid_gdd_is_absence_not_zero(bad):
    out = simulate_season(_context(gdd=[12.0] * 9 + [bad]))
    assert out.gdd_total is None
    assert out.yield_status == "unavailable_missing_gdd"


def test_canonical_et0_none_cannot_fallback_to_legacy_day_value():
    gdd = [12.0] * 10
    out = simulate_season(_context(gdd=gdd, et0=[5.0] * 9 + [None]))
    assert out.water_need_mm is None
    assert out.water_stress_factor is None
    assert out.yield_kg_ha is None
    assert out.yield_status == "unavailable_missing_et0"


def test_missing_precipitation_is_not_zero_rain():
    out = simulate_season(_context(gdd=[12.0] * 10, rain=None))
    assert out.water_need_mm is not None
    assert out.water_supply_mm is None
    assert out.water_stress_factor is None
    assert out.yield_kg_ha is None
    assert out.yield_status == "unavailable_missing_precipitation"


def test_true_dry_weather_with_complete_inputs_withholds_harvest():
    # "Complete inputs" includes a recorded irrigation total — here an observed zero,
    # which is a known supply (water-stressed), unlike an unknown one.
    out = simulate_season(_context(gdd=[12.0] * 10, rain=0.0, irrigation_mm_total=0.0))
    assert out.water_need_mm is not None
    assert out.water_supply_mm == 0.0
    assert out.yield_kg_ha is None
    assert out.yield_status == "unavailable_zero_water_supply"


def test_empty_weather_has_no_fabricated_metrics():
    out = simulate_season(SimContext(crop="wheat", weather=[]))
    assert out.days_simulated == 0
    assert out.gdd_total is None
    assert out.yield_kg_ha is None
    assert out.water_need_mm is None
    assert out.yield_status == "unavailable_no_weather"


def _archive(start: date, count: int, *, expected: int | None = None) -> dict:
    """A canonical weather-service product whose coverage claims the full window."""
    n = expected if expected is not None else count
    end = start + timedelta(days=n - 1)
    return {
        "derived_from": "canonical_weather_state",
        "canonical_state_id": "wx-state",
        "source_snapshot_id": "wx-snapshot",
        "quality_status": "validated",
        "coverage": {
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "expected_days": n,
            "observed_days": n,
            "missing_days": 0,
            "coverage_ratio": 1.0,
        },
        "days": [
            {
                "date": (start + timedelta(days=i)).isoformat(),
                "temp_min_c": 10.0,
                "temp_max_c": 25.0,
            }
            for i in range(count)
        ],
    }


def test_valid_archive_day_sequence_is_accepted():
    start = date(2026, 1, 1)
    days = canonical_historical_days(_archive(start, 5), start=start, end=start + timedelta(days=4))
    assert len(days) == 5


def test_archive_missing_or_duplicate_days_is_rejected():
    """GDD/ET0 are aligned by position, so a gap or duplicate must refuse, not shift."""
    start = date(2026, 1, 1)
    end = start + timedelta(days=4)
    with pytest.raises(ValueError):
        canonical_historical_days(_archive(start, 4, expected=5), start=start, end=end)
    duplicate = _archive(start, 5)
    duplicate["days"][2]["date"] = duplicate["days"][1]["date"]
    with pytest.raises(ValueError):
        canonical_historical_days(duplicate, start=start, end=end)


def test_inverted_season_dates_are_refused_instead_of_extended():
    with pytest.raises(SimWindowError, match="يسبق تاريخ البذار"):
        plan_simulation_window(
            "wheat",
            date(2026, 4, 1),
            date(2026, 3, 25),
            date(2026, 11, 13),
            floor_days=160,
        )
