#!/usr/bin/env python3
"""Ratchet for the server-owned irrigation runtime orchestrator."""

import ast
import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path


def check_hourly_budgets(path: Path) -> None:
    """Exercise the pure solver: source spelling cannot prove cumulative budgets."""
    spec = importlib.util.spec_from_file_location("_hourly_mpc_budget_guard", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    # The real solver now imports the pure commissioning contract via `api`.
    # Resolve that package from the same service tree, even for a direct CI invocation.
    platform_root = str(path.resolve().parents[1])
    sys.path.insert(0, platform_root)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(platform_root)
    start = datetime(2026, 7, 13, 20, tzinfo=UTC)
    digest = "a" * 64
    forecast = [
        {
            "hour": (start + timedelta(hours=index)).isoformat(),
            "etc_mm": 0.2,
            "effective_rain_mm": 0.0,
            "maximum_available_power_kw": 100.0,
            "maximum_starting_kva": 100.0,
            "energy_cost_per_kwh": 0.2,
            "renewable_fraction": 0.8,
            "permitted_load_ids": ["guard-pump"],
            "energy_window_digest": digest,
        }
        for index in range(8)
    ]

    def probe(*, area_ha=4.5, minimum_runtime_minutes=30.0, **limits):
        result = module.solve_hourly_energy_aware_mpc(
            tenant_id="guard-tenant",
            field_id="guard-field",
            season_id="guard-season",
            canonical_water_state={
                "operational_eligible": True,
                "taw_mm": 120.0,
                "raw_mm": 60.0,
                "depletion_mm": 70.0,
                "water_state_digest": digest,
                "weather_snapshot_digest": digest,
                "soil_profile_digest": digest,
                "season_state_digest": digest,
            },
            irrigation_capability={
                "status": "verified",
                "maximum_flow_lps": 50.0,
                "maximum_daily_depth_mm": 6.0,
                "maximum_safe_depth_mm_event": 4.0,
                "specific_energy_kwh_m3": 0.3,
                "pump_starting_kva": 25.0,
                "required_energy_load_ids": ["guard-pump"],
                "irrigation_capability_digest": digest,
                **limits,
            },
            commissioning_gate={
                "status": "executable",
                "execution_allowed": True,
                "executability_digest": digest,
            },
            hourly_forecast=forecast,
            area_ha=area_ha,
            minimum_runtime_minutes=minimum_runtime_minutes,
            minimum_off_hours=1,
        )
        assert result.actions, "hourly budget contract: feasible probes must schedule water"
        assert result.execution_allowed is False and result.recommendation_only is True
        for previous, following in pairwise(result.actions):
            elapsed = datetime.fromisoformat(following["hour"]) - datetime.fromisoformat(
                previous["hour"]
            )
            assert elapsed >= timedelta(hours=1, minutes=previous["runtime_minutes"]), (
                "hourly budget contract: rest starts after pump stops"
            )
        return result.actions

    event = probe(maximum_safe_depth_mm_event=2.0, maximum_daily_depth_mm=100.0)
    assert all(Decimal(str(action["irrigation_depth_mm"])) <= 2 for action in event), (
        "hourly budget contract: event ceiling"
    )

    daily = {}
    for action in probe():
        day = datetime.fromisoformat(action["hour"]).astimezone(UTC).date()
        daily[day] = daily.get(day, Decimal(0)) + Decimal(str(action["irrigation_depth_mm"]))
    assert all(depth <= 6 for depth in daily.values()), (
        "hourly budget contract: cumulative daily ceiling"
    )
    assert daily == {start.date(): Decimal(6), (start + timedelta(days=1)).date(): Decimal(6)}, (
        "hourly budget contract: daily budgets renew at UTC midnight"
    )

    seasonal = probe(remaining_seasonal_volume_m3=450.0)
    volume = sum(Decimal(str(action["irrigation_volume_m3"])) for action in seasonal)
    assert volume <= 450, "hourly budget contract: cumulative seasonal ceiling"
    assert volume == 450 and len({action["hour"][:10] for action in seasonal}) == 2, (
        "hourly budget contract: seasonal balance is shared across days"
    )

    # Non-integral volume per mm exposes published rounding, including the
    # conservative seasonal debit when each action rounds its volume upward.
    fractional = probe(
        maximum_daily_depth_mm=1.000001,
        maximum_safe_depth_mm_event=0.3333338,
        remaining_seasonal_volume_m3=3.333329,
        area_ha=0.3333333,
        minimum_runtime_minutes=0,
    )
    volume = sum(Decimal(str(action["irrigation_volume_m3"])) for action in fractional)
    assert Decimal("3.33332") <= volume <= Decimal("3.333329"), (
        "hourly budget contract: published seasonal precision"
    )


def assert_sequence(body, source: str, diagnostic: str) -> None:
    """Match an ordered block without treating layout or comments as evidence."""
    expected = [ast.dump(node) for node in ast.parse(source).body]
    actual = [ast.dump(node) for node in body]
    assert any(actual[i : i + len(expected)] == expected for i in range(len(actual))), diagnostic


def function_body(tree, name: str):
    matches = [
        node.body
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name
    ]
    assert len(matches) == 1, f"expected one governed function: {name}"
    return matches[0]


def binding_writes(body, names: set[str]) -> list[str]:
    writes = []
    for statement in body:
        for node in ast.walk(statement):
            if not isinstance(node, (ast.Name, ast.Subscript, ast.Attribute)) or not isinstance(
                node.ctx, (ast.Store, ast.Del)
            ):
                continue
            while isinstance(node, (ast.Subscript, ast.Attribute)):
                node = node.value
            if isinstance(node, ast.Name) and node.id in names:
                writes.append(node.id)
    return sorted(writes)


def check_solver_capability(tree, solver_call) -> None:
    """Keep the ordinary graph and allow only the scoped receipt-derived shared input."""
    kw = {item.arg: item.value for item in solver_call.keywords if item.arg}
    capability = kw.get("irrigation_capability")
    assert isinstance(capability, ast.Name) and capability.id == "solver_capability", (
        "hourly MPC must receive the governed solver capability"
    )
    body = function_body(tree, "orchestrate_irrigation_recommendation")
    solver_index = next(
        (i for i, statement in enumerate(body) if solver_call in ast.walk(statement)), None
    )
    assert solver_index is not None, "missing solver in the governed orchestrator"
    before_solver = body[:solver_index]
    binding = next(
        (
            statement
            for statement in before_solver
            if isinstance(statement, ast.Try)
            and "solver_capability" in binding_writes(statement.body, {"solver_capability"})
        ),
        None,
    )
    assert binding is not None, "the scoped graph must be resolved before solving"
    assert_sequence(
        [binding.body[0]],
        "capability = await _latest_capability_graph(conn, field_id=field_id, season_id=season_id)",
        "hourly MPC must read the current owner graph for this field and season",
    )
    assert_sequence(
        binding.body,
        """
if capability is None:
    return _blocked(field_id=field_id, reason="canonical_irrigation_capability_graph_missing")
shared_battery = shared_battery_graph_candidate(capability)
if (graph_blocker := irrigation_capability_graph_blocker(capability)) and not shared_battery:
    return _blocked(field_id=field_id, reason=graph_blocker)
solver_capability = capability
if shared_battery:
    if horizon_hours > 24:
        return _blocked(field_id=field_id, reason="shared_battery_horizon_exceeds_24_hours")
    solver_capability = await _read_shared_battery_mpc_constraints(
        conn, graph=capability, tenant_id=tenant_id, field_id=field_id, season_id=season_id
    )
    if solver_capability is None:
        return _blocked(field_id=field_id, reason="shared_battery_reservation_required")
""",
        "hourly MPC must preserve the eligible ordinary graph or require a scoped shared receipt",
    )
    assert binding_writes(before_solver, {"capability", "shared_battery", "solver_capability"}) == [
        "capability",
        "shared_battery",
        "solver_capability",
        "solver_capability",
    ], "hourly MPC must not rebind or modify the governed graph before solving"
    assert_sequence(
        before_solver[-1:],
        """
if (graph_blocker := irrigation_capability_graph_blocker(capability)) and not shared_battery:
    return _blocked(field_id=field_id, reason=graph_blocker)
""",
        "hourly MPC must recheck ordinary graph eligibility before solving",
    )

    receipt_body = function_body(tree, "_read_shared_battery_mpc_constraints")
    assert_sequence(
        receipt_body,
        """
if not shared_battery_graph_candidate(graph):
    return None
if any(
    graph.get(k) != v
    for k, v in (("tenant_id", tenant_id), ("field_id", field_id), ("season_id", season_id))
):
    return None
evidence = graph["evidence"]
battery = evidence["battery_energy_evidence"]
observation = battery.get("battery_observation") or {}
""",
        "shared MPC must verify the candidate and bind receipt identities to its graph scope",
    )
    read = receipt_body[-2]
    assert isinstance(read, ast.Try), (
        "shared MPC must read a current owner receipt before projection"
    )
    assert_sequence(
        read.body,
        """
reservation = await read_shared_battery_reservation(
    conn,
    tenant_id=tenant_id,
    project_id=graph["project_id"],
    field_id=field_id,
    season_id=season_id,
    energy_system_id=graph["energy_system_id"],
    battery_id=observation["battery_id"],
    energy_capability_digest=evidence["energy_capability_digest"],
    battery_observation_digest=battery["battery_observation_digest"],
)
""",
        "shared MPC must load the current owner receipt using the graph-bound identity",
    )
    assert (
        not read.orelse
        and not read.finalbody
        and read.handlers
        and all(
            len(handler.body) == 1
            and ast.dump(handler.body[0]) == ast.dump(ast.parse("return None").body[0])
            for handler in read.handlers
        )
    ), "shared MPC must refuse a failed owner read without fallback"
    assert_sequence(
        receipt_body[-1:],
        "return shared_battery_mpc_constraints(graph, reservation)",
        "shared MPC must derive constraints from the owner receipt, not raw graph power",
    )
    assert binding_writes(
        receipt_body, {"graph", "evidence", "battery", "observation", "reservation"}
    ) == ["battery", "evidence", "observation", "reservation"], (
        "shared MPC must not replace or modify its receipt or graph evidence"
    )


ROOT = Path(__file__).resolve().parents[2]
service = (ROOT / "services/sahool-platform/api/irrigation_runtime_orchestrator.py").read_text(
    encoding="utf-8"
)
router = (ROOT / "services/sahool-platform/api/routers/irrigation_mpc.py").read_text(
    encoding="utf-8"
)
required = [
    "resolve_canonical_water_state",
    "canonical_irrigation_capability_graphs",
    "irrigation_executability_gates",
    "solve_hourly_energy_aware_mpc",
    "hourly_irrigation_mpc_schedules",
    "recommendation_only",
    "execution_allowed",
    "server_owned_canonical_truth",
]
for token in required:
    assert token in service, token
assert "/api/v1/fields/{field_id}/irrigation/mpc/hourly-recommendation" in router
for forbidden in ("mqtt.publish", "modbus.write", "actuator dispatch", "dispatch_allowed = true"):
    assert forbidden not in service.lower(), forbidden

orch_tree = ast.parse(service)
solver_calls = [
    node
    for node in ast.walk(orch_tree)
    if isinstance(node, ast.Call)
    and (
        (isinstance(node.func, ast.Name) and node.func.id == "solve_hourly_energy_aware_mpc")
        or (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "solve_hourly_energy_aware_mpc"
        )
    )
]
assert len(solver_calls) == 1, "expected exactly one governed hourly MPC solver call"
check_solver_capability(orch_tree, solver_calls[0])

hourly = (ROOT / "services/sahool-platform/api/hourly_energy_aware_irrigation_mpc.py").read_text(
    encoding="utf-8"
)
hourly_tree = ast.parse(hourly)
capability_keys = set()
for node in ast.walk(hourly_tree):
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "irrigation_capability"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ):
        capability_keys.add(node.args[0].value)

assert "maximum_safe_depth_mm_event" in capability_keys
assert "maximum_daily_depth_mm" in capability_keys
assert "remaining_seasonal_volume_m3" in capability_keys
check_hourly_budgets(ROOT / "services/sahool-platform/api/hourly_energy_aware_irrigation_mpc.py")

runtime_test = (ROOT / "tests_v9/test_canonical_knowledge_to_hourly_mpc_runtime.py").read_text(
    encoding="utf-8"
)
assert "test_canonical_root_zone_limit_changes_actual_hourly_mpc_action" in runtime_test
assert "test_m3_fails_closed_when_engineering_event_limit_is_removed" in runtime_test

print("irrigation runtime orchestrator guard: PASS")
