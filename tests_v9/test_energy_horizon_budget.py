import pytest
from api.canonical_energy_microgrid_capability import (
    _digest,
    build_canonical_energy_microgrid_capability,
    energy_capability_to_mpc_constraints,
    energy_matches_loads,
)


def _horizon_product(*, battery_changes=None, weather_hours=None, grid=None, pv_capacity_kwp=0):
    """Synthetic Farm180 shared source: no actual equipment rating is inferred."""
    battery = {
        "chemistry": "lifepo4",
        "soc_percent": 70.0,
        "state_of_health_percent": 95.0,
        "usable_energy_kwh": 160.0,
        "maximum_charge_kw": 50.0,
        "maximum_discharge_kw": 60.0,
        "minimum_soc_percent": 15.0,
        "emergency_reserve_percent": 20.0,
        "temperature_c": 28.0,
        "bms_status": "ready",
        "certification_status": "certified",
        "evidence_digest": "b" * 64,
        "available_discharge_energy_kwh": 100.0,
    }
    battery.update(battery_changes or {})
    loads = [
        {
            "load_id": name,
            "load_type": "main_pump" if name == "pump" else "pivot_drive",
            "rated_kw": kw,
            "starting_kva": kw,
            "priority": priority,
            "certification_status": "certified",
            "evidence_digest": "c" * 64,
        }
        for name, kw, priority in [("pump", 45, 1), ("pivot-a", 8, 2), ("pivot-b", 8, 3)]
    ]
    weather = [
        {
            "hour": f"2026-07-13T{hour:02d}:00:00Z",
            "solar_radiation_w_m2": 0,
            "temperature_c": 25,
            "quality": "forecast",
            "snapshot_digest": f"{hour:064x}",
        }
        for hour in (20, 21, 22)
    ]
    result = build_canonical_energy_microgrid_capability(
        tenant_id="synthetic-tenant",
        project_id="synthetic-farm180",
        system={
            "energy_system_id": "shared-source",
            "certification_status": "certified",
            "quality": "field_validated",
            "pv_capacity_kwp": pv_capacity_kwp,
            "inverter_continuous_kw": 80,
            "inverter_peak_kva": 120,
            "evidence_digest": "a" * 64,
        },
        battery=battery,
        generator=None,
        grid=grid,
        loads=loads,
        weather_hours=weather if weather_hours is None else weather_hours,
    )
    return result, loads, weather


def test_shared_source_does_not_offer_same_battery_energy_each_hour():
    result, loads, _ = _horizon_product()
    assert result.operational_eligible
    constraints = energy_capability_to_mpc_constraints(result)
    windows = constraints["hourly_energy_envelopes"]
    assert [w["maximum_battery_discharge_kw"] for w in windows] == [60, 40, 0]
    assert [w["maximum_available_power_kw"] for w in windows] == [60, 40, 0]
    assert [w["permitted_load_ids"] for w in windows] == [
        ["pump", "pivot-a"],
        ["pivot-a", "pivot-b"],
        [],
    ]
    assert energy_matches_loads(result.to_dict(), loads)


@pytest.mark.parametrize(
    "changes",
    [
        {"available_discharge_energy_kwh": None},
        {"available_discharge_energy_kwh": 0},
        {"available_discharge_energy_kwh": 161},
        {"certification_status": "draft"},
        {"evidence_digest": None},
        {"soc_percent": 20},
    ],
)
def test_uncertified_or_unavailable_battery_budget_never_adds_power(changes):
    result, _, _ = _horizon_product(battery_changes=changes)
    assert all(w["battery_discharge_limit_kw"] == 0 for w in result.hourly_envelopes)
    assert all(w["permitted_load_ids"] == [] for w in result.hourly_envelopes)


def test_grid_remains_available_without_battery_energy_proof():
    result, _, _ = _horizon_product(
        battery_changes={"available_discharge_energy_kwh": None},
        grid={
            "available": True,
            "contracted_kw": 53,
            "starting_kva": 120,
            "voltage_within_limits": True,
            "frequency_within_limits": True,
        },
    )
    assert result.operational_eligible
    assert all(w["permitted_load_ids"] == ["pump", "pivot-a"] for w in result.hourly_envelopes)
    assert all(w["maximum_continuous_load_kw"] == 53 for w in result.hourly_envelopes)


def test_overlapping_forecast_hours_do_not_publish_operational_energy():
    _, _, weather = _horizon_product()
    weather[1]["hour"] = "2026-07-13T20:30:00Z"
    result, _, _ = _horizon_product(weather_hours=weather)
    assert not result.operational_eligible
    assert energy_capability_to_mpc_constraints(result)["status"] == "blocked"


def test_previous_product_needs_requalification():
    result, loads, _ = _horizon_product()
    payload = {**result.to_dict(), "product_version": "energy-microgrid-capability/1.1.0"}
    payload["capability_digest"] = _digest(
        {k: v for k, v in payload.items() if k != "capability_digest"}
    )
    assert not energy_matches_loads(payload, loads)
    assert energy_capability_to_mpc_constraints(payload)["status"] == "blocked"


def test_positive_budget_below_precision_does_not_round_up():
    result, _, _ = _horizon_product(battery_changes={"available_discharge_energy_kwh": 0.0000009})
    assert all(w["battery_discharge_limit_kw"] == 0 for w in result.hourly_envelopes)


def test_pv_forecast_does_not_recharge_budget():
    _, _, weather = _horizon_product()
    weather[1]["solar_radiation_w_m2"] = 1000
    result, _, _ = _horizon_product(
        battery_changes={"available_discharge_energy_kwh": 60},
        weather_hours=weather,
        pv_capacity_kwp=100,
    )
    assert result.hourly_envelopes[1]["pv_available_kw"] > 0
    assert [w["battery_discharge_limit_kw"] for w in result.hourly_envelopes] == [60, 0, 0]


pytestmark = pytest.mark.unit


_NEEDED = "battery discharge unavailable; certified AC energy above reserve required"


def _offered(result):
    return [w["battery_discharge_limit_kw"] for w in result.hourly_envelopes]


def _hours(*hours, sun=0):
    return [
        {
            "hour": hour,
            "solar_radiation_w_m2": sun,
            "temperature_c": 25,
            "quality": "forecast",
            "snapshot_digest": "d" * 64,
        }
        for hour in hours
    ]


def _budget(result):
    return result.evidence["battery_horizon_ac_budget_kwh"]


def test_sun_leaves_the_battery_only_the_free_inverter_power():
    """80 kW inverter; 50 kWp at 1000 W/m2 and 25 C gives 37.72 kW, so 42.28 kW stay free."""
    weather = _hours(
        "2026-07-13T10:00:00Z", "2026-07-13T11:00:00Z", "2026-07-13T12:00:00Z", sun=1000
    )
    result, _, _ = _horizon_product(weather_hours=weather, pv_capacity_kwp=50)
    assert _offered(result) == [42.28, 42.28, 15.44]
    assert [w["maximum_continuous_load_kw"] for w in result.hourly_envelopes] == [80, 80, 53.16]


def test_sun_above_the_inverter_neither_adds_power_nor_refills_the_budget():
    weather = _hours("2026-07-13T12:00:00Z", sun=1000)
    weather += _hours("2026-07-13T20:00:00Z", "2026-07-13T21:00:00Z", "2026-07-13T22:00:00Z")
    result, _, _ = _horizon_product(weather_hours=weather, pv_capacity_kwp=200)
    assert result.hourly_envelopes[0]["pv_available_kw"] > 80
    assert result.hourly_envelopes[0]["maximum_continuous_load_kw"] == 80
    assert _offered(result) == [0, 60, 40, 0]


@pytest.mark.parametrize(
    "changes",
    [
        {"available_discharge_energy_kwh": -100.0},
        {"available_discharge_energy_kwh": float("nan")},
        {"available_discharge_energy_kwh": float("inf")},
        {"available_discharge_energy_kwh": True},
        {"available_discharge_energy_kwh": "100"},
        {"evidence_digest": "b" * 63},
        {"evidence_digest": "g" * 64},
        {"soc_percent": 120.0},
        {"emergency_reserve_percent": -5.0},
        {"minimum_soc_percent": -5.0},
    ],
)
def test_an_unusable_battery_reading_offers_nothing_and_says_why(changes):
    result, _, _ = _horizon_product(battery_changes=changes)
    assert _offered(result) == [0, 0, 0]
    assert _budget(result) == 0
    assert result.limitations == [_NEEDED]


def test_a_missing_reading_is_said_and_a_certified_zero_is_not_called_missing():
    missing, _, _ = _horizon_product(battery_changes={"available_discharge_energy_kwh": None})
    assert missing.limitations == [_NEEDED]
    empty, _, _ = _horizon_product(battery_changes={"available_discharge_energy_kwh": 0})
    assert empty.limitations == []
    idle, _, _ = _horizon_product(
        battery_changes={"available_discharge_energy_kwh": None, "maximum_discharge_kw": 0}
    )
    assert idle.limitations == []


def test_the_whole_usable_energy_is_accepted_and_the_budget_is_recorded():
    full, _, _ = _horizon_product(battery_changes={"available_discharge_energy_kwh": 160.0})
    assert _offered(full) == [60, 60, 40]
    assert _budget(full) == 160


def test_at_the_reserve_no_budget_is_recorded():
    result, _, _ = _horizon_product(battery_changes={"soc_percent": 20.0})
    assert _budget(result) == 0
    assert result.limitations == ["battery reserve protected; discharge unavailable"]


@pytest.mark.parametrize(
    "hours",
    [
        ("2026-07-13T22:00:00Z", "2026-07-13T21:00:00Z", "2026-07-13T20:00:00Z"),
        ("2026-07-13T20:00:00Z", "2026-07-13T20:00:00Z"),
        ("2026-07-13T20:00:00Z", "2026-07-13T23:00:00+03:00"),
        ("2026-07-13T20:00:00Z", "2026-07-13T21:00:00Z", "2026-07-13T21:30:00Z"),
    ],
)
def test_unordered_repeated_or_later_overlapping_hours_are_named(hours):
    result, _, _ = _horizon_product(weather_hours=_hours(*hours))
    assert not result.operational_eligible
    assert result.blocking_reasons == ["NON_OVERLAPPING_ORDERED_ENERGY_HOURS_REQUIRED"]


def test_consecutive_hours_in_two_time_zones_are_accepted():
    result, _, _ = _horizon_product(
        weather_hours=_hours("2026-07-13T20:00:00Z", "2026-07-14T00:00:00+03:00")
    )
    assert result.operational_eligible
    assert _offered(result) == [60, 40]


def test_a_gap_or_a_new_day_does_not_refill_the_budget():
    result, _, _ = _horizon_product(
        weather_hours=_hours(
            "2026-07-13T20:00:00Z",
            "2026-07-13T23:00:00Z",
            "2026-07-14T00:00:00Z",
            "2026-07-14T20:00:00Z",
        )
    )
    assert result.operational_eligible
    assert _offered(result) == [60, 40, 0, 0]
