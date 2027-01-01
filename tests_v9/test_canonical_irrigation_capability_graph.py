from datetime import UTC, datetime, timedelta

import pytest
from api.canonical_energy_microgrid_capability import PRODUCT_VERSION as ENERGY_VERSION
from api.canonical_energy_microgrid_capability import (
    STANDARD_PRODUCT_VERSION,
    build_canonical_energy_microgrid_capability,
)
from api.canonical_hydraulic_capability import (
    PRODUCT_VERSION,
    build_canonical_hydraulic_capability,
)
from api.canonical_irrigation_capability_graph import (
    build_canonical_irrigation_capability_graph,
    irrigation_capability_graph_to_mpc_constraints,
)
from test_canonical_hydraulic_velocity_envelope import _pipe


def _well(**overrides):
    data = {
        "tenant_id": "tenant-1",
        "project_id": "project-1",
        "status": "verified",
        "operational_eligible": True,
        "well_id": "well-1",
        "maximum_flow_lps": 50.0,
        "maximum_daily_volume_m3": 4000.0,
        "remaining_daily_volume_m3": 3200.0,
        "remaining_seasonal_volume_m3": 80000.0,
        "minimum_rest_hours": 2.0,
        "capability_digest": "a" * 64,
        "limitations": [],
    }
    data.update(overrides)
    return data


def _hydraulic(**overrides):
    data = {
        "tenant_id": "tenant-1",
        "project_id": "project-1",
        "product_version": PRODUCT_VERSION,
        "status": "verified",
        "operational_eligible": True,
        "well_id": "well-1",
        "pump_id": "pump-1",
        "target_asset_id": "machine-1",
        "maximum_deliverable_flow_lps": 42.0,
        "terminal_pressure_bar": 2.5,
        "electrical_power_kw": 48.0,
        "specific_energy_kwh_m3": 0.32,
        "capability_digest": "b" * 64,
        "limitations": [],
    }
    data.update(overrides)
    return data


def _machine(**overrides):
    data = {
        "tenant_id": "tenant-1",
        "project_id": "project-1",
        "status": "verified",
        "operational_eligible": True,
        "machine_id": "machine-1",
        "design_flow_lps": 45.0,
        "maximum_daily_depth_mm": 18.0,
        "capability_digest": "c" * 64,
        "limitations": [],
    }
    data.update(overrides)
    return data


def _sprinkler(**overrides):
    data = {
        "tenant_id": "tenant-1",
        "project_id": "project-1",
        "status": "verified",
        "operational_eligible": True,
        "machine_id": "machine-1",
        "maximum_safe_depth_mm_event": 12.0,
        "runoff_safety_factor": 1.25,
        "capability_digest": "d" * 64,
        "limitations": [],
    }
    data.update(overrides)
    return data


def _energy(**overrides):
    data = {
        "tenant_id": "tenant-1",
        "project_id": "project-1",
        "status": "verified",
        "operational_eligible": True,
        "energy_system_id": "energy-1",
        "product_version": ENERGY_VERSION,
        "evidence": {
            "battery_horizon_ac_budget_kwh": 0,
            "load_profiles": {
                "main-pump": {"load_type": "main_pump", "continuous_kw": 50.0},
                "pivot-1": {"load_type": "pivot_drive", "continuous_kw": 8.0},
            },
        },
        "hourly_envelopes": [
            {
                "hour": "2026-07-13T10:00:00Z",
                "maximum_continuous_load_kw": 90.0,
                "maximum_starting_kva": 120.0,
                "permitted_load_ids": ["main-pump", "pivot-1"],
                "energy_cost_per_kwh": 0.1,
                "renewable_fraction": 0.8,
            },
            {
                "hour": "2026-07-13T20:00:00Z",
                "maximum_continuous_load_kw": 20.0,
                "maximum_starting_kva": 35.0,
                "permitted_load_ids": ["pivot-1"],
                "energy_cost_per_kwh": 0.3,
                "renewable_fraction": 0.2,
            },
        ],
        "capability_digest": "e" * 64,
        "limitations": [],
    }
    data.update(overrides)
    return data


def _controller(**overrides):
    data = {
        "tenant_id": "tenant-1",
        "status": "verified",
        "operational_eligible": True,
        "controller_id": "controller-1",
        "machine_id": "machine-1",
        "certification_status": "certified",
        "connection_status": "online",
        "telemetry_fresh": True,
        "capabilities": {
            "read_status": True,
            "read_position": True,
            "start_stop": True,
            "set_speed": True,
        },
        "capability_digest": "f" * 64,
    }
    data.update(overrides)
    return data


def _build(**overrides):
    args = {
        "tenant_id": "tenant-1",
        "project_id": "project-1",
        "field_id": "field-1",
        "season_id": "season-1",
        "well_capability": _well(),
        "hydraulic_capability": _hydraulic(),
        "machine_capability": _machine(),
        "sprinkler_capability": _sprinkler(),
        "energy_capability": _energy(),
        "controller": _controller(),
        "required_energy_load_ids": ["main-pump", "pivot-1"],
    }
    args.update(overrides)
    return build_canonical_irrigation_capability_graph(**args)


def test_builds_verified_weakest_link_graph():
    graph = _build()
    assert graph.status == "verified"
    assert graph.operational_eligible is True
    assert graph.maximum_flow_lps == 42.0
    assert graph.maximum_safe_depth_mm_event == 12.0
    assert graph.weakest_link == "energy"
    assert len(graph.capability_digest) == 64
    assert [item["operational"] for item in graph.hourly_operating_windows] == [
        True,
        False,
    ]
    assert graph.required_energy_load_ids == ["main-pump", "pivot-1"]
    assert [item["permitted_load_ids"] for item in graph.hourly_operating_windows] == [
        ["main-pump", "pivot-1"],
        ["pivot-1"],
    ]


@pytest.mark.parametrize("version", ["hydraulic-capability/1.0.0", None, "unsupported"])
def test_graph_requires_requalified_hydraulics(version):
    hydraulic = _hydraulic(maximum_deliverable_flow_lps=60.0)
    if version is None:
        del hydraulic["product_version"]
    else:
        hydraulic["product_version"] = version
    graph = _build(hydraulic_capability=hydraulic)
    constraints = irrigation_capability_graph_to_mpc_constraints(graph)
    assert graph.status == "blocked"
    assert not graph.operational_eligible
    assert graph.weakest_link == "hydraulic"
    assert constraints["status"] == "blocked"
    assert (
        "HYDRAULIC::hydraulic_capability_product_version_mismatch"
        in (constraints["blocking_reasons"])
    )
    assert "maximum_flow_lps" not in constraints


@pytest.mark.parametrize("version", [None, "energy-microgrid-capability/1.0.0"])
def test_energy_needs_joint_load_requalification(version):
    old = _build(energy_capability=_energy(product_version=version))
    assert not old.operational_eligible
    assert "ENERGY::energy_capability_product_version_mismatch" in old.blocking_reasons
    assert not old.hourly_operating_windows


@pytest.mark.unit
def test_standard_energy_republishes_without_battery_and_does_not_infer_missing_graph_proof():
    product = _energy(product_version=STANDARD_PRODUCT_VERSION)
    for window in product["hourly_envelopes"]:
        window["battery_discharge_limit_kw"] = 0
    graph = _build(energy_capability=product)
    assert graph.operational_eligible
    assert graph.evidence["energy_product_version"] == STANDARD_PRODUCT_VERSION
    assert irrigation_capability_graph_to_mpc_constraints(graph)["status"] == "available"

    saved = graph.to_dict()
    del saved["evidence"]["battery_energy_evidence"]
    assert irrigation_capability_graph_to_mpc_constraints(saved)["status"] == "blocked"

    product["hourly_envelopes"][0]["battery_discharge_limit_kw"] = 1
    blocked = _build(energy_capability=product)
    assert not blocked.operational_eligible
    assert "ENERGY::battery_envelopes_exceed_budget" in blocked.blocking_reasons


@pytest.mark.parametrize("short", [None, "", "e" * 63])
@pytest.mark.parametrize("key", ["energy_product_version", "energy_capability_digest"])
def test_saved_graph_requires_energy_evidence(key, short):
    saved = _build().to_dict()
    saved["evidence"][key] = short
    constraints = irrigation_capability_graph_to_mpc_constraints(saved)
    assert constraints["status"] == "blocked"
    assert constraints["reason"] == "canonical_energy_capability_requalification_required"
    assert constraints["blocking_reasons"] == ["energy_capability_product_version_mismatch"]
    assert "hourly_operating_windows" not in constraints


@pytest.mark.parametrize(
    ("supply", "certified", "pump_kw", "reason"),
    [
        (57.9, 50.0, 48.0, "JOINT_POWER_LIMIT_EXCEEDED"),
        (58.0, 50.0, 48.0, None),
        (56.384, 48.384, 48.0, None),
        (58.0, 50.0, 50.0, None),
        (90.0, 48.0, 48.0, "PUMP_DEMAND_EXCEEDS_CERTIFIED_LOAD"),  # the solver's 48.384
        (90.0, 50.0, 50.000002, None),  # a rounded product of the same power
        (90.0, 50.0, 50.1, "PUMP_DEMAND_EXCEEDS_CERTIFIED_LOAD"),
    ],
)
def test_a_window_holds_every_load_and_the_pump_within_its_certificate(
    supply, certified, pump_kw, reason
):
    # 42 L/s * 0.32 kWh/m3 * 3.6 = 48.384 kW in the solver. Pivot adds 8 kW.
    energy = _energy()
    energy["hourly_envelopes"][0]["maximum_continuous_load_kw"] = supply
    energy["evidence"]["load_profiles"]["main-pump"]["continuous_kw"] = certified
    graph = _build(
        energy_capability=energy,
        hydraulic_capability=_hydraulic(electrical_power_kw=pump_kw),
    )
    window = graph.hourly_operating_windows[0]
    assert graph.operational_eligible is window["operational"] is (reason is None)
    assert window["reason_codes"] == ([reason] if reason else [])
    assert window["pump_demand_kw"] == max(pump_kw, 48.384)
    assert window["certified_pump_kw"] == certified


@pytest.mark.parametrize(
    ("demand", "supply", "opened"),
    [
        (61.0, 111, [False, False]),  # both were opened: 132 kW on a source of 111
        (40.0, 111, [True, True]),
        (
            40.0,
            89,
            [True, False],
        ),  # the second waits for power that would be there without the first
    ],
)
def test_two_fields_opened_in_one_hour_never_overdraw_their_source(demand, supply, opened):
    """Both owners' real products: neither field knows what the other's pump needs."""
    loads = [
        {
            "load_id": f"{kind}-{field}",
            "load_type": kind,
            "rated_kw": kw,
            "starting_kva": 10,
            "priority": 2 * field + (kind == "pivot_drive"),
            "certification_status": "certified",
            "evidence_digest": "a" * 64,
        }
        for field in (1, 2)
        for kind, kw in (("main_pump", 40), ("pivot_drive", 5))
    ]
    energy = build_canonical_energy_microgrid_capability(
        tenant_id="tenant-1",
        project_id="project-1",
        system={
            "energy_system_id": "energy-1",
            "certification_status": "certified",
            "quality": "field_validated",
            "pv_capacity_kwp": 1.0,
            "inverter_continuous_kw": 200.0,
            "inverter_peak_kva": 400.0,
            "pv_system_derate": 0.8,
            "pv_temperature_coefficient_per_c": -0.004,
            "evidence_digest": "a" * 64,
        },
        battery=None,
        generator=None,
        grid={
            "available": True,
            "contracted_kw": supply,
            "starting_kva": 400,
            "voltage_within_limits": True,
            "frequency_within_limits": True,
            "evidence_digest": "2" * 64,
        },
        loads=loads,
        weather_hours=[
            {
                "hour": "2026-07-13T20:00:00Z",
                "solar_radiation_w_m2": 0,
                "temperature_c": 20,
                "quality": "forecast",
                "snapshot_digest": "3" * 64,
            }
        ],
    )
    windows = [
        _build(
            energy_capability=energy,
            required_energy_load_ids=[f"main_pump-{field}", f"pivot_drive-{field}"],
            hydraulic_capability=_hydraulic(
                electrical_power_kw=demand,
                specific_energy_kwh_m3=demand / 42 / 3.6 - 1e-6,
            ),
        ).hourly_operating_windows[0]
        for field in (1, 2)
    ]
    assert windows[0]["maximum_available_power_kw"] == supply
    assert [window["operational"] for window in windows] == opened
    assert sum(demand + 5 for window in windows if window["operational"]) <= supply


def test_two_certified_records_of_one_pump_open_nothing():
    energy = _energy()
    energy["evidence"]["load_profiles"]["again"] = {
        "load_type": "main_pump",
        "continuous_kw": 60.0,
    }
    energy["hourly_envelopes"][0]["permitted_load_ids"].append("again")
    energy["hourly_envelopes"][0]["maximum_continuous_load_kw"] = 900.0
    graph = _build(
        energy_capability=energy,
        required_energy_load_ids=["main-pump", "again", "pivot-1"],
    )
    window = graph.hourly_operating_windows[0]
    assert not window["operational"]
    assert window["reason_codes"] == ["CERTIFIED_LOAD_POWER_UNKNOWN"]


def test_joint_window_requires_every_competing_profile():
    energy = _energy()
    energy["hourly_envelopes"][0]["permitted_load_ids"].append("pivot-2")
    assert not _build(energy_capability=energy).operational_eligible


def test_current_pipe_velocity_limit_reaches_graph_mpc():
    well = _well(maximum_flow_lps=60.0)
    hydraulic = build_canonical_hydraulic_capability(
        tenant_id="tenant-1",
        project_id="project-1",
        well_capability=well,
        pump={
            "pump_id": "pump-1",
            "certification_status": "certified",
            "motor_efficiency": 0.92,
            "curve_points": [
                {"flow_lps": 10.0, "head_m": 90.0, "efficiency": 0.68},
                {"flow_lps": 65.0, "head_m": 70.0, "efficiency": 0.72},
            ],
        },
        segments=[_pipe(200.0, 1.0)],
        target={
            "target_asset_id": "machine-1",
            "required_inlet_pressure_bar": 2.0,
            "elevation_gain_m": 0.0,
            "requested_flow_lps": 20.0,
        },
    )
    graph = _build(well_capability=well, hydraulic_capability=hydraulic)
    constraints = irrigation_capability_graph_to_mpc_constraints(graph)
    assert constraints["status"] == "available"
    assert constraints["maximum_flow_lps"] == pytest.approx(31.415927, abs=1e-6)
    assert graph.evidence["hydraulic_capability_digest"] == hydraulic.capability_digest
    assert graph.evidence["hydraulic_product_version"] == PRODUCT_VERSION


def test_saved_graph_cannot_supply_constraints_without_qualified_hydraulics():
    saved = _build().to_dict()
    del saved["evidence"]["hydraulic_product_version"]
    constraints = irrigation_capability_graph_to_mpc_constraints(saved)
    assert constraints["status"] == "blocked"
    assert constraints["reason"] == "canonical_hydraulic_capability_requalification_required"
    assert "maximum_flow_lps" not in constraints


def test_controller_telemetry_failure_blocks_entire_graph():
    graph = _build(controller=_controller(telemetry_fresh=False))
    assert graph.status == "blocked"
    assert graph.weakest_link == "controller"
    assert any("CONTROLLER_TELEMETRY_STALE" in item for item in graph.blocking_reasons)


def test_blocked_source_link_is_fail_closed():
    graph = _build(
        sprinkler_capability=_sprinkler(
            status="blocked",
            operational_eligible=False,
            blocking_reasons=["RUNOFF_RISK_HIGH"],
        )
    )
    assert graph.operational_eligible is False
    assert graph.weakest_link == "sprinkler"
    assert "SPRINKLER::RUNOFF_RISK_HIGH" in graph.blocking_reasons


def test_cross_link_identity_mismatch_blocks_graph():
    graph = _build(hydraulic_capability=_hydraulic(target_asset_id="other-machine"))
    assert graph.status == "blocked"
    assert "GRAPH_IDENTITY::HYDRAULIC_MACHINE_MISMATCH" in graph.blocking_reasons


def test_no_energy_window_blocks_graph():
    graph = _build(
        energy_capability=_energy(
            hourly_envelopes=[
                {
                    "hour": "2026-07-13T20:00:00Z",
                    "maximum_continuous_load_kw": 20.0,
                    "maximum_starting_kva": 30.0,
                    "permitted_load_ids": ["pivot-1"],
                    "energy_cost_per_kwh": 0.3,
                    "renewable_fraction": 0.2,
                }
            ]
        )
    )
    assert "GRAPH_ENERGY::NO_FEASIBLE_OPERATING_WINDOW" in graph.blocking_reasons


def test_digest_changes_when_any_link_changes():
    first = _build()
    second = _build(hydraulic_capability=_hydraulic(capability_digest="9" * 64))
    assert first.capability_digest != second.capability_digest


def test_mpc_boundary_exposes_only_verified_graph():
    graph = _build()
    constraints = irrigation_capability_graph_to_mpc_constraints(graph)
    assert constraints["status"] == "available"
    assert constraints["maximum_flow_lps"] == 42.0
    assert len(constraints["hourly_operating_windows"]) == 1
    assert constraints["required_energy_load_ids"] == ["main-pump", "pivot-1"]
    assert constraints["hourly_operating_windows"][0]["permitted_load_ids"] == [
        "main-pump",
        "pivot-1",
    ]
    blocked = irrigation_capability_graph_to_mpc_constraints(
        _build(controller=_controller(connection_status="offline"))
    )
    assert blocked["status"] == "blocked"
    assert blocked["weakest_link"] == "controller"


@pytest.mark.parametrize("link", ["well", "hydraulic", "sprinkler", "energy"])
@pytest.mark.parametrize("key", ["tenant_id", "project_id"])
@pytest.mark.parametrize("kind", ["foreign", "missing", "null", "empty"])
def test_graph_rejects_unbound_owner_product(link, key, kind):
    factories = {
        "well": _well,
        "hydraulic": _hydraulic,
        "sprinkler": _sprinkler,
        "energy": _energy,
    }
    capability = factories[link]()
    if kind == "missing":
        capability.pop(key)
    else:
        capability[key] = {"foreign": "other-owner", "null": None, "empty": ""}[kind]
    graph = _build(**{f"{link}_capability": capability})
    assert graph.status == "blocked"
    assert graph.operational_eligible is False
    assert graph.weakest_link == link
    assert f"{link.upper()}::OWNER_{key.upper()}_MISMATCH_OR_MISSING" in graph.blocking_reasons
    assert irrigation_capability_graph_to_mpc_constraints(graph)["status"] == "blocked"


@pytest.mark.parametrize("link", ["well", "hydraulic", "sprinkler", "energy"])
@pytest.mark.parametrize("key", ["tenant_id", "project_id"])
@pytest.mark.parametrize("kind", ["foreign", "missing"])
def test_unbound_owner_payload_does_not_influence_blocked_graph(link, key, kind):
    factories = {
        "well": _well,
        "hydraulic": _hydraulic,
        "sprinkler": _sprinkler,
        "energy": _energy,
    }

    def foreign_variant(marker, amount):
        capability = factories[link](
            capability_digest=marker * 64,
            limitations=[f"private-limitation-{marker}"],
            blocking_reasons=[f"private-reason-{marker}"],
            well_id=f"private-well-{marker}",
            pump_id=f"private-pump-{marker}",
            machine_id=f"private-machine-{marker}",
            energy_system_id=f"private-energy-{marker}",
            maximum_flow_lps=amount,
            maximum_daily_volume_m3=amount,
            remaining_daily_volume_m3=amount,
            remaining_seasonal_volume_m3=amount,
            maximum_deliverable_flow_lps=amount,
            terminal_pressure_bar=amount,
            electrical_power_kw=amount,
            specific_energy_kwh_m3=amount,
            maximum_safe_depth_mm_event=amount,
            runoff_safety_factor=amount,
            minimum_rest_hours=amount,
            hourly_envelopes=[
                {
                    "hour": f"private-hour-{marker}",
                    "maximum_continuous_load_kw": amount,
                    "permitted_load_ids": [f"private-load-{marker}"],
                    "energy_cost_per_kwh": amount,
                }
            ],
        )
        if kind == "missing":
            capability.pop(key)
        else:
            capability[key] = "foreign-owner"
        return _build(
            now=datetime(2026, 12, 17, tzinfo=UTC),
            **{f"{link}_capability": capability},
        )

    left = foreign_variant("1", 71.0)
    right = foreign_variant("2", 82.0)
    assert left.status == right.status == "blocked"
    assert left.operational_eligible is right.operational_eligible is False
    assert left.to_dict() == right.to_dict()
    assert "private-" not in str(left.to_dict())
    assert irrigation_capability_graph_to_mpc_constraints(left)["status"] == "blocked"


@pytest.mark.parametrize("key", ["tenant_id", "project_id"])
@pytest.mark.parametrize("kind", ["foreign", "missing", "null", "empty"])
def test_machine_owner_isolation(key, kind):
    def variant(marker):
        machine = _machine(
            capability_digest=marker * 64,
            machine_id=f"private-machine-{marker}",
            design_flow_lps=11.0 if marker == "1" else 22.0,
            limitations=[f"private-limitation-{marker}"],
        )
        if kind == "missing":
            machine.pop(key)
        else:
            machine[key] = {"foreign": "other-owner", "null": None, "empty": ""}[kind]
        return _build(machine_capability=machine, now=datetime(2026, 12, 17, tzinfo=UTC))

    first, second = variant("1"), variant("2")
    assert first.status == second.status == "blocked"
    assert first.to_dict() == second.to_dict()
    assert "private-" not in str(first.to_dict())
    assert f"MACHINE::OWNER_{key.upper()}_MISMATCH_OR_MISSING" in first.blocking_reasons
    assert irrigation_capability_graph_to_mpc_constraints(first)["status"] == "blocked"


@pytest.mark.parametrize("key", ["tenant_id", "machine_id"])
@pytest.mark.parametrize("kind", ["foreign", "missing", "null", "empty"])
def test_controller_owner_and_machine_binding_isolation(key, kind):
    def variant(marker):
        controller = _controller(
            controller_id=f"private-controller-{marker}",
            capability_digest=marker * 64,
            blocking_reasons=[f"private-reason-{marker}"],
        )
        if kind == "missing":
            controller.pop(key)
        else:
            controller[key] = {"foreign": "other-owner", "null": None, "empty": ""}[kind]
        return _build(controller=controller, now=datetime(2026, 12, 17, tzinfo=UTC))

    first, second = variant("1"), variant("2")
    assert first.status == second.status == "blocked"
    assert first.to_dict() == second.to_dict()
    assert "private-" not in str(first.to_dict())
    assert irrigation_capability_graph_to_mpc_constraints(first)["status"] == "blocked"


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "blocked"},
        {"operational_eligible": False},
        {"operational_eligible": 1},
        {"blocking_reasons": ["CONTROLLER_ACTIVE_ALARM"]},
    ],
)
def test_graph_never_upgrades_blocked_controller(overrides):
    graph = _build(controller=_controller(**overrides))
    assert graph.status == "blocked"
    assert irrigation_capability_graph_to_mpc_constraints(graph)["status"] == "blocked"


@pytest.mark.parametrize("integration_mode", ["dry_run", "human_approved_control"])
def test_real_controller_alarm_survives_adapter_to_graph(integration_mode):
    from api.controller_edge_adapter import (
        build_controller_capability_snapshot,
        build_controller_handshake,
        controller_capability_to_graph_input,
        normalize_controller_telemetry,
    )

    now = datetime(2026, 12, 17, tzinfo=UTC)
    handshake = build_controller_handshake(
        tenant_id="tenant-1",
        controller_id="controller-1",
        machine_id="machine-1",
        protocol="mqtt",
        provider="synthetic",
        model=None,
        firmware_version=None,
        integration_mode=integration_mode,
        capabilities={"read_status": True, "read_position": True, "start_stop": True},
        certification_status="certified",
        identity_fingerprint="synthetic-fingerprint",
        observed_at=now,
    )
    for alarms in ([], ["LOW_PRESSURE"]):
        telemetry = normalize_controller_telemetry(
            handshake=handshake,
            payload={"connection_status": "online", "alarm_codes": alarms},
            sequence_number=1,
            observed_at=now,
            received_at=now,
            source_message_id="synthetic-message",
        )
        snapshot = build_controller_capability_snapshot(
            handshake=handshake, telemetry=telemetry, now=now
        )
        projected = controller_capability_to_graph_input(snapshot)
        assert projected["tenant_id"] == snapshot.tenant_id
        assert projected["status"] == snapshot.status
        assert projected["operational_eligible"] is snapshot.operational_eligible
        graph = _build(controller=projected, now=now)
        assert graph.operational_eligible is (not alarms)
        if alarms:
            assert "CONTROLLER::CONTROLLER_ACTIVE_ALARM" in graph.blocking_reasons


pytestmark = pytest.mark.unit


def test_graph_records_exact_owner_source_identities():
    graph = _build(
        well_capability=_well(water_source_id="water-1"),
        sprinkler_capability=_sprinkler(package_id="package-1"),
    )
    assert graph.operational_eligible is True
    assert graph.evidence["well_water_source_id"] == "water-1"
    assert graph.evidence["sprinkler_package_id"] == "package-1"
    assert graph.evidence["well_capability_digest"] == "a" * 64
    assert graph.evidence["sprinkler_capability_digest"] == "d" * 64


@pytest.mark.parametrize("changed", ["well", "sprinkler"])
def test_graph_digest_binds_exact_source_identity_at_fixed_time(changed):
    now = datetime(2026, 12, 18, tzinfo=UTC)
    first = _build(
        now=now,
        well_capability=_well(water_source_id="water-1"),
        sprinkler_capability=_sprinkler(package_id="package-1"),
    )
    second = _build(
        now=now,
        well_capability=_well(water_source_id="water-2" if changed == "well" else "water-1"),
        sprinkler_capability=_sprinkler(
            package_id="package-2" if changed == "sprinkler" else "package-1"
        ),
    )
    assert first.operational_eligible is second.operational_eligible is True
    assert first.capability_digest != second.capability_digest


@pytest.mark.parametrize("link", ["well", "sprinkler"])
def test_graph_does_not_record_source_identity_from_foreign_owner(link):
    graph = _build(
        **{
            f"{link}_capability": (
                _well(tenant_id="foreign", water_source_id="private-water")
                if link == "well"
                else _sprinkler(tenant_id="foreign", package_id="private-package")
            )
        }
    )
    assert graph.operational_eligible is False
    key = "well_water_source_id" if link == "well" else "sprinkler_package_id"
    assert graph.evidence.get(key) is None
    assert "private-" not in str(graph.to_dict())


@pytest.mark.parametrize(
    ("link", "factory", "key"),
    [
        ("well", _well, "maximum_flow_lps"),
        ("hydraulic", _hydraulic, "maximum_deliverable_flow_lps"),
        ("machine", _machine, "design_flow_lps"),
    ],
)
@pytest.mark.parametrize("value", [None, 0.0, -1.0, float("nan"), True])
def test_unproven_owner_flow_cannot_be_ignored(link, factory, key, value):
    capability = factory(**{key: value})
    graph = _build(**{f"{link}_capability": capability})
    assert graph.status == "blocked"
    assert graph.maximum_flow_lps == 0.0
    assert "GRAPH_CAPACITY::NO_DELIVERABLE_FLOW" in graph.blocking_reasons
    constraints = irrigation_capability_graph_to_mpc_constraints(graph)
    assert constraints["status"] == "blocked"
    assert "maximum_flow_lps" not in constraints


def test_saved_graph_before_required_flow_limits_needs_requalification():
    saved = _build().to_dict()
    saved["product_version"] = "irrigation-capability-graph/1.1.0"
    constraints = irrigation_capability_graph_to_mpc_constraints(saved)
    assert constraints["status"] == "blocked"
    assert "maximum_flow_lps" not in constraints


def test_fresh_shared_battery_graph_cannot_authorize_independent_field_mpc():
    from api.canonical_irrigation_capability_graph import (
        irrigation_capability_graph_blocker,
    )
    from test_energy_horizon_budget import _horizon_product

    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    result, _, _ = _horizon_product(now=now)
    energy = result.to_dict()
    graph = _build(
        tenant_id="synthetic-tenant",
        project_id="synthetic-farm180",
        energy_capability=energy,
        now=now,
    )
    assert not graph.operational_eligible
    assert "GRAPH_ENERGY::battery_shared_allocation_required" in graph.blocking_reasons
    saved = graph.to_dict()
    saved["status"] = "verified"
    saved["operational_eligible"] = True
    saved["evidence"]["hydraulic_product_version"] = PRODUCT_VERSION
    saved["evidence"]["hydraulic_capability_digest"] = "b" * 64
    assert (
        irrigation_capability_graph_blocker(saved, now=now) == "battery_shared_allocation_required"
    )
    assert (
        irrigation_capability_graph_blocker(saved, now=now + timedelta(seconds=299))
        == "battery_energy_observation_requalification_required"
    )


def _shared_battery_graph_and_receipt():
    from test_energy_horizon_budget import _horizon_product

    now = datetime(2026, 7, 13, 19, 59, tzinfo=UTC)
    expiry = (now + timedelta(hours=4)).isoformat()
    result, _, _ = _horizon_product(
        now=now,
        battery_changes={"valid_until": expiry},
        system_changes={"maximum_battery_reading_age_seconds": 20000},
    )
    owner = {"tenant_id": "synthetic-tenant", "project_id": "synthetic-farm180"}
    graph = _build(
        **owner,
        now=now,
        energy_capability=result.to_dict(),
        well_capability=_well(**owner, minimum_rest_hours=1.0),
        hydraulic_capability=_hydraulic(
            **owner, electrical_power_kw=45, specific_energy_kwh_m3=0.25
        ),
        machine_capability=_machine(**owner),
        sprinkler_capability=_sprinkler(**owner),
        controller=_controller(tenant_id=owner["tenant_id"]),
        required_energy_load_ids=["pump", "pivot-a"],
    ).to_dict()
    receipt = {
        **owner,
        "field_id": graph["field_id"],
        "season_id": graph["season_id"],
        "energy_system_id": graph["energy_system_id"],
        "battery_id": "synthetic-battery",
        "battery_observation_digest": graph["evidence"]["battery_energy_evidence"][
            "battery_observation_digest"
        ],
        "energy_capability_digest": result.capability_digest,
        "plan_digest": "1" * 64,
        "reservation_digest": "2" * 64,
        "status": "held",
        "execution_allowed": False,
        "valid_until": expiry,
        "reserved_kwh": 44.166667,
        "actions": [
            {
                "request_id": "request-22",
                "field_id": graph["field_id"],
                "season_id": graph["season_id"],
                "hour": "2026-07-13T22:00:00Z",
                "required_load_ids": ["pump", "pivot-a"],
                "runtime_minutes": 50,
                "expected_total_power_kw": 53,
                "battery_energy_kwh": 44.166667,
            }
        ],
    }
    return now, graph, receipt


def _shared_commissioning_gate(graph, now, **overrides):
    from api.irrigation_commissioning_certification import (
        apply_commissioning_executability_gate,
    )
    from test_irrigation_commissioning_certification import certification, evidence_set

    scope = {key: graph[key] for key in ("tenant_id", "project_id", "field_id", "machine_id")}
    values = dict(
        **scope,
        season_id=graph["season_id"],
        controller_id=graph["controller_id"],
        energy_system_id=graph["energy_system_id"],
        irrigation_capability_digest=graph["capability_digest"],
        now=now,
        certified_at=now - timedelta(days=1),
        valid_until=now + timedelta(days=1),
        evidence=evidence_set(scope=scope, now=now, power=53),
        maximum_power_kw=53,
        certification_scope=["shared_battery_recommendation"],
    )
    values.update(overrides)
    cert = certification(**values)
    return apply_commissioning_executability_gate(capability_graph=graph, certification=cert)


def test_held_shared_battery_uses_later_hour_actual_runtime_and_all_loads():
    from api.canonical_irrigation_capability_graph import (
        irrigation_capability_graph_blocker,
        shared_battery_graph_candidate,
        shared_battery_mpc_constraints,
    )
    from test_hourly_energy_aware_irrigation_mpc import solve

    now, graph, receipt = _shared_battery_graph_and_receipt()
    assert graph["status"] == "blocked"
    assert irrigation_capability_graph_blocker(graph, now=now) is not None
    assert shared_battery_graph_candidate(graph, now=now)
    assert graph["hourly_operating_windows"][-1]["operational"] is False
    view = shared_battery_mpc_constraints(graph, receipt, now=now)
    assert view is not None
    assert view["operational_eligible"] is view["execution_allowed"] is False
    assert [w["operational"] for w in view["hourly_operating_windows"]] == [
        False,
        False,
        True,
    ]
    weather = [
        {**w, "etc_mm": 1.0, "effective_rain_mm": 0.0} for w in view["hourly_operating_windows"]
    ]
    result = solve(
        tenant_id=graph["tenant_id"],
        field_id=graph["field_id"],
        season_id=graph["season_id"],
        irrigation_capability=view,
        commissioning_gate=_shared_commissioning_gate(graph, now),
        hourly_forecast=weather,
        area_ha=12.6,
        now=now,
    )
    assert result.actions
    assert len(result.actions) == 1
    action = result.actions[0]
    assert action["hour"] == receipt["actions"][0]["hour"]
    assert action["runtime_minutes"] == pytest.approx(50)
    assert action["expected_energy_kwh"] == pytest.approx(31.5)
    assert action["expected_total_load_energy_kwh"] == pytest.approx(44.166667)
    assert action["battery_energy_kwh"] <= receipt["reserved_kwh"]
    assert (
        result.source_digests["shared_battery_reservation_digest"] == receipt["reservation_digest"]
    )
    assert result.objectives["j2_total_energy_kwh"] == pytest.approx(action["battery_energy_kwh"])
    assert result.execution_allowed is False and result.recommendation_only is True


@pytest.mark.parametrize(
    "changes",
    [
        {"tenant_id": "foreign"},
        {"project_id": "foreign"},
        {"field_id": "foreign"},
        {"season_id": "foreign"},
        {"energy_system_id": "foreign"},
        {"battery_id": "foreign"},
        {"battery_observation_digest": "3" * 64},
        {"energy_capability_digest": "3" * 64},
        {"execution_allowed": True},
        {"status": "expired"},
        {"reserved_kwh": 1000},
        {"valid_until": "2026-07-13T22:30:00Z"},
        {"valid_until": "2026-07-13T19:58:00Z"},
    ],
)
def test_shared_receipt_requires_same_fresh_owner_and_valid_interval(changes):
    from api.canonical_irrigation_capability_graph import shared_battery_mpc_constraints

    now, graph, receipt = _shared_battery_graph_and_receipt()
    assert shared_battery_mpc_constraints(graph, {**receipt, **changes}, now=now) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"runtime_minutes": 60},
        {"runtime_minutes": 1},
        {"battery_energy_kwh": 31.5},
        {"expected_total_power_kw": 45},
        {"required_load_ids": ["pump"]},
        {"field_id": "foreign"},
        {"hour": "2026-07-13T23:00:00Z"},
        {"hour": "2026-07-13T22:15:00Z"},
    ],
)
def test_shared_receipt_rejects_bad_action(changes):
    from api.canonical_irrigation_capability_graph import shared_battery_mpc_constraints

    now, graph, receipt = _shared_battery_graph_and_receipt()
    receipt["actions"][0].update(changes)
    assert shared_battery_mpc_constraints(graph, receipt, now=now) is None


def test_shared_solver_refuses_missing_or_changed_allocation_and_uncommissioned_gate():
    from api.canonical_irrigation_capability_graph import shared_battery_mpc_constraints
    from test_hourly_energy_aware_irrigation_mpc import gate, solve

    now, graph, receipt = _shared_battery_graph_and_receipt()
    view = shared_battery_mpc_constraints(graph, receipt, now=now)
    assert view is not None
    weather = [
        {**w, "etc_mm": 1.0, "effective_rain_mm": 0.0} for w in view["hourly_operating_windows"]
    ]
    args = {
        "tenant_id": graph["tenant_id"],
        "field_id": graph["field_id"],
        "season_id": graph["season_id"],
        "hourly_forecast": weather,
        "now": now,
    }
    bad = {k: v for k, v in view.items() if k != "shared_battery_allocation"}
    assert (
        "SHARED_BATTERY_ALLOCATION_REQUIRED"
        in solve(irrigation_capability=bad, **args).blocking_reasons
    )
    assert (
        "SHARED_BATTERY_RECOMMENDATION_GATE_REQUIRED"
        in solve(
            irrigation_capability=view,
            commissioning_gate=gate(False),
            **args,
        ).blocking_reasons
    )
    view["shared_battery_allocation"]["reserved_kwh"] = 100
    assert (
        "INVALID_SHARED_BATTERY_ALLOCATION"
        in solve(irrigation_capability=view, **args).blocking_reasons
    )


def test_shared_plan_grants_only_this_pivot_and_charges_the_full_owner_plan():
    from api.canonical_irrigation_capability_graph import shared_battery_mpc_constraints
    from test_hourly_energy_aware_irrigation_mpc import solve

    now, graph, receipt = _shared_battery_graph_and_receipt()
    receipt["actions"].insert(
        0,
        {
            **receipt["actions"][0],
            "request_id": "pivot-b-20",
            "hour": "2026-07-13T20:00:00Z",
            "required_load_ids": ["pump", "pivot-b"],
        },
    )
    receipt["reserved_kwh"] = 88.333334
    view = shared_battery_mpc_constraints(graph, receipt, now=now)
    assert view is not None
    allocation = view["shared_battery_allocation"]
    assert allocation["plan_reserved_kwh"] == 88.333334
    assert allocation["reserved_kwh"] == 44.166667
    assert [g["request_id"] for g in allocation["actions"]] == ["request-22"]
    # Even if the caller's forecast supplies power in the other pivot's hour,
    # this solver only sees its own allocation.
    rows = [
        {
            **w,
            "etc_mm": 1.0,
            "effective_rain_mm": 0.0,
            "maximum_available_power_kw": 100.0,
            "maximum_starting_kva": 100.0,
            "permitted_load_ids": ["pump", "pivot-a"],
        }
        for w in view["hourly_operating_windows"]
    ]
    result = solve(
        tenant_id=graph["tenant_id"],
        field_id=graph["field_id"],
        season_id=graph["season_id"],
        irrigation_capability=view,
        commissioning_gate=_shared_commissioning_gate(graph, now),
        hourly_forecast=rows,
        area_ha=12.6,
        now=now,
    )
    assert [a["hour"] for a in result.actions] == ["2026-07-13T22:00:00Z"]
    assert result.actions[0]["shared_request_id"] == "request-22"
    assert result.actions[0]["battery_energy_kwh"] <= allocation["reserved_kwh"]


@pytest.mark.parametrize("hour", [None, "not-a-date", "2026-07-13T22:00:00"])
def test_shared_receipt_requires_an_absolute_hour(hour):
    from api.canonical_irrigation_capability_graph import shared_battery_mpc_constraints

    now, graph, receipt = _shared_battery_graph_and_receipt()
    receipt["actions"][0]["hour"] = hour
    assert shared_battery_mpc_constraints(graph, receipt, now=now) is None


@pytest.mark.parametrize(
    "change",
    [
        {"valid_until": "tomorrow"},
        {"actions": [None]},
        {"reserved_kwh": 45},
    ],
)
def test_shared_receipt_rejects_unreadable_or_unbalanced_grants(change):
    from api.canonical_irrigation_capability_graph import shared_battery_mpc_constraints

    now, graph, receipt = _shared_battery_graph_and_receipt()
    assert shared_battery_mpc_constraints(graph, {**receipt, **change}, now=now) is None


@pytest.mark.parametrize("first,accepted", [(20, True), (21, False)])
def test_other_pivot_charges_whole_plan_and_shares_rest_but_not_hours(first, accepted):
    from api.canonical_irrigation_capability_graph import shared_battery_mpc_constraints

    now, graph, receipt = _shared_battery_graph_and_receipt()
    grant = receipt["actions"][0]
    receipt["actions"].append(
        dict(
            grant,
            request_id="other",
            required_load_ids=["pump", "pivot-b"],
            hour=f"2026-07-13T{first}:00:00Z",
        )
    )
    receipt["reserved_kwh"] = 88.333334
    view = shared_battery_mpc_constraints(graph, receipt, now=now)
    if not accepted:
        assert view is None
        return
    allocation = view["shared_battery_allocation"]
    assert allocation["reserved_kwh"] == 44.166667
    assert allocation["plan_reserved_kwh"] == receipt["reserved_kwh"]
    assert [a["hour"] for a in allocation["actions"]] == [grant["hour"]]


@pytest.mark.parametrize(
    "change",
    [
        {"valid_until": "not-a-time"},
        {"valid_until": "2026-07-13T21:00:00"},
        {"tenant_id": "other"},
        {"reservation_digest": "short"},
        {"plan_reserved_kwh": 1},
        {"minimum_off_minutes": 0},
        {"required_load_ids": ["pump"]},
        {"actions": [None]},
        {"reserved_kwh": 42},
    ],
)
def test_solver_rechecks_reconstructed_allocation(change):
    from api.canonical_irrigation_capability_graph import shared_battery_mpc_constraints
    from api.hourly_energy_aware_irrigation_mpc import (
        _digest,
        _shared_allocation_windows,
    )

    now, graph, receipt = _shared_battery_graph_and_receipt()
    view = shared_battery_mpc_constraints(graph, receipt, now=now)
    scope = {k: graph[k] for k in ("tenant_id", "field_id", "season_id")}
    allocation = dict(view["shared_battery_allocation"])
    assert _shared_allocation_windows(allocation, view, **scope, now=now)
    allocation.update(change)
    del allocation["allocation_digest"]
    allocation["allocation_digest"] = _digest(allocation)
    assert _shared_allocation_windows(allocation, view, **scope, now=now) is None


@pytest.mark.parametrize("hour", ["2026-07-13T22:00:00", "tomorrow", "2026-07-13T22:01:00Z"])
def test_solver_rejects_noncanonical_grant_time(hour):
    from api.canonical_irrigation_capability_graph import shared_battery_mpc_constraints
    from api.hourly_energy_aware_irrigation_mpc import (
        _digest,
        _shared_allocation_windows,
    )

    now, graph, receipt = _shared_battery_graph_and_receipt()
    view = shared_battery_mpc_constraints(graph, receipt, now=now)
    scope = {k: graph[k] for k in ("tenant_id", "field_id", "season_id")}
    allocation = dict(view["shared_battery_allocation"])
    allocation["actions"] = [dict(allocation["actions"][0], hour=hour)]
    del allocation["allocation_digest"]
    allocation["allocation_digest"] = _digest(allocation)
    assert _shared_allocation_windows(allocation, view, **scope, now=now) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["held", "timeout", "foreign", "changed", "alias", "missing"])
async def test_runtime_reads_only_a_bound_current_hold(monkeypatch, case):
    from functools import partial
    from unittest.mock import AsyncMock

    from api import irrigation_runtime_orchestrator as runtime

    now, graph, receipt = _shared_battery_graph_and_receipt()
    for name in ("shared_battery_graph_candidate", "shared_battery_mpc_constraints"):
        monkeypatch.setattr(runtime, name, partial(getattr(runtime, name), now=now))
    scope = {k: graph[k] for k in ("tenant_id", "field_id", "season_id")}
    reader = AsyncMock(return_value=None if case == "missing" else receipt)
    if case == "timeout":
        reader.side_effect = TimeoutError()
    elif case == "foreign":
        scope["field_id"] = "other"
    elif case == "changed":
        graph["maximum_flow_lps"] += 1
    elif case == "alias":
        graph["irrigation_capability_digest"] = "0" * 64
    monkeypatch.setattr(runtime, "read_shared_battery_reservation", reader)
    view = await runtime._read_shared_battery_mpc_constraints(None, graph=graph, **scope)
    if case in {"changed", "alias", "foreign"}:
        reader.assert_not_awaited()
    else:
        reader.assert_awaited_once()
        assert reader.await_args.kwargs["battery_id"] == receipt["battery_id"]
    if case == "held":
        assert view["execution_allowed"] is False
        assert view["shared_battery_allocation"]["reserved_kwh"] == receipt["reserved_kwh"]
    else:
        assert view is None


@pytest.mark.parametrize("change", ["operational", "evidence", "planning", "observation"])
def test_shared_solver_rejects_loss_of_recommendation_boundary(change):
    from api.canonical_irrigation_capability_graph import shared_battery_mpc_constraints
    from api.hourly_energy_aware_irrigation_mpc import _shared_allocation_windows

    now, graph, receipt = _shared_battery_graph_and_receipt()
    view = shared_battery_mpc_constraints(graph, receipt, now=now)
    scope = {k: graph[k] for k in ("tenant_id", "field_id", "season_id")}
    if change == "operational":
        view["execution_allowed"] = True
    elif change == "evidence":
        del view["evidence"]
    elif change == "planning":
        del view["evidence"]["shared_battery_planning"]
    else:
        del view["evidence"]["battery_energy_evidence"]["battery_observation"]
    assert (
        _shared_allocation_windows(view["shared_battery_allocation"], view, **scope, now=now)
        is None
    )


@pytest.mark.parametrize("case", ["extra_hour", "missing_hour", "empty_physical_hours"])
def test_graph_windows_must_match_the_battery_horizon(case):
    from api.canonical_irrigation_capability_graph import (
        _digest,
        shared_battery_mpc_constraints,
    )

    now, graph, receipt = _shared_battery_graph_and_receipt()
    windows = graph["hourly_operating_windows"]
    if case == "extra_hour":
        windows.append(dict(windows[0], hour="2026-07-13T23:00:00Z"))
    elif case == "missing_hour":
        windows.pop(0)
    else:
        graph["evidence"]["shared_battery_planning"]["hours"] = []
    del graph["capability_digest"]
    graph["capability_digest"] = _digest(graph)
    assert shared_battery_mpc_constraints(graph, receipt, now=now) is None


@pytest.mark.parametrize("first,accepted", [(20, True), (21, False)])
def test_solver_rechecks_rest_between_two_grants(first, accepted):
    from api.canonical_irrigation_capability_graph import shared_battery_mpc_constraints
    from api.hourly_energy_aware_irrigation_mpc import (
        _digest,
        _shared_allocation_windows,
    )

    now, graph, receipt = _shared_battery_graph_and_receipt()
    view = shared_battery_mpc_constraints(graph, receipt, now=now)
    allocation = dict(view["shared_battery_allocation"])
    allocation["actions"].append(
        dict(
            allocation["actions"][0],
            request_id="early",
            hour=f"2026-07-13T{first}:00:00Z",
        )
    )
    allocation["reserved_kwh"] = allocation["plan_reserved_kwh"] = 88.333334
    del allocation["allocation_digest"]
    allocation["allocation_digest"] = _digest(allocation)
    scope = {k: graph[k] for k in ("tenant_id", "field_id", "season_id")}
    windows = _shared_allocation_windows(allocation, view, **scope, now=now)
    assert (windows is not None) is accepted


@pytest.mark.parametrize(
    "defect",
    [
        "legacy",
        "executable",
        "different_scope",
        "different_graph",
        "gate_digest",
        "expired",
        "shorter_than_action",
        "unsafe_cert",
        "wrong_scope",
        "extra_blocker",
        "allocation_digest",
        "absent_view",
        "boolean_minutes",
        "zero_minutes",
        "long_duration",
        "naive_hour",
        "missing_hour",
    ],
)
def test_shared_recommendation_gate_refuses_nonqualified_proof(defect):
    from api.canonical_irrigation_capability_graph import shared_battery_mpc_constraints
    from api.irrigation_commissioning_certification import (
        _digest,
        shared_battery_recommendation_gate,
    )

    now, graph, receipt = _shared_battery_graph_and_receipt()
    view = shared_battery_mpc_constraints(graph, receipt, now=now)
    gate = _shared_commissioning_gate(graph, now)
    assert gate["execution_allowed"] is False
    assert gate["status"] == "blocked"
    proof = shared_battery_recommendation_gate(capability=view, commissioning_gate=gate, now=now)
    assert proof and proof["execution_allowed"] is False
    if defect == "legacy":
        gate.pop("shared_battery_recommendation_eligible")
    elif defect == "executable":
        gate.update(status="executable", execution_allowed=True)
    elif defect == "different_scope":
        gate["project_id"] = "foreign"
    elif defect == "different_graph":
        gate["irrigation_capability_digest"] = "3" * 64
    elif defect == "expired":
        gate["valid_until"] = now.isoformat()
    elif defect == "shorter_than_action":
        gate["valid_until"] = (now + timedelta(hours=2, minutes=10)).isoformat()
    elif defect == "unsafe_cert":
        gate = _shared_commissioning_gate(graph, now, certification_status="revoked")
    elif defect == "wrong_scope":
        gate = _shared_commissioning_gate(graph, now, certification_scope=["irrigation_execution"])
    elif defect == "extra_blocker":
        gate["blocking_reasons"].append("SAFETY_CHECK_EMERGENCY_STOP_REQUIRED")
    elif defect == "allocation_digest":
        view["shared_battery_allocation"]["allocation_digest"] = "1" * 64
    elif defect == "absent_view":
        view = None
    elif defect in {
        "boolean_minutes",
        "zero_minutes",
        "long_duration",
        "naive_hour",
        "missing_hour",
    }:
        allocation = view["shared_battery_allocation"]
        action = allocation["actions"][0]
        if defect in {"naive_hour", "missing_hour"}:
            action["hour"] = "2026-07-13T20:00:00" if defect == "naive_hour" else None
        else:
            action["runtime_minutes"] = {
                "boolean_minutes": True,
                "zero_minutes": 0,
                "long_duration": 61,
            }[defect]
        # Recompute the envelope so the semantic checks, not a stale digest, reject it.
        allocation["allocation_digest"] = _digest(
            {k: v for k, v in allocation.items() if k != "allocation_digest"}
        )
    if defect != "gate_digest":
        gate["executability_digest"] = _digest(
            {k: v for k, v in gate.items() if k != "executability_digest"}
        )
    else:
        gate["executability_digest"] = "4" * 64
    assert (
        shared_battery_recommendation_gate(capability=view, commissioning_gate=gate, now=now)
        is None
    )
