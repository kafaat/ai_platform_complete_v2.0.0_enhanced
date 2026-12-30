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
