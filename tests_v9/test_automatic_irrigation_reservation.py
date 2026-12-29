"""ADR-0058 — what automatic irrigation's reservation decides without a database.

The behaviour against PostgreSQL (reserve, reuse, release, settle, isolation) is proven in
``test_automatic_irrigation_reservation_live_pg.py`` as the restricted role.
"""

from __future__ import annotations

import ast
import asyncio
import itertools
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi import HTTPException

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

from api import decision_service_client  # noqa: E402
from api import irrigation_automatic_reservation as mod  # noqa: E402

USER = SimpleNamespace(tenant_id="11111111-1111-4111-8111-111111111111", user_id="u1")
OPEN = {
    "device_id": "v1",
    "command": "open_valve",
    "payload": {"execution_plan_id": "p1", "duration_sec": 900},
}


def _request(command_payload, **over):
    return {
        "execution_plan_id": "p1",
        "target_type": "equipment",
        "operation_type": "irrigation",
        "command_payload": command_payload,
        "idempotency_key": "k",
        **over,
    }


@pytest.fixture
def owner(monkeypatch):
    """decision-service that answers, counts its calls, and proves nothing else was touched."""
    calls = SimpleNamespace(plan=0, execute=[], error=None)

    async def plan_state(plan_id, *, tenant_id=None):
        calls.plan += 1
        raise HTTPException(503, detail="decision-service unavailable")

    async def execute(authorization, payload, *, tenant_id=None, requested_by=None):
        calls.execute.append((authorization, payload, tenant_id, requested_by))
        if calls.error:
            raise calls.error
        return {"execution_request_id": "e1"}

    monkeypatch.setattr(decision_service_client, "get_execution_plan_state", plan_state)
    monkeypatch.setattr(decision_service_client, "create_execution_request", execute)
    return calls


def _run(request):
    return asyncio.run(mod.execute_dispatch_authorization("a1", request, user=USER))


@pytest.mark.parametrize("value", [None, "", "false", "0"])
def test_with_the_flag_off_an_open_is_the_owner_call_and_nothing_else(owner, monkeypatch, value):
    monkeypatch.delenv(mod.RESERVATION_FLAG, raising=False)
    if value is not None:
        monkeypatch.setenv(mod.RESERVATION_FLAG, value)
    request = _request(OPEN)
    assert _run(request) == {"execution_request_id": "e1"}
    assert owner.plan == 0
    assert owner.execute == [("a1", request, USER.tenant_id, "u1")]


def test_with_the_flag_on_an_unreadable_plan_stops_the_open_and_never_a_close(owner, monkeypatch):
    monkeypatch.setenv(mod.RESERVATION_FLAG, "true")
    with pytest.raises(HTTPException) as err:
        _run(_request(OPEN))
    assert (err.value.status_code, owner.execute) == (503, [])
    assert _run(_request(OPEN | {"command": "close_valve"})) == {"execution_request_id": "e1"}
    assert _run(_request({}, target_type="task", operation_type="inspection"))
    assert owner.plan == 1 and len(owner.execute) == 2


@pytest.mark.parametrize(
    ("status", "expected"), [(502, 503), (503, 503), (504, 503), (409, 409), (500, 500)]
)
def test_the_owner_error_reaches_the_caller_as_before(owner, monkeypatch, status, expected):
    monkeypatch.delenv(mod.RESERVATION_FLAG, raising=False)
    owner.error = HTTPException(status, detail="why")
    with pytest.raises(HTTPException) as err:
        _run(_request(OPEN))
    assert err.value.status_code == expected
    assert err.value.detail == (
        "decision-service execution unavailable" if expected == 503 else "why"
    )


def test_opening_is_judged_exactly_as_decision_service_judges_it():
    """The platform may not call a close what the owner, or the valve, would treat as an open."""
    source = (ROOT / "services/decision-service/persistence.py").read_text(encoding="utf-8")
    wanted = {"_opens_water", "_command_layers", "_layer_values", "_jsonish"}
    tree = ast.parse(source)
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    theirs: dict = {}
    exec("from typing import Any\nimport json\n" + ast.unparse(tree), theirs)  # noqa: S102
    words = [None, "", "open", "close", " OFF ", "stop_irrigation", "purge", 0, "closed"]
    for outer, outer_cmd, inner, inner_cmd in itertools.product(words, repeat=4):
        payload = {
            "command": outer,
            "cmd": outer_cmd,
            "payload": {"command": inner, "cmd": inner_cmd},
        }
        assert mod.may_open_water(payload) == theirs["_opens_water"](
            theirs["_command_layers"](payload)
        ), payload
    for payload in ({}, None, {"command": "close", "payload": "open"}):
        assert mod.may_open_water(payload) == theirs["_opens_water"](
            theirs["_command_layers"](payload)
        )


@pytest.mark.parametrize(
    ("constraints", "area", "expected"),
    [
        ({"max_irrigation_mm": 30}, 2, "600.000"),
        ({"max_irrigation_mm": 30, "max_amount_mm": 12.5}, "2.00", "250.000"),
        ({"max_amount_mm": 0.3333}, 0.01, "0.034"),  # rounded up, never below the approval
    ],
)
def test_the_volume_is_the_approved_depth_over_the_registered_area(constraints, area, expected):
    assert str(mod.planned_volume_m3(constraints, area)) == expected


@pytest.mark.parametrize("bad", [True, "30", 0, -1, float("nan"), float("inf")])
def test_an_unusable_limit_is_unproven_even_beside_a_good_one(bad):
    constraints = {"max_irrigation_mm": 30, "max_amount_mm": bad}
    with pytest.raises(mod.AutomaticReservationRefused, match="AQUIFER_PLANNED_VOLUME_UNPROVEN"):
        mod.planned_volume_m3(constraints, 2)


def test_only_the_two_states_that_prove_a_closed_valve_release_water():
    """A new delivery state must be classified by hand, not released by default."""
    migration = (ROOT / "migrations/v238_actuator_delivery_state.sql").read_text(encoding="utf-8")
    known = {
        "queued",
        "published",
        "device_acked",
        "device_rejected",
        "expired",
        "publish_failed",
        "simulated",
    }
    listed = migration.split("delivery_state IN (", 1)[1].split("))", 1)[0]
    assert {word.strip(" \n'") for word in listed.split(",")} == known
    assert set(mod._NEVER_RAN_DELIVERY_STATES) == {"simulated", "device_rejected"}


def test_the_execute_route_is_the_only_platform_caller_of_the_owners_execute():
    """A second caller would open a valve without the reservation."""
    callers = {
        path.name
        for path in (PLATFORM / "api").rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (isinstance(node, ast.ImportFrom) and node.module == "api.decision_service_client")
        and any(alias.name == "create_execution_request" for alias in node.names)
        or isinstance(node, ast.Attribute)
        and node.attr == "create_execution_request"
    }
    assert callers == {"irrigation_automatic_reservation.py"}


def test_the_flag_is_declared_off_wherever_the_platform_is_deployed():
    flag = mod.RESERVATION_FLAG
    compose = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    owners = {
        name: service["environment"][flag]
        for name, service in compose["services"].items()
        if isinstance(service.get("environment"), dict) and flag in service["environment"]
    }
    assert owners == {"sahool-platform": f"${{{flag}:-false}}"}
    assert f"\n{flag}=false\n" in (ROOT / ".env.example").read_text(encoding="utf-8")
    helm = yaml.safe_load((ROOT / "helm/sahool/values.yaml").read_text(encoding="utf-8"))
    assert helm["workloads"]["sahool-platform"]["env"][flag] == "false"


# ── ADR-0058 §10: the actuator's closed list of refusals that sent nothing ──────────────────
ACTUATOR = ROOT / "services" / "actuator-service"
#: Refusals a person has looked at and decided that they do not prove it: the water stays held.
#: ``existing_``: the command has a row of its own already, and that row says what became of it.
#: ``previous_dispatch`` just labels a receipt that reports the existing row.
NOT_A_PROOF = {
    "publish_outcome_unknown",
    "command_id_conflict",
    "existing_",
    "previous_dispatch",
    "prepublication_safety_unavailable",
    "publish_window_elapsed",
}
#: Water refusals use the stricter proof: this process secured a new queue row and did not publish.
WATER_PROOF_REASONS = {
    "automatic_well_reservation_required",
    "automatic_well_reservation_settled",
    "automatic_well_reservation_not_live",
    "automatic_well_reservation_not_for_this_opening",
    "automatic_well_reservation_source_changed",
    "automatic_well_reservation_outside_window",
    "water_source_binding_unresolved",
    "water_source_assignment_changes_in_horizon",
    "water_salinity_gate_blocked",
    "soil_salinity_review_required",
    "water_quality_evidence_required",
    "water_quality_sample_required",
    "automatic_run_evidence_changed",
    "automatic_run_not_in_force",
    "water_ledger_decision_not_current",
}
#: Values passed on from another place that is read here itself.
#: The unavailable sentinel pauses the request before any terminal receipt is written.
PASSED_ON = {
    "str(existing)",
    "queue.reason",
    "plan[0]",
    "refusal",
    "reason",
    "None",
    "blocker",
    "_WATER_UNAVAILABLE",
}


def _command_delivery():
    import importlib.util

    spec = importlib.util.spec_from_file_location("cd_reasons", ACTUATOR / "command_delivery.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their module up
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    return module


def _reason_heads(node) -> set[str]:
    if isinstance(node, ast.IfExp):
        return _reason_heads(node.body) | _reason_heads(node.orelse)
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return set().union(*(_reason_heads(value) for value in node.values))
    if isinstance(node, ast.JoinedStr):
        node = node.values[0]
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value.partition(":")[0]}
    text = ast.unparse(node)
    if text == "cd.OUTCOME_UNKNOWN":
        return {"publish_outcome_unknown"}
    assert text in PASSED_ON, f"a refusal reason this test cannot read: {text}"
    return set()


def _refusal_reasons(source: str) -> set[str]:
    """Every reason actuator-service can put in the ``failed`` receipt of a claimed command."""
    module = ast.parse(source)
    functions = {
        node.name: node
        for node in module.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    (water_reasons,) = [
        ast.literal_eval(node.value)
        for node in module.body
        if isinstance(node, ast.Assign)
        and [ast.unparse(target) for target in node.targets] == ["_WATER_REFUSAL_REASONS"]
    ]
    found: set[str] = set(water_reasons)
    # Inspect the values passed back by each phase of the broker-boundary checks.
    for node in ast.walk(functions["_recheck_dispatch_claim"]):
        if isinstance(node, ast.Return):
            assert isinstance(node.value, ast.Tuple)
            found |= _reason_heads(node.value.elts[0])
    for node in ast.walk(functions["_dispatch_governed_open"]):
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple):
            found |= _reason_heads(node.value.elts[2])
        elif isinstance(node, ast.Assign):
            target = ast.unparse(node.targets[0])
            if target == "blocker" and ast.unparse(node.value) != "await water_check()":
                found |= _reason_heads(node.value)
            elif target.startswith("(blocker,"):
                assert ast.unparse(node.value) == "await claim_recheck()"
    for returned in ast.walk(functions["_plan_dispatch_execution"]):
        if isinstance(returned, ast.Return):
            found |= _reason_heads(returned.value.elts[0]) - {"send"}
    for returned in ast.walk(functions["_existing_command_reason"]):
        if isinstance(returned, ast.Return):
            found |= _reason_heads(returned.value)
    for name in ("_device_dispatch_gate", "_validate_dispatch_device"):
        for node in ast.walk(functions[name]):
            if isinstance(node, ast.Tuple) and ast.unparse(node.elts[0]) == "False":
                found |= _reason_heads(node.elts[1])
    for name in ("_prepare_publication", "record_command_queued"):
        for node in ast.walk(functions[name]):
            called = isinstance(node, ast.Call) and ast.unparse(node.func)
            if called == "_ExistingCommand":
                found |= _reason_heads(node.args[0])
            elif called == "_Publication" and ast.unparse(node.args[1]) == "False":
                found |= _reason_heads(node.args[3])
            elif isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "refusal":
                found |= _reason_heads(node.value)
    for node in ast.walk(functions["_dispatch_items"]):
        if isinstance(node, ast.Assign):
            target = ast.unparse(node.targets[0])
            if target == "device_reason":
                found |= _reason_heads(node.value)
            elif target == "(device_ok, device_reason)":
                found |= _reason_heads(node.value.elts[1])
            elif target == "plan":
                held = node.value.body  # (reason,) if halted else _plan_dispatch_execution(...)
                assert ast.unparse(node.value.orelse).startswith("_plan_dispatch_execution(")
                found |= _reason_heads(held.elts[0])
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if key is not None and ast.unparse(key) == "'reason'":
                    found |= _reason_heads(value)
        elif isinstance(node, ast.keyword) and node.arg == "reason":
            found |= _reason_heads(node.value)
    return found


def test_every_refusal_reason_of_the_actuator_is_classified():
    """A new reason must be looked at before it can return water, or be named as no proof."""
    source = (ACTUATOR / "actuator_runtime.py").read_text(encoding="utf-8")
    proofs = _command_delivery().NOTHING_SENT_REASONS
    assert not proofs & (NOT_A_PROOF | WATER_PROOF_REASONS)
    assert not [r for r in proofs if r.startswith("existing_")]
    assert _refusal_reasons(source) == proofs | WATER_PROOF_REASONS | NOT_A_PROOF


#: What the owner's pre-open verdict is made of: who may refuse the water, and where.
PREOPEN_VERDICT = {
    "water_quality_action_blocker": "irrigation_runtime_orchestrator.py",
    "_salinity_blocker": "irrigation_runtime_orchestrator.py",
    "aquifer_allocation_blocker": "irrigation_source_binding.py",
    "source_assignment_transition_blocker": "irrigation_source_binding.py",
    "automatic_reservation_blocker": "irrigation_automatic_reservation.py",
    "soil_opening_blocker": "lab_store.py",
    "ledger_opening_blocker": "water_decision_bridge.py",
    "sealed_run_source": "irrigation_state_guard.py",
    "automatic_irrigation_preopen": "irrigation_runtime_orchestrator.py",
}
#: Turned into the reservation's own reasons before the verdict is given.
ASKED_INSIDE = {"AQUIFER_ALLOCATION_UNVERIFIED"}


def test_the_actuator_knows_every_reason_the_owner_refuses_an_opening_with():
    """A reason it does not know is no answer to it: the whole tenant's openings wait, and the
    refused one gets no receipt. Found by the review of the soil's own reason."""

    import importlib

    def function(name, file):
        tree = ast.parse((PLATFORM / "api" / file).read_text(encoding="utf-8"))
        return next(x for x in ast.walk(tree) if getattr(x, "name", None) == name)

    def texts(node, module):
        """The reasons an expression may give: its literals, and the constants it names."""
        if isinstance(node, ast.Constant):
            return {node.value} if isinstance(node.value, str) else set()
        if isinstance(node, ast.IfExp):
            return texts(node.body, module) | texts(node.orelse, module)
        if isinstance(node, ast.BoolOp):
            return set().union(*(texts(x, module) for x in node.values))
        named = ast.unparse(node)
        if isinstance(node, ast.Name | ast.Attribute) and named.split(".")[-1].isupper():
            value = module
            for part in named.split("."):
                value = getattr(value, part)
            return {value}
        return set()

    verdict = function(
        "automatic_irrigation_preopen", PREOPEN_VERDICT["automatic_irrigation_preopen"]
    )
    asked = {ast.unparse(x.func) for x in ast.walk(verdict) if isinstance(x, ast.Call)}
    assert {x for x in asked if x.endswith("_blocker")} <= set(PREOPEN_VERDICT)

    said = set()
    for name, file in PREOPEN_VERDICT.items():
        module = importlib.import_module(f"api.{file.removesuffix('.py')}")
        for node in ast.walk(function(name, file)):
            if isinstance(node, ast.Return) or (
                isinstance(node, ast.Assign)
                and ast.unparse(node.targets[0]) in {"blocker", "reason", "sealed"}
            ):
                said |= texts(node.value, module)
    assert said - ASKED_INSIDE == WATER_PROOF_REASONS


@pytest.mark.parametrize(
    ("old", "new", "seen"),
    [
        ('return False, "device_not_online"', 'return False, "battery_low"', "battery_low"),
        ('refusal = "superseded_by_close"', 'refusal = "held_for_wind"', "held_for_wind"),
        ('return ("invalid_command",)', 'return ("too_large",)', "too_large"),
        ('_ExistingCommand("device_already_open")', '_ExistingCommand("pump_off")', "pump_off"),
        ('False, "dispatch_field_unbound"', 'False, "no_crop"', "no_crop"),
        ('False, "command_queue_unavailable")', 'False, "disk_full")', "disk_full"),
        ('f"killswitch:{scoped_reason}"', 'f"frost:{scoped_reason}"', "frost"),
        ('f"refused_risk:{plan[1]}"', 'f"night:{plan[1]}"', "night"),
        ('return f"existing_{', 'return f"earlier_{', "earlier_"),
        (
            'device_reason = "previous_dispatch"',
            'device_reason = "recovered_dispatch"',
            "recovered_dispatch",
        ),
        (
            'blocker = "publish_window_elapsed"',
            'blocker = "wire_window_changed"',
            "wire_window_changed",
        ),
        (
            'return "superseded_by_close", None',
            'return "unconfirmed_close", None',
            "unconfirmed_close",
        ),
        (
            '"water_quality_sample_required",',
            '"water_quality_unclassified",',
            "water_quality_unclassified",
        ),
    ],
)
def test_the_classification_notices_a_new_reason(old, new, seen):
    source = (ACTUATOR / "actuator_runtime.py").read_text(encoding="utf-8")
    assert old in source
    assert seen in _refusal_reasons(source.replace(old, new))


def test_an_open_is_never_sent_so_late_that_its_water_may_be_back():
    """Two services, one bound: the claim precedes any receipt for it, and water returns only this
    long after the receipt."""
    from api.irrigation_automatic_reservation import _RECEIPT_SETTLED_SECONDS

    source = (ACTUATOR / "actuator_runtime.py").read_text(encoding="utf-8")
    [limit] = [
        ast.literal_eval(node.value)
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "OPEN_CLAIM_MAX_AGE_SEC"
    ]
    assert limit == 45
    assert limit + 15 <= _RECEIPT_SETTLED_SECONDS


def test_only_a_listed_reason_proves_that_nothing_was_sent():
    proves = _command_delivery().proves_nothing_sent
    assert proves({"device_validation": "device_not_online"})
    assert proves({"device_validation": "killswitch:pipe burst"})
    assert proves({"reason": "target_mismatch:a:b"})
    assert proves({"device_validation": "ok", "reason": "superseded_by_close"})
    assert not any(proves({"device_validation": reason}) for reason in WATER_PROOF_REASONS)
    for payload in (
        {},
        {"device_validation": "ok"},
        {"device_validation": "device_not_online", "reason": "publish_outcome_unknown"},
        {"device_validation": "previous_dispatch"},
        {"device_validation": "previous_dispatch", "reason": "existing_published"},
        {"reason": "command_id_conflict"},
        {"reason": "device_not_online_any_more"},
        {"reason": "something_new"},
        {"reason": 7},
    ):
        assert not proves(payload), payload


NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)


def _owner_state(state="failed", ends=None, authorization="auth-1", **receipt):
    said = {"status": "failed", "nothing_sent": True, "reason": "device_not_online", "age_s": 61.0}
    return {
        "dispatch_authorization_id": authorization,
        "planned_end": (ends or NOW + timedelta(hours=1)).isoformat(),
        "execution_request": {"state": state, "receipt": said | receipt} if state else None,
    }


@pytest.mark.parametrize(
    ("state", "proof"),
    [
        (_owner_state(), "command_refused_unsent:device_not_online"),
        (_owner_state(authorization="auth-2"), None),
        (_owner_state(age_s=59.0), None),
        (_owner_state(age_s=None), None),
        (_owner_state(nothing_sent=False), None),
        (_owner_state(nothing_sent="true"), None),
        (_owner_state(status="accepted"), None),
        (_owner_state("accepted"), None),
        (_owner_state("delivering", NOW - timedelta(hours=1)), None),
        (_owner_state("queued"), None),
        (_owner_state("queued", NOW - timedelta(seconds=59)), None),
        # An owner 60 s behind still takes the plan at this instant.
        (_owner_state("queued", NOW - timedelta(seconds=60)), None),
        (_owner_state("queued", NOW - timedelta(seconds=61)), "window_closed_before_dispatch"),
        (_owner_state(None), None),
        (
            _owner_state(None, NOW - timedelta(seconds=61)),
            "window_closed_without_execution_request",
        ),
        ({"dispatch_authorization_id": "auth-1", "planned_end": "2026-01-01T00:00:00Z"}, None),
        (_owner_state("queued") | {"planned_end": None}, None),
    ],
)
def test_what_the_owner_must_say_before_unsent_water_returns(state, proof):
    assert mod.proof_nothing_was_sent(state, authorization_id="auth-1", now=NOW) == proof


@pytest.mark.parametrize(
    ("row", "state", "over", "reason"),
    [
        ({"delivery_state": "published"}, None, False, None),
        ({"delivery_state": "published"}, None, True, "OPENING_NOT_ANSWERED:published"),
        ({"delivery_state": "expired"}, None, False, "OPENING_NOT_ANSWERED:expired"),
        ({"delivery_state": "device_acked"}, None, False, None),
        ({"delivery_state": "device_acked"}, None, True, "RUN_NOT_SETTLED"),
        ({}, _owner_state("delivering"), False, None),
        ({}, _owner_state("delivering"), True, "REQUEST_DELIVERING"),
        ({}, _owner_state(age_s=3.0), False, None),
        ({}, _owner_state(nothing_sent=False, reason="x"), False, "REFUSED_WITHOUT_PROOF:x"),
        ({}, {"execution_request": {"execution_request_id": "e"}}, True, "REQUEST_STATE_UNKNOWN"),
        ({}, "PLAN_STATE_UNAVAILABLE:503", False, None),
        ({}, "PLAN_STATE_UNAVAILABLE:503", True, "PLAN_STATE_UNAVAILABLE:503"),
    ],
)
def test_held_water_is_named_once_something_is_wrong(row, state, over, reason):
    held = {
        "delivery_state": None,
        "delivery_reason": None,
        "ack_deadline": NOW + timedelta(minutes=2),
        "ends_at": NOW + (timedelta(hours=-1) if over else timedelta(hours=1)),
    } | row
    assert mod.held_reason(held, state, now=NOW) == reason


def _approved_signed_plan(**over):
    return {
        "operation_type": "automatic_irrigation",
        "bound": True,
        "review_state": "approved",
        "authoritative": True,
        "tenant_id": USER.tenant_id,
        "field_id": "f-1",
        "season_id": "s-1",
        "planned_start": "2026-12-01T10:00:00+00:00",
        "planned_end": "2026-12-02T03:00:00+00:00",
        "constraints": {
            "schema_version": "automatic-irrigation-source/v1",
            "tenant_id": USER.tenant_id,
            "field_id": "f-1",
            "season_id": "s-1",
            "actuator_device_id": "v1",
            "irrigated_area_ha": 4,
            "valid_from": "2026-12-01T10:00:00Z",
            "valid_until": "2026-12-02T03:00:00Z",
            "target_volume_m3": 2560,
            "planned_volume_m3": 2559.3333333333335,
        },
        **over,
    }


def _amount(plan, **kwargs):
    return mod.signed_reservation_volume(plan, tenant_id=USER.tenant_id, target_id="v1", **kwargs)


def test_sealed_plan_holds_the_gross_target_and_keeps_the_device_rounding_margin():
    amount = _amount(_approved_signed_plan(), area_ha="4.00")
    assert amount == 2560
    assert (
        _amount({"operation_type": "irrigation", "constraints": {"max_amount_mm": 8}}, area_ha=4)
        is None
    )


@pytest.mark.parametrize("volume", ["target_volume_m3", "planned_volume_m3"])
def test_an_ordinary_plan_that_also_names_a_volume_is_refused(volume):
    plan = {"operation_type": "irrigation", "constraints": {"max_amount_mm": 8, volume: 320}}
    with pytest.raises(mod.AutomaticReservationRefused, match="MIXED_PLAN_CONTRACTS"):
        _amount(plan, area_ha=4)


@pytest.mark.parametrize(
    "over",
    [
        {"bound": False},
        {"review_state": "rejected"},
        {"authoritative": False},
        {"tenant_id": "other"},
        {"field_id": "neighbour"},
        {"season_id": "s-2"},
        {"planned_end": "2026-12-03T03:00:00Z"},
        {"planned_start": "2026-01-01T03:00:00Z"},
        {"operation_type": "irrigation"},
        {"target_zone_ids": ["f-1"]},
    ],
)
def test_sealed_plan_must_still_belong_to_this_approval_and_scope(over):
    with pytest.raises(mod.AutomaticReservationRefused):
        _amount(_approved_signed_plan(**over), area_ha=4)


@pytest.mark.parametrize(
    "over",
    [
        {"schema_version": "future"},
        {"max_amount_mm": 1},
        {"max_irrigation_mm": None},
        {"tenant_id": "other"},
        {"field_id": "neighbour"},
        {"season_id": None},
        {"actuator_device_id": "v2"},
        {"irrigated_area_ha": True},
        {"irrigated_area_ha": 3.99},
        {"target_volume_m3": 0},
        {"target_volume_m3": None},
        {"planned_volume_m3": "4"},
        {"target_volume_m3": float("inf")},
        {"target_volume_m3": float("nan")},
        {"target_volume_m3": 1e25},
        {"planned_volume_m3": False},
        {"planned_volume_m3": 2561},
    ],
)
def test_mixed_or_malformed_signed_amounts_never_fall_back_to_depth(over):
    plan = _approved_signed_plan()
    plan["constraints"].update(over)
    with pytest.raises(mod.AutomaticReservationRefused):
        _amount(plan, area_ha=4)


# ── a sealed run of several openings (ADR-0060) ─────────────────────────────────────────────
RUN_AT = datetime(2026, 12, 25, 6, tzinfo=UTC)


def _booked(opening, m3, minutes, **over):
    row = {
        "opening": opening,
        "booked": m3 is not None,
        "m3": None if m3 is None else Decimal(m3),
        "quality": "measured_meter",
        "started": RUN_AT + timedelta(minutes=minutes),
        "ended": RUN_AT + timedelta(minutes=minutes + 10),
        "later_m3": None,
        "later_quality": None,
        "later_refused": None,
    }
    return row | over


def _sent(opening, state, **over):
    row = {"opening": opening, "delivery_state": state, "delivery_reason": None, "never_ran": False}
    return row | {"ack_deadline": RUN_AT} | over


def test_a_run_used_the_sum_of_its_openings_and_is_only_as_good_as_the_weakest():
    rows = [_booked("1", "40.1", 0), _booked("2", "35.2", 30, quality="derived_flow_time")]
    for order in (rows, rows[::-1]):
        measured, quality, late = mod._run_measured(order)
        assert (measured["status"], measured["applied_volume_m3"]) == ("reconciled", "75.3")
        assert measured["truth"]["actual_start_at"] == RUN_AT
        assert measured["truth"]["actual_end_at"] == RUN_AT + timedelta(minutes=40)
        assert (quality, late) == ("derived_flow_time", None)


@pytest.mark.parametrize(
    "rows,at_least", [([], None), ([_booked("1", "40", 0), _booked("2", None, 30)], "40")]
)
def test_a_run_with_an_opening_nobody_measured_has_no_sum(rows, at_least):
    """What its other openings used is known all the same: the run used at least that."""
    measured, quality, late = mod._run_measured(rows)
    assert (measured["status"], quality) == ("unmeasured", None)
    assert (late and (late["later_volume_m3"], late["at_least"])) == (at_least and (at_least, True))


def test_a_larger_later_figure_counts_while_another_opening_is_unmeasured():
    raised = {"later_m3": Decimal("60"), "later_quality": "measured_meter", "later_refused": "[]"}
    _, _, late = mod._run_measured([_booked("1", "40", 0, **raised), _booked("2", None, 30)])
    assert (late["later_volume_m3"], late["at_least"]) == ("60", True)


def test_a_later_figure_of_one_opening_is_added_to_the_others():
    corrected = {
        "later_m3": Decimal("60"),
        "later_quality": "derived_flow_time",
        "later_refused": '["LATE_B"]',
    }
    rows = [_booked("1", "40", 0), _booked("2", "35", 30, **corrected)]
    measured, _quality, late = mod._run_measured(rows)
    assert measured["applied_volume_m3"] == "75", "what was settled is not rewritten"
    assert late == {
        "later_volume_m3": "100",
        "later_quality": "derived_flow_time",
        "later_refused": ["LATE_B"],
    }


@pytest.mark.parametrize(
    ("commands", "booked", "said"),
    [
        ([_sent("1", "device_acked")], [_booked("1", "40", 0)], "booked"),
        ([_sent("1", "device_acked")], [_booked("1", None, 0)], "OPENING_NOT_MEASURED"),
        ([], [_booked("1", None, 0)], "OPENING_NOT_MEASURED"),
        ([_sent("1", "device_rejected", never_ran=True)], [], "never_opened"),
        # an answer may still come until the deadline, and not after it
        ([_sent("1", "published")], [], "OPENING_WAITS_FOR_THE_DEVICE"),
        (
            [_sent("1", "published", ack_deadline=RUN_AT - timedelta(seconds=1))],
            [],
            "OPENING_NOT_ANSWERED:published",
        ),
        ([_sent("1", "expired", delivery_reason="late")], [], "OPENING_NOT_ANSWERED:expired:late"),
        # one refused attempt says nothing about another one that was sent
        (
            [_sent("1", "publish_failed", never_ran=True), _sent("1", "device_acked")],
            [],
            "OPENING_NOT_MEASURED",
        ),
    ],
)
def test_what_the_records_say_of_one_opening(commands, booked, said):
    for over in (True, False):
        found = mod.run_openings([{"run_opening": 1}], commands, booked, over=over, now=RUN_AT)
        assert found == {"1": said}


def test_a_waiting_request_can_still_open_until_the_run_is_over():
    waiting = [{"run_opening": 2, "state": "queued"}]
    assert mod.run_openings(waiting, [], [], over=False, now=RUN_AT) == {"2": "REQUEST_QUEUED"}
    assert mod.run_openings(waiting, [], [], over=True, now=RUN_AT) == {"2": "never_opened"}


def test_a_command_without_its_number_is_an_opening_of_its_own():
    """Never counted as one of the others: its water is unknown."""
    found = mod.run_openings(
        [{"run_opening": 1}],
        [_sent("1", "device_acked"), _sent("?", "device_acked")],
        [_booked("1", "40", 0)],
        over=True,
        now=RUN_AT,
    )
    assert found == {"1": "booked", "?": "OPENING_NOT_MEASURED"}


# ── ADR-0058 §12: what a person may state about held water ─────────────────────────────────
@pytest.mark.parametrize(
    "said,fine",
    [
        ({"opened": False}, True),
        ({"opened": True, "used_m3": 0, "basis": "meter"}, True),
        ({"opened": True, "used_m3": 60.5, "basis": "estimate"}, True),
        ({"opened": False, "used_m3": 60, "basis": "meter"}, False),
        ({"opened": True}, False),
        ({"opened": True, "used_m3": 60}, False),
        ({"opened": True, "used_m3": -1, "basis": "meter"}, False),
        ({"opened": True, "used_m3": float("nan"), "basis": "meter"}, False),
        ({"opened": False, "valve_checked_closed": False}, False),
        ({"opened": False, "note": "          "}, False),
        ({"opened": False, "note": "dry and shut\x00"}, False),
        ({"opened": False, "stated_by": "somebody else"}, False),
        ({"opened": "no"}, False),
        ({"opened": False, "valve_checked_closed": 1}, False),
        ({"opened": False, "execution_plan_id": "p\x00"}, False),
    ],
)
def test_a_statement_says_what_was_found_and_nothing_that_contradicts_it(said, fine):
    from api.irrigation_models import ReconcileIrrigationRunRequest
    from pydantic import ValidationError

    base = {"execution_plan_id": "p", "valve_checked_closed": True, "note": "walked to the valve"}
    try:
        ReconcileIrrigationRunRequest(held_water={**base, **said})
    except ValidationError:
        assert not fine
    else:
        assert fine


def test_the_reconcile_route_takes_a_run_or_a_statement_and_never_both():
    from api.irrigation_models import ReconcileIrrigationRunRequest
    from pydantic import ValidationError

    said = {"execution_plan_id": "p", "valve_checked_closed": True, "opened": False}
    said["note"] = "walked to the valve"
    ReconcileIrrigationRunRequest(run_id="0" * 36)
    for body in ({}, {"run_id": "0" * 36, "held_water": said}):
        with pytest.raises(ValidationError):
            ReconcileIrrigationRunRequest(**body)


async def test_the_reconcile_route_hands_a_statement_to_the_settlement(monkeypatch):
    from api.irrigation_models import ReconcileIrrigationRunRequest
    from api.routers import irrigation_mpc

    async def settle(user, said):
        return {"user": user, "plan": said.execution_plan_id}

    monkeypatch.setattr(mod, "settle_by_statement", settle)
    said = {"execution_plan_id": "p-7", "valve_checked_closed": True, "opened": False}
    request = ReconcileIrrigationRunRequest(held_water={**said, "note": "walked to the valve"})
    answer = await irrigation_mpc.reconcile_irrigation_execution(request, user="u")
    assert answer == {"user": "u", "plan": "p-7"}


@pytest.mark.parametrize(
    "measured,quality",
    [
        ({"status": "blocked", "applied_volume_m3": "90"}, "measured_meter"),
        ({"status": "reconciled", "applied_volume_m3": "90"}, "estimated_nominal"),
        ({"status": "unmeasured"}, "measured_meter"),
    ],
)
async def test_a_figure_the_record_does_not_accept_is_no_later_evidence(measured, quality):
    # It is refused before the reservation's log is read: there is no connection to read it with.
    outcome = {"aquifer_reservation_id": "0" * 32}
    assert await mod._measured_after_a_statement(None, "t", outcome, measured, quality) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("zones", [["zone-1"], ["f1", "zone-1"], ["zone-1", "f1"]])
async def test_partial_zone_never_borrows_the_parent_field_area(zones):
    conn = AsyncMock()
    with pytest.raises(mod.AutomaticReservationRefused, match="target_zone_mismatch"):
        await mod._hold_water(
            conn,
            tenant_id=USER.tenant_id,
            dispatch_authorization_id="a1",
            request=_request(OPEN),
            plan={"execution_plan_id": "p1", "field_id": "f1", "target_zone_ids": zones},
            now=datetime(2026, 1, 1, tzinfo=UTC),
        )
    assert not [c for c in conn.mock_calls if "INSERT" in str(c)], "a refused zone holds no water"


@pytest.mark.parametrize(
    "task, applies",
    [
        ({"command": "close_valve"}, False),
        ({"command": "stop_irrigation", "duration_sec": 0}, False),
        ({"payload": {"command": "stop"}}, False),
        ({}, True),  # it tells of its plan, which is to irrigate
        ({"command": "open_valve"}, True),
        ({"command": "close_valve", "payload": {"command": "open_valve"}}, True),
        ({"command": "close_valve", "notes": "then open the east one"}, True),
        ({"command": "close_valve", "amount_mm": 20}, True),
    ],
)
def test_a_task_that_only_says_stop_is_no_opening(task, applies):
    request = {"target_type": "task", "operation_type": "irrigation", "command_payload": task}
    assert mod.reservation_applies(request) is applies


@pytest.mark.parametrize(
    ("payload", "zones", "reserve"),
    [
        ({"zone_id": "المنطقة الشمالية"}, ["المنطقة الشمالية"], False),
        ({"payload": {"field_id": " North block "}}, ["North block"], False),
        ({"zone_id": "North block"}, ["South block"], True),
        ({"zone_id": "North block"}, [], True),
        ({"zone_id": "North block", "field_id": "unknown"}, ["North block"], True),
        ({"zone_id": {"action": "open"}}, ["{'action': 'open'}"], True),
        ({"zone_id": "North block", "payload": {"action": "open"}}, ["North block"], True),
        ({"zone_id": "North block", "amount_mm": 1}, ["North block"], True),
        ({"zone_id": "North block", "notes": "open afterwards"}, ["North block"], True),
    ],
)
def test_only_the_owners_plan_can_identify_a_multiword_stop(payload, zones, reserve):
    """Treat the full zone name as a place only when the owner supplied it for this plan."""
    request = _request({"command": "close_valve", **payload}, target_type="task", decision_id="d1")
    assert mod.reservation_applies(request)
    assert mod.reservation_applies(request, plan_zones=zones) is reserve


@pytest.mark.parametrize(
    ("changed", "refusal"),
    [
        ({}, None),
        ({"dispatch_authorization_id": "another"}, "execution_plan_id_mismatch"),
        ({"decision_id": "another"}, "decision_id_mismatch"),
    ],
)
async def test_a_stop_needs_no_water_but_names_its_own_plan(monkeypatch, changed, refusal):
    """The zones that let a stop pass are those of the plan it belongs to, not of any plan."""
    plan = {
        "field_id": "f1",
        "constraints": {},
        "decided_at": "2026-01-01T00:00:00Z",
        "decision_id": "d1",
        "dispatch_authorization_id": "a1",
        "execution_request": None,
        "target_zone_ids": ["North block"],
    }
    state = AsyncMock(return_value=plan | changed)
    monkeypatch.setattr(decision_service_client, "get_execution_plan_state", state)
    stop = {"command": "close_valve", "zone_id": "North block"}
    request = _request(stop, target_type="task", decision_id="d1")
    held = mod._reserve_for_execute("a1", request, user=USER)
    if refusal is None:
        assert await held == []
    else:
        with pytest.raises(mod.AutomaticReservationRefused, match=refusal):
            await held
