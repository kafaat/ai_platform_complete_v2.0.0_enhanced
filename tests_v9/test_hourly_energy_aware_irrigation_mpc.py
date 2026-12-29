import sys
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

API = Path(__file__).resolve().parents[1] / "services" / "sahool-platform" / "api"
sys.path.insert(0, str(API))

from hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc  # noqa: E402

H = "a" * 64
NOW = datetime(2026, 7, 13, 6, tzinfo=UTC)


def water(dr=70.0, eligible=True):
    return {
        "operational_eligible": eligible,
        "taw_mm": 120.0,
        "raw_mm": 60.0,
        "depletion_mm": dr,
        "water_state_digest": H,
        "weather_snapshot_digest": "b" * 64,
        "soil_profile_digest": "c" * 64,
        "season_state_digest": "d" * 64,
    }


def capability():
    return {
        "status": "verified",
        "maximum_flow_lps": 50.0,
        "maximum_daily_depth_mm": 15.0,
        "maximum_safe_depth_mm_event": 10.0,
        "specific_energy_kwh_m3": 0.3,
        "pump_starting_kva": 25.0,
        "required_energy_load_ids": ["pump-1", "pivot-1"],
        "required_electrical_power_kw": 59.0,
        "irrigation_capability_digest": "e" * 64,
    }


def gate(executable=True):
    return {
        "status": "executable" if executable else "blocked",
        "execution_allowed": executable,
        "executability_digest": "f" * 64,
    }


def forecast(hours=24, power=100.0, cost=0.2):
    rows = []
    for i in range(hours):
        rows.append(
            {
                "hour": (NOW + timedelta(hours=i)).isoformat(),
                "etc_mm": 0.2,
                "effective_rain_mm": 0.0,
                "maximum_available_power_kw": power,
                "maximum_starting_kva": 100.0,
                "energy_cost_per_kwh": cost + (0.1 if i < 4 else 0.0),
                "renewable_fraction": 0.8 if 6 <= i <= 16 else 0.2,
                "permitted_load_ids": ["pump-1", "pivot-1"],
                "energy_window_digest": str(i % 10) * 64,
            }
        )
    return rows


def solve(**kwargs):
    params = dict(
        tenant_id="tenant-1",
        field_id="field-1",
        season_id="season-1",
        canonical_water_state=water(),
        irrigation_capability=capability(),
        commissioning_gate=gate(),
        hourly_forecast=forecast(),
        area_ha=50.0,
    )
    params.update(kwargs)
    return solve_hourly_energy_aware_mpc(**params)


def test_builds_hourly_recommendation_only_schedule():
    result = solve()
    assert result.status in {"verified", "degraded"}
    assert result.decision == "irrigate"
    assert result.execution_allowed is False
    assert result.recommendation_only is True
    assert result.actions
    assert len(result.schedule_digest) == 64
    assert result.objectives["j2_total_energy_kwh"] > 0


def test_commissioning_gate_blocks():
    result = solve(commissioning_gate=gate(False))
    assert result.status == "blocked"
    assert "COMMISSIONING_EXECUTABILITY_GATE_REQUIRED" in result.blocking_reasons


def test_non_operational_water_state_blocks():
    result = solve(canonical_water_state=water(eligible=False))
    assert "CANONICAL_WATER_STATE_NOT_OPERATIONAL" in result.blocking_reasons


def test_no_energy_window_blocks():
    result = solve(hourly_forecast=forecast(power=1.0))
    assert result.status == "blocked"
    assert "NO_FEASIBLE_HOURLY_ENERGY_WINDOW" in result.blocking_reasons


def test_hold_when_refill_not_needed():
    result = solve(canonical_water_state=water(dr=10.0), hourly_forecast=forecast(hours=4))
    assert result.decision == "hold"
    assert result.scheduled_irrigation_mm == 0


def test_digest_changes_when_energy_cost_changes():
    first = solve(hourly_forecast=forecast(cost=0.1))
    second = solve(hourly_forecast=forecast(cost=0.4))
    assert first.schedule_digest != second.schedule_digest


def test_missing_source_digest_blocks():
    bad = water()
    bad["soil_profile_digest"] = ""
    result = solve(canonical_water_state=bad)
    assert "COMPLETE_CANONICAL_SOURCE_DIGESTS_REQUIRED" in result.blocking_reasons


def test_required_load_not_permitted_blocks_windows():
    rows = forecast()
    for row in rows:
        row["permitted_load_ids"] = ["pivot-1"]
    result = solve(hourly_forecast=rows)
    assert "NO_FEASIBLE_HOURLY_ENERGY_WINDOW" in result.blocking_reasons


@pytest.mark.parametrize(("power", "runs"), [(58.0, False), (59.0, True)])
def test_the_hour_carries_the_pump_and_the_drive_together(power, runs):
    result = solve(hourly_forecast=forecast(power=power))  # the pump alone draws 54 kW
    assert bool(result.actions) is runs
    assert ("NO_FEASIBLE_HOURLY_ENERGY_WINDOW" in result.blocking_reasons) is not runs


@pytest.mark.parametrize("power", [None, 0.0, float("nan"), "59"])
def test_an_unknown_total_power_blocks(power):
    result = solve(irrigation_capability={**capability(), "required_electrical_power_kw": power})
    assert result.blocking_reasons == ["REQUIRED_ELECTRICAL_POWER_UNKNOWN"]


@pytest.mark.parametrize(
    ("runtime_minutes", "minimum_off_hours", "offsets", "expected"),
    [
        (60, 1, [0, 60, 120, 180], [0, 120]),
        (30, 1, [0, 89, 90], [0, 90]),
        (30, 0, [0, 29, 30], [0, 30]),
    ],
)
def test_next_start_respects_off_time_after_pump_stops(
    runtime_minutes, minimum_off_hours, offsets, expected
):
    rows = forecast(hours=len(offsets))
    for row, offset in zip(rows, offsets, strict=True):
        row["hour"] = (NOW + timedelta(minutes=offset)).isoformat()
    # With 50 L/s over 50 ha, 0.006 mm is exactly one minute of pumping.
    cap = {**capability(), "maximum_safe_depth_mm_event": 0.006 * runtime_minutes}
    result = solve(
        irrigation_capability=cap, hourly_forecast=rows, minimum_off_hours=minimum_off_hours
    )

    assert [datetime.fromisoformat(a["hour"]) for a in result.actions] == [
        NOW + timedelta(minutes=offset) for offset in expected
    ]
    assert all(a["runtime_minutes"] == runtime_minutes for a in result.actions)


def test_fractional_off_hours_allows_restart_at_exact_microsecond_boundary():
    restart = NOW + timedelta(minutes=30, seconds=504)
    rows = forecast(hours=3)
    for row, when in zip(rows, [NOW, restart - timedelta(microseconds=1), restart], strict=True):
        row["hour"] = when.isoformat()
    cap = {**capability(), "maximum_safe_depth_mm_event": 0.18}

    result = solve(irrigation_capability=cap, hourly_forecast=rows, minimum_off_hours=0.14)

    assert [datetime.fromisoformat(a["hour"]) for a in result.actions] == [NOW, restart]
    assert result.actions[0]["runtime_minutes"] == 30


@pytest.mark.parametrize(
    "invalid", [-1, -0.25, float("nan"), float("inf"), float("-inf"), True, False, "1", None]
)
def test_invalid_minimum_off_hours_blocks_schedule(invalid):
    result = solve(minimum_off_hours=invalid)
    assert result.status == "blocked"
    assert result.blocking_reasons == ["INVALID_MINIMUM_OFF_HOURS"]
    assert result.actions == []
    assert result.execution_allowed is False


def test_daily_depth_accumulates_across_actions_and_renews_at_utc_midnight():
    rows = forecast(hours=8)
    # All eight rows have the same local date, but UTC midnight falls between them.
    local_midnight = datetime(2026, 7, 14, tzinfo=timezone(timedelta(hours=4)))
    for index, row in enumerate(rows):
        row["hour"] = (local_midnight + timedelta(hours=index)).isoformat()
    cap = {**capability(), "maximum_daily_depth_mm": 6.0, "maximum_safe_depth_mm_event": 4.0}
    result = solve(irrigation_capability=cap, area_ha=4.5, hourly_forecast=rows)

    assert [(a["hour"], a["irrigation_depth_mm"]) for a in result.actions] == [
        ("2026-07-13T20:00:00Z", 4.0),
        ("2026-07-13T22:00:00Z", 2.0),
        ("2026-07-14T00:00:00Z", 4.0),
        ("2026-07-14T02:00:00Z", 2.0),
    ]
    assert result.scheduled_irrigation_mm == 12.0
    assert result.status == "degraded"
    assert result.execution_allowed is False


def test_seasonal_volume_is_shared_across_all_days_in_one_schedule():
    cap = {**capability(), "remaining_seasonal_volume_m3": 95.0}
    rows = forecast(hours=3)
    for index, row in enumerate(rows):
        row["hour"] = (NOW.replace(hour=23) + timedelta(hours=index)).isoformat()
    result = solve(
        irrigation_capability=cap,
        hourly_forecast=rows,
        area_ha=0.5,
        minimum_runtime_minutes=1,
    )

    assert [a["irrigation_volume_m3"] for a in result.actions] == [50.0, 45.0]
    assert result.scheduled_volume_m3 == 95.0
    assert result.status == "degraded"
    assert result.recommendation_only is True


@pytest.mark.parametrize("invalid", [-1, "missing", True, float("nan"), float("inf")])
def test_malformed_seasonal_balance_blocks(invalid):
    result = solve(irrigation_capability={**capability(), "remaining_seasonal_volume_m3": invalid})
    assert result.status == "blocked"
    assert result.actions == []
    assert "INVALID_REMAINING_SEASONAL_VOLUME" in result.blocking_reasons


def test_large_finite_seasonal_allocation_is_nonbinding():
    unlimited = solve()
    large = solve(irrigation_capability={**capability(), "remaining_seasonal_volume_m3": 1e30})
    assert large == unlimited


def test_tiny_budget_cannot_cut_a_final_refill_below_minimum_runtime():
    # Existing policy permits a short final 5 mm refill. The budget allows only 2 mm.
    args = {"canonical_water_state": water(dr=35.0), "area_ha": 1.0}
    assert solve(**args).scheduled_irrigation_mm == 5.0
    cap = {**capability(), "remaining_seasonal_volume_m3": 20.0}
    limited = solve(**args, irrigation_capability=cap)
    assert limited.actions == []
    assert limited.status == "degraded"


def test_zero_seasonal_balance_blocks_irrigation():
    result = solve(irrigation_capability={**capability(), "remaining_seasonal_volume_m3": 0})
    assert result.status == "blocked"
    assert result.scheduled_volume_m3 == 0
    assert "SEASONAL_WATER_ALLOCATION_EXHAUSTED" in result.blocking_reasons


def test_fractional_published_actions_stay_inside_both_budgets():
    cap = {
        **capability(),
        "remaining_seasonal_volume_m3": 3.000003,
        "maximum_daily_depth_mm": 1.000001,
        "maximum_safe_depth_mm_event": 0.3333338,
    }
    result = solve(
        irrigation_capability=cap,
        hourly_forecast=forecast(hours=8),
        area_ha=0.3,
        minimum_runtime_minutes=0,
    )
    total_depth = sum(Decimal(str(action["irrigation_depth_mm"])) for action in result.actions)
    total_volume = sum(Decimal(str(action["irrigation_volume_m3"])) for action in result.actions)
    assert Decimal("0.99999") <= total_depth <= Decimal("1.000001")
    assert Decimal("2.99999") <= total_volume <= Decimal("3.000003")


# IRRIGATION-AQUIFER-ALLOCATION-UNVERIFIED-01: the approved shared-aquifer share is one more
# hard ceiling on the schedule's running volume balance, next to the seasonal balance.
AQUIFER_DIGEST = "9" * 64


def solve_with_aquifer(remaining, *, seasonal=None, digest=AQUIFER_DIGEST):
    cap = capability()
    if seasonal is not None:
        cap["remaining_seasonal_volume_m3"] = seasonal
    return solve(
        irrigation_capability=cap,
        area_ha=5.0,
        minimum_runtime_minutes=1,
        water_allocation={"remaining_m3": remaining, "digest": digest},
    )


@pytest.mark.parametrize(
    ("remaining", "digest"),
    [
        (-1, AQUIFER_DIGEST),
        ("nan", AQUIFER_DIGEST),
        (float("inf"), AQUIFER_DIGEST),
        (True, AQUIFER_DIGEST),
        ("missing", AQUIFER_DIGEST),
        (None, AQUIFER_DIGEST),
        (200, AQUIFER_DIGEST[:63]),
        (200, ""),
    ],
)
def test_malformed_aquifer_allocation_blocks(remaining, digest):
    result = solve_with_aquifer(remaining, digest=digest)
    assert result.status == "blocked"
    assert result.actions == []
    assert "INVALID_AQUIFER_ALLOCATION" in result.blocking_reasons


@pytest.mark.parametrize(
    ("seasonal", "aquifer", "ceiling"),
    [(None, 200, 200), (500, 200, 200), (100, 200, 100), (500, "200.0000009", 200)],
)
def test_the_smaller_of_seasonal_and_aquifer_balance_caps_the_schedule(seasonal, aquifer, ceiling):
    unlimited = solve(irrigation_capability=capability(), area_ha=5.0, minimum_runtime_minutes=1)
    assert unlimited.scheduled_volume_m3 > 500  # both ceilings below bind
    result = solve_with_aquifer(aquifer, seasonal=seasonal)
    assert result.decision == "irrigate"
    assert result.scheduled_volume_m3 == ceiling
    published = sum(Decimal(str(action["irrigation_volume_m3"])) for action in result.actions)
    assert published <= Decimal(ceiling)
    assert result.source_digests["aquifer_allocation_digest"] == AQUIFER_DIGEST


def test_zero_aquifer_allocation_blocks_irrigation():
    result = solve_with_aquifer(0, seasonal=500)
    assert result.status == "blocked"
    assert result.actions == []
    assert result.scheduled_volume_m3 == 0
    assert "AQUIFER_ALLOCATION_EXHAUSTED" in result.blocking_reasons


def test_the_aquifer_digest_changes_the_schedule_digest():
    first = solve_with_aquifer(200)
    second = solve_with_aquifer(200, digest="8" * 64)
    assert first.actions == second.actions
    assert first.schedule_digest != second.schedule_digest


pytestmark = pytest.mark.unit


def test_hold_schedule_digest_binds_horizon():
    first = solve(canonical_water_state=water(dr=10.0), hourly_forecast=forecast(hours=4))
    second = solve(canonical_water_state=water(dr=10.0), hourly_forecast=forecast(hours=8))
    assert first.decision == second.decision == "hold"
    assert first.actions == second.actions == []
    assert first.horizon_hours != second.horizon_hours
    assert first.schedule_digest != second.schedule_digest


def test_hold_schedule_digest_binds_weather_hour_evidence():
    hours = forecast(hours=4)
    hours[0]["weather_hour_digest"] = "1" * 64
    first = solve(canonical_water_state=water(dr=10.0), hourly_forecast=hours)
    hours[0]["weather_hour_digest"] = "2" * 64
    second = solve(canonical_water_state=water(dr=10.0), hourly_forecast=hours)
    assert first.decision == second.decision == "hold"
    assert first.objectives == second.objectives
    assert first.schedule_digest != second.schedule_digest


def test_hourly_digest_is_stable_and_ignores_unused_hours():
    hours = forecast(hours=5)
    first = solve(hourly_forecast=hours, maximum_horizon_hours=4)
    hours[4]["weather_hour_digest"] = "9" * 64
    second = solve(hourly_forecast=hours, maximum_horizon_hours=4)
    assert first.schedule_digest == second.schedule_digest
    assert first.to_dict() == second.to_dict()


def test_blocked_schedule_digest_binds_weather_hour_evidence():
    hours = forecast(hours=4)
    first = solve(commissioning_gate=gate(False), hourly_forecast=hours)
    hours[0]["weather_hour_digest"] = "2" * 64
    second = solve(commissioning_gate=gate(False), hourly_forecast=hours)
    assert first.status == second.status == "blocked"
    assert first.blocking_reasons == second.blocking_reasons
    assert first.schedule_digest != second.schedule_digest


def test_schedule_binds_hourly_weather_product_digest():
    first = solve(hourly_weather_product_digest="1" * 64)
    second = solve(hourly_weather_product_digest="2" * 64)
    assert first.actions == second.actions
    assert first.source_digests["hourly_weather_product_digest"] == "1" * 64
    assert first.schedule_digest != second.schedule_digest


def test_an_efficiency_converts_pumped_quantities_and_leaves_net_depths():
    """The machine's 20 mm a day is pumped: at 0.80 it stores 16 mm. The event cap is net."""
    net, gross = solve(area_ha=10), solve(area_ha=10, application_efficiency=0.8)
    assert net.actions and gross.actions
    for result, efficiency in ((net, 1.0), (gross, 0.8)):
        for action in result.actions:
            assert action["irrigation_volume_m3"] == pytest.approx(
                action["irrigation_depth_mm"] * 10 * 10 / efficiency, rel=1e-5
            )
    assert gross.required_refill_mm == net.required_refill_mm

    # A daily ceiling below the refill: the pumped total of a day stays under it.
    cap = capability()
    cap["maximum_daily_depth_mm"] = 4.0
    capped = solve(irrigation_capability=cap, area_ha=10, application_efficiency=0.8)
    assert capped.actions
    daily = {}
    for action in capped.actions:
        day = action["hour"][:10]
        daily[day] = daily.get(day, 0.0) + action["irrigation_volume_m3"] / (10 * 10)
    assert 3.0 < max(daily.values()) <= 4.0 + 1e-6
