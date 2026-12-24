"""ADR-0058 — what automatic irrigation's reservation decides without a database.

The behaviour against PostgreSQL (reserve, reuse, release, settle, isolation) is proven in
``test_automatic_irrigation_reservation_live_pg.py`` as the restricted role.
"""

from __future__ import annotations

import ast
import asyncio
import itertools
import sys
from pathlib import Path
from types import SimpleNamespace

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
