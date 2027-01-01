from datetime import UTC, datetime, timedelta

import pytest
from api.canonical_energy_microgrid_capability import (
    STANDARD_PRODUCT_VERSION,
    _digest,
    build_canonical_energy_microgrid_capability,
    energy_capability_to_mpc_constraints,
    energy_matches_loads,
    plan_shared_battery_recommendation,
    reproduce_shared_battery_recommendation,
    simulate_shared_energy_recommendation,
)


def _horizon_product(
    *,
    battery_changes=None,
    weather_hours=None,
    grid=None,
    pv_capacity_kwp=0,
    now=None,
    system_changes=None,
    load_changes=None,
):
    """Synthetic Farm180 shared source: no actual equipment rating is inferred."""
    now = now or datetime.now(UTC)
    battery = {
        "tenant_id": "synthetic-tenant",
        "project_id": "synthetic-farm180",
        "energy_system_id": "shared-source",
        "battery_id": "synthetic-battery",
        "observed_at": (now - timedelta(seconds=1)).isoformat(),
        "valid_until": (now + timedelta(seconds=299)).isoformat(),
        "effective_dc_capacity_kwh": 360.0,
        "dc_to_ac_discharge_efficiency": 0.9,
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
            "minimum_runtime_minutes": 30,
            "minimum_off_minutes": 60,
            "priority": priority,
            "certification_status": "certified",
            "evidence_digest": "c" * 64,
        }
        for name, kw, priority in [
            ("pump", 45, 1),
            ("pivot-a", 8, 2),
            ("pivot-b", 8, 3),
        ]
    ]
    for load in loads:
        load.update((load_changes or {}).get(load["load_id"], {}))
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
            "battery_id": "synthetic-battery",
            "maximum_battery_reading_age_seconds": 300,
            "certification_status": "certified",
            "quality": "field_validated",
            "pv_capacity_kwp": pv_capacity_kwp,
            "inverter_continuous_kw": 80,
            "inverter_peak_kva": 120,
            "evidence_digest": "a" * 64,
            **(system_changes or {}),
        },
        battery=battery,
        generator=None,
        grid=grid,
        loads=loads,
        weather_hours=weather if weather_hours is None else weather_hours,
        now=now,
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
    result, loads, _ = _horizon_product(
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
    assert result.product_version == STANDARD_PRODUCT_VERSION
    assert result.evidence["battery_horizon_ac_budget_kwh"] == 0
    assert set(result.evidence["load_profiles"]["pump"]) == {"load_type", "continuous_kw"}
    assert energy_matches_loads(result.to_dict(), loads)
    assert energy_capability_to_mpc_constraints(result)["status"] == "available"


@pytest.mark.unit
@pytest.mark.parametrize("discharge_kw", [None, 1, -1, True])
def test_standard_product_requires_explicit_zero_discharge_in_each_envelope(discharge_kw):
    result, loads, _ = _horizon_product(
        battery_changes={"available_discharge_energy_kwh": 0},
        grid={
            "available": True,
            "contracted_kw": 53,
            "starting_kva": 120,
            "voltage_within_limits": True,
            "frequency_within_limits": True,
        },
    )
    payload = result.to_dict()
    payload["hourly_envelopes"][0]["battery_discharge_limit_kw"] = discharge_kw
    payload["capability_digest"] = _digest(
        {k: v for k, v in payload.items() if k != "capability_digest"}
    )
    assert not energy_matches_loads(payload, loads)
    assert energy_capability_to_mpc_constraints(payload)["status"] == "blocked"


def test_overlapping_forecast_hours_do_not_publish_operational_energy():
    _, _, weather = _horizon_product()
    weather[1]["hour"] = "2026-07-13T20:30:00Z"
    result, _, _ = _horizon_product(weather_hours=weather)
    assert not result.operational_eligible
    assert energy_capability_to_mpc_constraints(result)["status"] == "blocked"


def test_previous_product_needs_requalification():
    result, loads, _ = _horizon_product()
    payload = {
        **result.to_dict(),
        "product_version": "energy-microgrid-capability/1.1.0",
    }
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
    assert [w["battery_discharge_limit_kw"] for w in result.hourly_envelopes] == [
        60,
        0,
        0,
    ]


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
    assert [w["maximum_continuous_load_kw"] for w in result.hourly_envelopes] == [
        80,
        80,
        53.16,
    ]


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
        battery_changes={
            "available_discharge_energy_kwh": None,
            "maximum_discharge_kw": 0,
        }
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


@pytest.mark.parametrize(
    "changes",
    [
        {"observed_at": None},
        {"valid_until": None},
        {"observed_at": "2000-01-01T00:00:00Z", "valid_until": "2000-01-01T00:05:00Z"},
        {"observed_at": "2999-01-01T00:00:00Z", "valid_until": "2999-01-01T00:05:00Z"},
        {"observed_at": "2026-07-13T20:00:00"},
        {"valid_until": "2999-01-01T00:00:00Z"},
        {"tenant_id": "other"},
        {"project_id": "other"},
        {"energy_system_id": "other"},
        {"battery_id": "other"},
        {"soc_percent": 20.1, "available_discharge_energy_kwh": 160},
        {"state_of_health_percent": None},
        {"state_of_health_percent": 101},
        {"effective_dc_capacity_kwh": None},
        {"dc_to_ac_discharge_efficiency": 1.01},
    ],
)
def test_unqualified_owner_snapshot_provides_no_battery_energy(changes):
    result, _, _ = _horizon_product(battery_changes=changes)
    assert _budget(result) == 0
    assert _offered(result) == [0, 0, 0]


def test_freshness_is_revalidated_on_consumption_and_binds_the_product():
    now = datetime(2026, 12, 30, tzinfo=UTC)
    first, loads, _ = _horizon_product(now=now)
    second, _, _ = _horizon_product(now=now + timedelta(seconds=1))
    assert first.capability_digest != second.capability_digest
    assert energy_matches_loads(first.to_dict(), loads, now=now)
    assert energy_capability_to_mpc_constraints(first, now=now)["status"] == "available"
    expired = now + timedelta(seconds=299)
    assert not energy_matches_loads(first.to_dict(), loads, now=expired)
    assert energy_capability_to_mpc_constraints(first, now=expired)["status"] == "blocked"


def test_positive_old_1_2_0_product_requires_battery_requalification():
    result, loads, _ = _horizon_product()
    payload = result.to_dict()
    payload["product_version"] = STANDARD_PRODUCT_VERSION
    payload["capability_digest"] = _digest(
        {k: v for k, v in payload.items() if k != "capability_digest"}
    )
    assert not energy_matches_loads(payload, loads)
    assert energy_capability_to_mpc_constraints(payload)["status"] == "blocked"


def _shared_requests(weather, *, minutes=50):
    return [
        {
            "request_id": name,
            "tenant_id": "synthetic-tenant",
            "project_id": "synthetic-farm180",
            "energy_system_id": "shared-source",
            "required_load_ids": ["pump", "pivot-" + name],
            "runtime_minutes": minutes,
            "priority": priority,
            "eligible_hours": [h["hour"] for h in weather],
        }
        for name, priority in [("a", 1), ("b", 2)]
    ]


def _long_reference_product(*, now, battery_changes=None, **kwargs):
    # Explicit synthetic owner TTL; never a recommended field TTL.
    return _horizon_product(
        now=now,
        battery_changes={
            "valid_until": (now + timedelta(hours=5)).isoformat(),
            **(battery_changes or {}),
        },
        system_changes={"maximum_battery_reading_age_seconds": 18001},
        **kwargs,
    )


@pytest.mark.unit
def test_standard_version_cannot_produce_a_shared_battery_plan():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _long_reference_product(now=now)
    payload = result.to_dict()
    payload["product_version"] = STANDARD_PRODUCT_VERSION
    payload["capability_digest"] = _digest(
        {k: v for k, v in payload.items() if k != "capability_digest"}
    )
    plan = reproduce_shared_battery_recommendation(payload, _shared_requests(weather), now=now)
    assert plan["status"] == "blocked"
    assert plan["reason"] == "shared_battery_product_version_required"


def test_exact_reference_serves_both_pivots_without_reusing_the_budget():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _long_reference_product(now=now)
    plan = plan_shared_battery_recommendation(result, _shared_requests(weather), now=now)
    assert plan["status"] == "available"
    assert plan["recommendation_only"] and not plan["execution_allowed"]
    assert [a["hour"] for a in plan["actions"]] == [
        weather[0]["hour"],
        weather[2]["hour"],
    ]
    assert {a["request_id"] for a in plan["actions"]} == {"a", "b"}
    assert plan["battery_energy_kwh"] == 88.333334
    assert plan["remaining_energy_kwh"] == 11.666666
    assert plan["unscheduled_request_ids"] == []
    assert plan == plan_shared_battery_recommendation(
        result, list(reversed(_shared_requests(weather))), now=now
    )


def test_two_full_hour_events_cannot_fit_and_priority_wins():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _long_reference_product(now=now)
    plan = plan_shared_battery_recommendation(
        result, _shared_requests(weather, minutes=60), now=now
    )
    assert plan["status"] == "available"
    assert [a["request_id"] for a in plan["actions"]] == ["a"]
    assert plan["battery_energy_kwh"] == 53
    assert plan["unscheduled_request_ids"] == ["b"]


def test_reference_rejects_cross_project_and_duplicate_requests():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _horizon_product(now=now)
    requests = _shared_requests(weather)
    assert (
        plan_shared_battery_recommendation(result, [requests[0], requests[0]], now=now)["status"]
        == "blocked"
    )
    requests[1]["project_id"] = "foreign-project"
    assert plan_shared_battery_recommendation(result, requests, now=now)["status"] == "blocked"


def test_reference_rejects_simultaneous_61kw_bundle_and_stale_product():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _horizon_product(now=now)
    requests = _shared_requests(weather)
    requests[0]["required_load_ids"].append("pivot-b")
    assert (
        plan_shared_battery_recommendation(result, requests, now=now)["reason"]
        == "request_exceeds_source_power"
    )
    assert (
        plan_shared_battery_recommendation(
            result, _shared_requests(weather), now=now + timedelta(seconds=299)
        )["status"]
        == "blocked"
    )


def test_saved_budget_cannot_be_bypassed_by_rehashing_envelopes():
    result, loads, _ = _horizon_product()
    payload = result.to_dict()
    payload["hourly_envelopes"][1]["battery_discharge_limit_kw"] = 60
    payload["capability_digest"] = _digest(
        {k: v for k, v in payload.items() if k != "capability_digest"}
    )
    assert not energy_matches_loads(payload, loads)
    assert energy_capability_to_mpc_constraints(payload)["status"] == "blocked"


def test_owner_age_policy_is_required_and_independent_grid_remains_available():
    result, _, _ = _horizon_product(
        system_changes={"maximum_battery_reading_age_seconds": None},
        grid={
            "available": True,
            "contracted_kw": 53,
            "starting_kva": 120,
            "voltage_within_limits": True,
            "frequency_within_limits": True,
        },
    )
    assert _budget(result) == 0
    assert all(w["maximum_continuous_load_kw"] == 53 for w in result.hourly_envelopes)
    assert energy_capability_to_mpc_constraints(result)["status"] == "available"


def test_combined_starting_kva_cannot_exceed_source_limit():
    result, _, _ = _horizon_product(
        load_changes={
            "pump": {"starting_kva": 100},
            "pivot-a": {"starting_kva": 30},
        }
    )
    first = result.hourly_envelopes[0]
    assert first["permitted_load_ids"] == ["pump", "pivot-b"]
    assert {"load_id": "pivot-a", "reason": "STARTING_KVA_LIMIT_EXCEEDED"} in first["blocked_loads"]


def test_rehashed_observation_with_impossible_soc_is_refused():
    result, loads, _ = _horizon_product()
    payload = result.to_dict()
    proof = payload["evidence"]
    proof["battery_observation"]["soc_percent"] = 20.1
    proof["battery_observation_digest"] = _digest(proof["battery_observation"])
    payload["capability_digest"] = _digest(
        {k: v for k, v in payload.items() if k != "capability_digest"}
    )
    assert not energy_matches_loads(payload, loads)
    assert energy_capability_to_mpc_constraints(payload)["status"] == "blocked"


def test_two_80_kwh_requests_cannot_reuse_100_kwh():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _long_reference_product(
        now=now,
        battery_changes={"maximum_discharge_kw": 80},
        load_changes={"pump": {"rated_kw": 72, "starting_kva": 72}},
    )
    plan = plan_shared_battery_recommendation(
        result, _shared_requests(weather, minutes=60), now=now
    )
    assert plan["status"] == "available"
    assert plan["battery_energy_kwh"] == 80
    assert len(plan["actions"]) == 1
    assert plan["unscheduled_request_ids"] == ["b"]


@pytest.mark.parametrize("budget", [0.1, 44.166666, 44.166667, 88.333333, 88.333334, 100, 160])
def test_reference_matches_integer_energy_oracle(budget):
    from decimal import Decimal

    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _long_reference_product(
        now=now, battery_changes={"available_discharge_energy_kwh": budget}
    )
    plan = plan_shared_battery_recommendation(result, _shared_requests(weather), now=now)
    expected = min(2, int(Decimal(str(budget)) / Decimal("44.166667")))
    assert plan["status"] == "available"
    assert len(plan["actions"]) == expected
    assert Decimal(str(plan["battery_energy_kwh"])) <= Decimal(str(budget))


def test_plan_binds_all_owner_requests_including_the_unscheduled_one():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _long_reference_product(now=now)
    requests = _shared_requests(weather, minutes=60)
    original = plan_shared_battery_recommendation(result, requests, now=now)
    assert original["unscheduled_request_ids"] == ["b"]
    assert original["tenant_id"] == "synthetic-tenant"
    assert original["battery_id"] == "synthetic-battery"
    assert original["load_set_digest"] == result.evidence["load_set_digest"]
    requests[1]["eligible_hours"] = [weather[2]["hour"]]
    changed = plan_shared_battery_recommendation(result, requests, now=now)
    assert changed["actions"] == original["actions"]
    assert changed["request_set_digest"] != original["request_set_digest"]
    assert changed["plan_digest"] != original["plan_digest"]


def test_server_side_reproduction_refuses_tampered_capability_digest():
    from api.canonical_energy_microgrid_capability import (
        reproduce_shared_battery_recommendation,
    )

    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _long_reference_product(now=now)
    requests = _shared_requests(weather)
    canonical = reproduce_shared_battery_recommendation(result.to_dict(), requests, now=now)
    assert canonical == plan_shared_battery_recommendation(result, requests, now=now)
    payload = result.to_dict()
    payload["hourly_envelopes"][0]["maximum_continuous_load_kw"] += 1
    assert (
        reproduce_shared_battery_recommendation(payload, requests, now=now)["status"] == "blocked"
    )


def test_reference_does_not_schedule_past_owner_observation_validity():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _horizon_product(now=now)
    plan = plan_shared_battery_recommendation(result, _shared_requests(weather), now=now)
    assert plan["status"] == "available"
    assert plan["actions"] == []
    assert plan["battery_energy_kwh"] == 0
    assert plan["unscheduled_request_ids"] == ["a", "b"]


@pytest.mark.parametrize(
    "key, value",
    [
        ("continuous_kw", 1.0),
        ("starting_kva", 1.0),
        ("minimum_runtime_minutes", 1.0),
        ("minimum_off_minutes", 0.0),
        ("load_type", "other"),
    ],
)
def test_owner_load_profiles_cannot_be_understated_by_rehashing(key, value):
    result, loads, _ = _horizon_product()
    payload = result.to_dict()
    payload["evidence"]["load_profiles"]["pump"][key] = value
    payload["capability_digest"] = _digest(
        {k: v for k, v in payload.items() if k != "capability_digest"}
    )
    assert not energy_matches_loads(payload, loads)


@pytest.mark.parametrize("limit", ["inverter_continuous_kw", "inverter_peak_kva"])
def test_reference_does_not_round_certified_source_limit_up(limit):
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _horizon_product(
        now=now,
        battery_changes={"valid_until": (now + timedelta(hours=5)).isoformat()},
        system_changes={"maximum_battery_reading_age_seconds": 18001, limit: 52.9999998},
    )
    plan = plan_shared_battery_recommendation(result, _shared_requests(weather), now=now)
    assert plan["status"] == "blocked"
    assert plan["reason"] == "request_exceeds_source_power"


def test_unused_pivot_cooldown_cannot_displace_higher_priority_work():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _long_reference_product(
        now=now, load_changes={"pivot-b": {"minimum_off_minutes": 180}}
    )
    a, b = _shared_requests(weather)
    high = [a, dict(a, request_id="a2")]
    reference = plan_shared_battery_recommendation(result, high, now=now)
    plan = plan_shared_battery_recommendation(result, [b, *high], now=now)
    assert len(reference["actions"]) == 2
    assert plan["actions"] == reference["actions"]
    assert plan["unscheduled_request_ids"] == ["b"]
    assert plan["request_set_digest"] != reference["request_set_digest"]
    # When b is selected, its rest still applies across the whole receipt.
    mixed = plan_shared_battery_recommendation(result, [a, b], now=now)
    assert mixed["unscheduled_request_ids"] == ["b"]


@pytest.mark.parametrize(
    "requests,reason",
    [
        ([], "reference_solver_scope_exceeded"),
        ([None], "invalid_request"),
        ([{"runtime_minutes": 29}], "certified_runtime_and_rest_required"),
        ([{"required_load_ids": ["pivot-a"]}], "single_shared_pump_required"),
        ([{"eligible_hours": ["2026-07-13T23:00:00Z"]}], "request_hour_outside_horizon"),
    ],
)
def test_reference_refuses_infeasible_input_before_search(requests, reason):
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _long_reference_product(now=now)
    a, _ = _shared_requests(weather)
    jobs = [None if item is None else {**a, **item} for item in requests]
    plan = plan_shared_battery_recommendation(result, jobs, now=now)
    assert plan == {"status": "blocked", "reason": reason, "recommendation_only": True}


def test_reference_rejects_a_started_horizon_even_while_bms_is_fresh():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, weather = _long_reference_product(now=now)
    plan = plan_shared_battery_recommendation(
        result, _shared_requests(weather), now=now + timedelta(seconds=61)
    )
    assert plan["reason"] == "past_reference_window"


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"evidence": {"battery_horizon_ac_budget_kwh": -1}},
        {"evidence": {"battery_horizon_ac_budget_kwh": 0}, "hourly_envelopes": []},
        {"evidence": {"battery_horizon_ac_budget_kwh": 0}, "hourly_envelopes": [None]},
        {
            "evidence": {"battery_horizon_ac_budget_kwh": 0},
            "hourly_envelopes": [{"hour": "invalid", "battery_discharge_limit_kw": 0}],
        },
    ],
)
def test_unreadable_envelopes_cannot_certify_even_a_zero_budget(bad):
    from api.canonical_energy_microgrid_capability import battery_envelopes_within_budget

    assert not battery_envelopes_within_budget(bad)


@pytest.mark.parametrize(
    "case", ["mixed", "duplicate", "unsorted", "missing", "negative", "underpowered", "inverter"]
)
def test_planning_requires_one_ordered_battery_only_horizon(case):
    from api.canonical_irrigation_capability_graph import _battery_planning_evidence

    result, _, _ = _long_reference_product(now=datetime(2026, 7, 13, 19, 59, tzinfo=UTC))
    energy = result.to_dict()
    windows = energy["hourly_envelopes"]
    loads = {"pump", "pivot-a"}
    assert _battery_planning_evidence(energy, loads, 45, 1)["required_total_power_kw"] == 53
    if case == "mixed":
        windows[0]["grid_available_kw"] = 1
    elif case == "duplicate":
        windows[1]["hour"] = windows[0]["hour"]
    elif case == "unsorted":
        windows.reverse()
    elif case == "missing":
        loads.add("unknown")
    elif case == "negative":
        energy["evidence"]["load_profiles"]["pump"]["minimum_off_minutes"] = -1
    elif case == "underpowered":
        loads.remove("pump")
    else:
        energy["inverter_continuous_kw"] = 52.99
    assert _battery_planning_evidence(energy, loads, 45, 1) is None


@pytest.mark.parametrize("loads", [[None], [{"load_id": "missing-profile"}]])
def test_saved_energy_rejects_invalid_source_loads(loads):
    from api.canonical_energy_microgrid_capability import energy_matches_loads

    result, _, _ = _long_reference_product(now=datetime(2026, 7, 13, 19, 59, tzinfo=UTC))
    assert not energy_matches_loads(result.to_dict(), loads)


def test_replay_requires_a_complete_persisted_product():
    plan = reproduce_shared_battery_recommendation({}, [])
    assert plan["status"] == "blocked"
    assert plan["reason"] == "malformed_persisted_energy_or_plan_input"


def test_reference_cannot_schedule_two_independent_pumps():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    product, _, weather = _long_reference_product(
        now=now, load_changes={"pivot-b": {"load_type": "main_pump"}}
    )
    requests = _shared_requests(weather)
    requests[1]["required_load_ids"] = ["pivot-b"]
    result = plan_shared_battery_recommendation(product, requests, now=now)
    assert result["reason"] == "single_shared_pump_required"


def test_duplicate_certified_load_does_not_reproduce_the_saved_source():
    result, loads, _ = _horizon_product()
    assert not energy_matches_loads(result.to_dict(), loads + [loads[0]])


def test_grid_and_battery_cannot_use_the_battery_only_reference():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    product, _, weather = _long_reference_product(
        now=now,
        grid={
            "available": True,
            "contracted_kw": 53,
            "starting_kva": 120,
            "voltage_within_limits": True,
            "frequency_within_limits": True,
        },
    )
    result = plan_shared_battery_recommendation(product, _shared_requests(weather), now=now)
    assert result["reason"] == "mixed_source_reference_not_supported"


def test_simulation_pv_first_saves_certified_ac_energy_without_reservation():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    weather = _hours("2026-07-13T20:00:00Z", "2026-07-13T22:00:00Z", sun=1000)
    product, loads, _ = _long_reference_product(
        now=now,
        weather_hours=weather,
        pv_capacity_kwp=50,
        battery_changes={"available_discharge_energy_kwh": 30},
    )
    requests = _shared_requests(weather, minutes=60)
    plan = simulate_shared_energy_recommendation(product, requests, governed_loads=loads, now=now)
    assert plan["status"] == "simulated"
    assert plan["schema_version"] == "shared_energy_simulation.v1"
    assert plan["recommendation_only"] and not plan["execution_allowed"]
    assert not plan["reservation_allowed"] and not plan["physical_acceptance"]
    assert "plan_digest" not in plan and len(plan["simulation_digest"]) == 64
    # 53 kW load, 37.72 kW forecast PV -> 15.28 kWh battery per full hour.
    assert len(plan["actions"]) == 1
    assert plan["unscheduled_request_ids"] == ["b"]
    assert plan["battery_energy_kwh"] == 15.28
    assert plan["pv_energy_kwh"] == 37.72
    assert plan["total_demand_kwh_rounded_up"] == 53
    assert plan["remaining_energy_kwh"] == 14.72
    assert (
        reproduce_shared_battery_recommendation(product.to_dict(), requests, now=now)["status"]
        == "blocked"
    )
    # At 30.56 kWh both fixed-hour events fit, but no forecast recharge is credited.
    product, loads, _ = _long_reference_product(
        now=now,
        weather_hours=weather,
        pv_capacity_kwp=50,
        battery_changes={"available_discharge_energy_kwh": 30.56},
    )
    plan = simulate_shared_energy_recommendation(product, requests, governed_loads=loads, now=now)
    assert len(plan["actions"]) == 2
    assert plan["battery_energy_kwh"] == 30.56
    assert plan["pv_energy_kwh"] == 75.44
    assert plan["total_demand_kwh_rounded_up"] == 106
    assert plan["remaining_energy_kwh"] == 0
    assert plan == simulate_shared_energy_recommendation(
        product, list(reversed(requests)), governed_loads=loads, now=now
    )


def test_simulation_multiple_pumps_sequential_with_conservative_global_rest():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    product, loads, weather = _long_reference_product(
        now=now, load_changes={"pivot-b": {"load_type": "main_pump"}}
    )
    requests = _shared_requests(weather, minutes=60)
    requests[1]["required_load_ids"] = ["pivot-b"]
    result = simulate_shared_energy_recommendation(product, requests, governed_loads=loads, now=now)
    assert result["status"] == "simulated"
    assert result["sequential_only"]
    assert result["battery_energy_kwh"] == 61
    assert [a["hour"] for a in result["actions"]] == [weather[0]["hour"], weather[2]["hour"]]
    assert plan_shared_battery_recommendation(product, requests, now=now)["status"] == "blocked"


@pytest.mark.parametrize("scope_key", ["tenant_id", "project_id", "energy_system_id"])
def test_simulation_rejects_foreign_owner_and_source(scope_key):
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    product, loads, weather = _long_reference_product(now=now)
    requests = _shared_requests(weather)
    requests[1][scope_key] = "foreign"
    result = simulate_shared_energy_recommendation(product, requests, governed_loads=loads, now=now)
    assert result["status"] == "blocked" and not result["reservation_allowed"]
    assert result["reason"] == "invalid_or_unbound_request"


def test_simulation_rejects_unproven_independent_source_and_changed_loads():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    product, loads, weather = _long_reference_product(
        now=now,
        grid={
            "available": True,
            "contracted_kw": 53,
            "starting_kva": 120,
            "voltage_within_limits": True,
            "frequency_within_limits": True,
        },
    )
    result = simulate_shared_energy_recommendation(
        product, _shared_requests(weather), governed_loads=loads, now=now
    )
    assert result["reason"] == "mixed_source_reference_not_supported"
    product, loads, weather = _long_reference_product(now=now)
    loads[0]["rated_kw"] = 1
    result = simulate_shared_energy_recommendation(
        product, _shared_requests(weather), governed_loads=loads, now=now
    )
    assert result["reason"] == "simulation_governed_loads_required"


def test_simulation_respects_bms_discharge_power_and_validity_even_with_sun():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    weather = _hours("2026-07-13T20:00:00Z") + _hours(
        "2026-07-13T21:00:00Z", "2026-07-13T22:00:00Z", sun=1000
    )
    product, loads, _ = _long_reference_product(
        now=now,
        weather_hours=weather,
        pv_capacity_kwp=50,
        battery_changes={"maximum_discharge_kw": 20, "valid_until": "2026-07-13T22:00:00Z"},
    )
    result = simulate_shared_energy_recommendation(
        product, _shared_requests(weather, minutes=60), governed_loads=loads, now=now
    )
    assert result["status"] == "simulated"
    assert [a["hour"] for a in result["actions"]] == [weather[1]["hour"]]
    assert result["battery_energy_kwh"] == 15.28
    assert result["unscheduled_request_ids"] == ["b"]


@pytest.mark.unit
@pytest.mark.parametrize("offset", [23, 24, 48])
def test_sparse_reference_horizon_bounds_latest_run_and_replay(offset):
    start = datetime(2026, 7, 13, 20, tzinfo=UTC)
    now = start - timedelta(minutes=1)
    last = start + timedelta(hours=offset)
    weather = _hours(start.isoformat(), last.isoformat(), sun=0)
    product, _, _ = _horizon_product(
        now=now,
        weather_hours=weather,
        battery_changes={"valid_until": (last + timedelta(hours=1)).isoformat()},
        system_changes={"maximum_battery_reading_age_seconds": (offset + 1) * 3600 + 61},
    )
    request = _shared_requests(weather, minutes=60)[0]
    request["eligible_hours"] = [weather[-1]["hour"]]
    plan = plan_shared_battery_recommendation(product, [request], now=now)
    assert reproduce_shared_battery_recommendation(product.to_dict(), [request], now=now) == plan
    if offset == 23:
        assert plan["status"] == "available"
        assert datetime.fromisoformat(plan["actions"][0]["hour"]) == last
        assert plan["execution_allowed"] is False
    else:
        assert plan["reason"] == "reference_solver_scope_exceeded"
        assert plan["status"] == "blocked"


def test_real_plan_boundary_uses_an_explicit_24_hour_horizon():
    start = datetime(2026, 7, 13, 20, tzinfo=UTC)
    now = start - timedelta(minutes=1)
    for hours in (24, 25):
        weather = _hours(*[(start + timedelta(hours=i)).isoformat() for i in range(hours)], sun=0)
        product, _, _ = _horizon_product(
            now=now,
            weather_hours=weather,
            battery_changes={"valid_until": (start + timedelta(hours=hours)).isoformat()},
            system_changes={"maximum_battery_reading_age_seconds": hours * 3600 + 61},
        )
        plan = plan_shared_battery_recommendation(product, _shared_requests(weather), now=now)
        if hours == 24:
            assert plan["status"] == "available" and len(plan["actions"]) == 2
            assert plan["recommendation_only"] and not plan["execution_allowed"]
        else:
            assert plan["reason"] == "reference_solver_scope_exceeded"


def test_simulation_extended_10_request_48_hour_scope_stays_nonreservable():
    start = datetime(2026, 7, 13, 20, tzinfo=UTC)
    now = start - timedelta(minutes=1)
    weather = _hours(*[(start + timedelta(hours=i)).isoformat() for i in range(48)], sun=1000)
    product, loads, _ = _horizon_product(
        now=now,
        weather_hours=weather,
        pv_capacity_kwp=200,
        battery_changes={"valid_until": (start + timedelta(hours=48)).isoformat()},
        system_changes={"maximum_battery_reading_age_seconds": 48 * 3600 + 61},
    )
    requests = [
        {
            **_shared_requests(weather, minutes=60)[0],
            "request_id": str(i),
            "eligible_hours": [weather[h]["hour"]],
        }
        for i, h in enumerate([*range(0, 18, 2), 47])
    ]
    result = simulate_shared_energy_recommendation(product, requests, governed_loads=loads, now=now)
    assert result["status"] == "simulated" and not result["reservation_allowed"]
    assert len(result["actions"]) == 10
    assert result["battery_energy_kwh"] == 0 and result["remaining_energy_kwh"] == 100
    assert result["total_demand_kwh_rounded_up"] == result["pv_energy_kwh"] == 530
    assert result["actions"][-1]["hour"] == (start + timedelta(hours=47)).isoformat().replace(
        "+00:00", "Z"
    )
    assert plan_shared_battery_recommendation(product, requests, now=now)["reason"] == (
        "reference_solver_scope_exceeded"
    )
    too_many = [*requests, {**requests[-1], "request_id": "extra"}]
    assert (
        simulate_shared_energy_recommendation(product, too_many, governed_loads=loads, now=now)[
            "reason"
        ]
        == "reference_solver_scope_exceeded"
    )


def test_simulation_search_state_limit_fails_closed(monkeypatch):
    import api.canonical_energy_microgrid_capability as energy

    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    product, loads, weather = _long_reference_product(now=now)
    monkeypatch.setattr(energy, "_SIMULATION_MAX_STATES", 1)
    result = simulate_shared_energy_recommendation(
        product, _shared_requests(weather), governed_loads=loads, now=now
    )
    assert result["reason"] == "simulation_state_limit_exceeded"
    assert "actions" not in result and not result["reservation_allowed"]
    assert (
        plan_shared_battery_recommendation(product, _shared_requests(weather), now=now)["status"]
        == "available"
    )


@pytest.mark.parametrize("budget", [5, 25, 100])
def test_simulation_matches_exhaustive_hour_assignment_oracle(budget):
    from decimal import ROUND_CEILING, Decimal
    from itertools import pairwise
    from itertools import product as combinations

    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    weather = [
        *_hours("2026-07-13T20:00:00Z", sun=0),
        *_hours("2026-07-13T21:00:00Z", sun=500),
        *_hours("2026-07-13T22:00:00Z", sun=1000),
        *_hours("2026-07-13T23:00:00Z", sun=700),
    ]
    capability, loads, _ = _long_reference_product(
        now=now,
        weather_hours=weather,
        pv_capacity_kwp=50,
        battery_changes={"available_discharge_energy_kwh": budget},
        load_changes={"pivot-b": {"load_type": "main_pump"}},
    )
    a, b = _shared_requests(weather)
    a["runtime_minutes"] = 30
    b.update(required_load_ids=["pivot-b"], priority=1)
    c = {**a, "request_id": "c", "runtime_minutes": 60, "priority": 2}
    requests = [a, b, c]
    # Independent oracle: enumerate every assignment including not scheduled.
    # Every job has certified rest 60 minutes and the same one inverter.
    power = [Decimal(53), Decimal(8), Decimal(53)]
    runtime = [30, 50, 60]
    priorities = [1, 1, 2]
    hours = [60 * i for i in range(len(weather))]
    pv = [Decimal(str(w["pv_available_kw"])) for w in capability.hourly_envelopes]
    best = ()
    best_score = (0, 0, 0)
    for assigned in combinations(range(-1, len(hours)), repeat=len(requests)):
        actions = tuple(sorted((hour, job) for job, hour in enumerate(assigned) if hour >= 0))
        if any(hours[h2] - hours[h1] < runtime[j1] + 60 for (h1, j1), (h2, _) in pairwise(actions)):
            continue
        draws = [
            int((power[j] * runtime[j] * 1_000_000 / 60).to_integral_value(rounding=ROUND_CEILING))
            - int(min(pv[h], power[j]) * runtime[j] * 1_000_000 / 60)
            for h, j in actions
        ]
        used = sum(draws)
        if used > budget * 1_000_000:
            continue
        score = (
            sum(priorities[j] == 1 for _, j in actions),
            sum(priorities[j] == 2 for _, j in actions),
            -used,
        )
        if score > best_score or (score == best_score and actions < best):
            best_score, best = score, actions
    result = simulate_shared_energy_recommendation(
        capability, requests, governed_loads=loads, now=now
    )
    assert result["status"] == "simulated"
    assert result["battery_energy_kwh"] == -best_score[-1] / 1_000_000
    assert [(a["hour"], a["request_id"]) for a in result["actions"]] == [
        (weather[h]["hour"], requests[j]["request_id"]) for h, j in best
    ]


def test_flexible_two_pivot_simulation_48h_preserves_priority_and_budget():
    start = datetime(2026, 7, 13, tzinfo=UTC)
    now = start - timedelta(minutes=1)
    weather = _hours(*[(start + timedelta(hours=i)).isoformat() for i in range(48)])
    daylight = [100, 300, 500, 700, 900, 1000, 1000, 900, 700, 500, 300, 100]
    for i, row in enumerate(weather):
        row["solar_radiation_w_m2"] = ([0] * 6 + daylight + [0] * 6)[i % 24]
    product, loads, _ = _horizon_product(
        now=now,
        weather_hours=weather,
        pv_capacity_kwp=50,
        battery_changes={"valid_until": (start + timedelta(hours=48)).isoformat()},
        system_changes={"maximum_battery_reading_age_seconds": 48 * 3600 + 61},
    )
    pair = _shared_requests(weather, minutes=60)
    requests = [{**pair[i % 2], "request_id": str(i)} for i in range(10)]
    result = simulate_shared_energy_recommendation(product, requests, governed_loads=loads, now=now)
    assert result["status"] == "simulated"
    assert not result["execution_allowed"] and not result["reservation_allowed"]
    assert result == simulate_shared_energy_recommendation(
        product, requests[::-1], governed_loads=loads, now=now
    )
    assert result["battery_energy_kwh"] <= 100
    # Independent interval DP: identical 53 kW loads, one full hour on and
    # one off. Minimize micro-kWh for each feasible count, ignoring job IDs.
    from decimal import Decimal

    costs = [
        53_000_000 - int(Decimal(str(w["pv_available_kw"])) * 1_000_000)
        for w in product.hourly_envelopes
    ]
    prev = current = [0] + [10**12] * 10
    for cost in costs:
        prev, current = current, [0] + [min(current[n], prev[n - 1] + cost) for n in range(1, 11)]
    assert max(n for n, cost in enumerate(current) if cost <= 100_000_000) == 5
    assert result["battery_energy_kwh"] == current[5] / 1_000_000
    assert [a["request_id"] for a in result["actions"]] == ["0", "2", "4", "6", "8"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("absent", "malformed_simulation_input"),
        ("negative_pv", "invalid_simulation_pv_forecast"),
        ("zero_inverter", "invalid_simulation_inverter_limits"),
    ],
)
def test_simulation_refuses_inconsistent_power_limits(defect, reason):
    from dataclasses import replace

    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    product, loads, weather = _long_reference_product(now=now)
    if defect == "absent":
        product = None
    else:
        if defect == "negative_pv":
            product.hourly_envelopes[0]["pv_available_kw"] = -0.001
        else:
            product = replace(product, inverter_peak_kva=0)
        # Check inconsistent engineering values even when the stored digest is current.
        data = product.to_dict()
        data.pop("capability_digest")
        product = replace(product, capability_digest=_digest(data))
    result = simulate_shared_energy_recommendation(
        product, _shared_requests(weather), governed_loads=loads, now=now
    )
    assert result["status"] == "blocked" and result["reason"] == reason
    assert not result["reservation_allowed"] and not result["execution_allowed"]


@pytest.mark.unit
def test_simulation_rounding_does_not_create_discharge_at_the_power_limit():
    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    product, loads, weather = _long_reference_product(
        now=now, battery_changes={"maximum_discharge_kw": 53}
    )
    # At 53 kW a 50-minute run requires 44,166,667 micro-kWh, one more than
    # the rounded-down supply. The exact 60-minute run still fits.
    result = simulate_shared_energy_recommendation(
        product, _shared_requests(weather, minutes=50)[:1], governed_loads=loads, now=now
    )
    assert result["status"] == "simulated"
    assert result["actions"] == [] and result["unscheduled_request_ids"] == ["a"]
    control = simulate_shared_energy_recommendation(
        product, _shared_requests(weather, minutes=60)[:1], governed_loads=loads, now=now
    )
    assert [action["request_id"] for action in control["actions"]] == ["a"]
    assert control["battery_energy_kwh"] == 53
