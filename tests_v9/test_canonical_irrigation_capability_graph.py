from datetime import UTC, datetime

import pytest
from api.canonical_hydraulic_capability import PRODUCT_VERSION, build_canonical_hydraulic_capability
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


def _loads(pump=50.0, drive=5.0):
    return [
        {"load_id": "main-pump", "load_type": "main_pump", "continuous_kw": pump},
        {"load_id": "pivot-1", "load_type": "pivot_drive", "continuous_kw": drive},
    ]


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
        "required_energy_loads": _loads(),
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
    assert [item["operational"] for item in graph.hourly_operating_windows] == [True, False]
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


def _hour(limit_kw, permitted=("main-pump", "pivot-1")):
    return _energy(
        hourly_envelopes=[
            {
                "hour": "2026-07-13T10:00:00Z",
                "maximum_continuous_load_kw": limit_kw,
                "maximum_starting_kva": 200.0,
                "permitted_load_ids": list(permitted),
            }
        ]
    )


@pytest.mark.parametrize(
    ("hydraulic_kw", "pump_kw", "drive_kw", "limit_kw", "required_kw", "runs"),
    [
        (48.0, 48.0, 8.0, 50.0, 56.0, False),  # each fits alone, together they do not
        (30.0, 30.0, 5.0, 50.0, 35.0, True),
        (48.0, 50.0, 5.0, 55.0, 55.0, True),  # the pump counts once, at its larger figure
        (52.0, 50.0, 5.0, 55.0, 57.0, False),
    ],
)
def test_the_loads_of_one_field_share_the_hour(
    hydraulic_kw, pump_kw, drive_kw, limit_kw, required_kw, runs
):
    graph = _build(
        hydraulic_capability=_hydraulic(
            electrical_power_kw=hydraulic_kw, specific_energy_kwh_m3=hydraulic_kw / (42 * 3.6)
        ),
        energy_capability=_hour(limit_kw),
        required_energy_loads=_loads(pump_kw, drive_kw),
    )
    window = graph.hourly_operating_windows[0]
    assert graph.required_electrical_power_kw == required_kw
    assert window["operational"] is runs
    assert window["reason_codes"] == ([] if runs else ["REQUIRED_POWER_EXCEEDS_ENERGY_WINDOW"])
    assert graph.operational_eligible is runs
    if runs:
        constraints = irrigation_capability_graph_to_mpc_constraints(graph)
        assert constraints["required_electrical_power_kw"] == required_kw


def test_the_drive_is_added_to_the_pump_at_the_flow_the_schedule_runs():
    """The product was asked for 20 l/s (20 kW); the schedule pumps 42 l/s, which draws 48.4 kW."""
    graph = _build(
        hydraulic_capability=_hydraulic(electrical_power_kw=20.0),
        energy_capability=_hour(50.0),
        required_energy_loads=_loads(25.0, 8.0),
    )
    assert graph.required_electrical_power_kw == pytest.approx(42 * 0.32 * 3.6 + 8)
    assert not graph.operational_eligible


def test_the_pump_is_counted_at_the_flow_of_the_whole_chain():
    """The machine takes 25 of the 42 l/s the pipe could carry: the schedule pumps 25."""
    graph = _build(
        hydraulic_capability=_hydraulic(electrical_power_kw=30.0),
        machine_capability=_machine(design_flow_lps=25.0),
        required_energy_loads=_loads(20.0, 8.0),
    )
    assert graph.required_electrical_power_kw == pytest.approx(30.0 + 8.0)


@pytest.mark.parametrize("drive_kw", [None, 0.0, -1.0, float("nan"), "5"])
def test_a_load_without_a_power_never_opens_an_hour(drive_kw):
    graph = _build(required_energy_loads=_loads(drive=drive_kw))
    assert graph.required_electrical_power_kw is None
    assert not graph.operational_eligible
    assert all(
        "REQUIRED_ELECTRICAL_POWER_UNKNOWN" in item["reason_codes"]
        for item in graph.hourly_operating_windows
    )


def test_a_graph_saved_before_the_loads_were_summed_needs_requalification():
    saved = _build().to_dict()
    saved["product_version"] = "irrigation-capability-graph/1.2.0"
    assert irrigation_capability_graph_to_mpc_constraints(saved)["status"] == "blocked"
