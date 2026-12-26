"""Owner plan readback must precede the manual-irrigation source write.

Execute the real projection, BFF handler and quantity parser without booting unrelated
services. The owner transport and tenant connection are synthetic; no PostgreSQL claim.
"""

from __future__ import annotations

import ast
import asyncio
import json
import math
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
OWNER = "services/decision-service/persistence.py"
BFF = "services/sahool-platform/api/routers/decision_review.py"
WORKSPACE = "services/sahool-platform/api/irrigation_engineering_workspace.py"
TENANT = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
ACTOR = "planner-original"
USER = SimpleNamespace(tenant_id=TENANT, user_id="planner-retry")


def _load(path, names, namespace):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    nodes = [
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names
    ]
    assert {n.name for n in nodes} == set(names)
    for node in nodes:
        node.decorator_list = []
    future = ast.parse("from __future__ import annotations").body[0]
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    exec(compile(module, path, "exec"), namespace)
    return namespace


def _request():
    req = SimpleNamespace(
        review_id="review-1",
        candidate_lineage_id="lineage-1",
        operation_type=" Manual_Irrigation ",
        planned_start="2026-12-12T10:00:00+03:00",
        planned_end="2026-12-12T11:00:00+03:00",
        constraints={
            "field_id": "pivot-a",
            "season_id": "wheat-1",
            "system_id": "sys-a",
            "target_depth_mm": 5,
            "target_volume_m3": 2500,
            "water_truth_digest": "b" * 64,
        },
        safety_conditions={"requires_operator": True},
        weather_window_reference=None,
    )
    req.model_dump = lambda: {k: v for k, v in vars(req).items() if k != "model_dump"}
    return req


def _row(req, **changes):
    return {
        "tenant_id": TENANT,
        "execution_plan_id": "plan-a",
        "decision_id": "dec-1",
        "review_id": req.review_id,
        "candidate_lineage_id": req.candidate_lineage_id,
        "status": "planned",
        "created_by": ACTOR,
        "created_at": "2026-12-12T06:00:00Z",
        "request_hash": "a" * 64,
        "decision_value_digest": "c" * 64,
        "operation_type": "manual_irrigation",
        "planned_start": datetime.fromisoformat("2026-12-12T07:00:00+00:00"),
        "planned_end": datetime.fromisoformat("2026-12-12T08:00:00+00:00"),
        "constraints": json.dumps(req.constraints),
        "safety_conditions": json.dumps(req.safety_conditions),
        "weather_window_reference": None,
    } | changes


def _owner(row):
    ns = _load(OWNER, ["_authoritative_execution_plan", "_iso", "_jsonish"], {"json": json})
    return ns["_authoritative_execution_plan"](row, replay=True)


def _proof(req):
    # Independent wire fixture: negative controls must not depend on the new owner projection.
    return {
        "tenant_id": TENANT,
        "authoritative": True,
        "persisted": True,
        "replay": True,
        "execution_plan_id": "plan-a",
        "decision_id": "dec-1",
        "review_id": req.review_id,
        "candidate_lineage_id": req.candidate_lineage_id,
        "plan_state": "planned",
        "created_by": ACTOR,
        "created_at": "2026-12-12T06:00:00Z",
        "plan_digest": "a" * 64,
        "manual_plan_source": {
            "operation_type": "manual_irrigation",
            "planned_start": "2026-12-12T07:00:00+00:00",
            "planned_end": "2026-12-12T08:00:00+00:00",
            "constraints": dict(req.constraints),
            "safety_conditions": dict(req.safety_conditions),
            "weather_window_reference": None,
        },
    }


async def _asks_nothing(req, *, unless=False):
    return None


def _handler(monkeypatch, response, *, connection=None):
    remote = ModuleType("api.decision_service_client")
    remote.create_execution_plan = AsyncMock(return_value=response)
    monkeypatch.setitem(sys.modules, "api.decision_service_client", remote)
    conn = (
        connection
        if connection is not None
        else SimpleNamespace(execute=AsyncMock(return_value="INSERT 0 1"), fetchval=AsyncMock())
    )
    entered = []

    @asynccontextmanager
    async def tenant_connection(user):
        assert user.tenant_id == TENANT
        entered.append(user.tenant_id)
        yield conn

    ns = _load(
        WORKSPACE,
        [
            "missing_manual_plan_constraints",
            "manual_plan_window_and_quantities",
            "manual_source_args",
        ],
        {"datetime": datetime, "math": math},
    )
    ns.update(
        {
            "Depends": lambda value: value,
            "require_permission": lambda value: value,
            "Permission": SimpleNamespace(DECISION_APPROVE="decision:approve"),
            "HTTPException": HTTPException,
            "_ENGINE_DOWN_CODES": {502, 503, 504},
            "tenant_connection": tenant_connection,
            "json": json,
            # The loaded function alone is under test; its own tests are in the platform suite.
            "refuse_unbound_advice": _asks_nothing,
            "asks_only_to_close": lambda req: False,
        }
    )
    from api import farm_scope  # the real one: its switch is off, so it asks nothing

    ns["farm_scope"] = farm_scope
    handler = _load(BFF, ["create_decision_execution_plan"], ns)["create_decision_execution_plan"]
    return handler, conn, entered, remote.create_execution_plan


def test_owner_projects_stored_manual_plan_from_jsonb_and_timestamps():
    req = _request()
    projected = _owner(_row(req))
    expected = _proof(req)
    assert projected["tenant_id"] == TENANT
    assert projected["manual_plan_source"] == expected["manual_plan_source"]
    assert projected["created_by"] == ACTOR
    assert projected["replay"] is True


def test_nonmanual_owner_does_not_expose_a_manual_source():
    assert "manual_plan_source" not in _owner(_row(_request(), operation_type="inspection"))


@pytest.mark.parametrize(
    "case",
    [
        "missing_readback",
        "missing_tenant",
        "foreign_tenant",
        "wrong_operation",
        "wrong_field",
        "wrong_window",
        "bad_window",
        "unparseable_window",
        "wrong_safety",
        "missing_weather",
        "wrong_weather",
        "wrong_actor_new",
    ],
)
def test_owner_mismatch_never_opens_manual_source_transaction(monkeypatch, case):
    req = _request()
    proof = _proof(req)
    source = proof["manual_plan_source"]
    if case == "missing_readback":
        del proof["manual_plan_source"]
    elif case == "missing_tenant":
        del proof["tenant_id"]
    elif case == "foreign_tenant":
        proof["tenant_id"] = OTHER
    elif case == "wrong_operation":
        source["operation_type"] = "inspection"
    elif case == "wrong_field":
        source["constraints"]["field_id"] = "pivot-b"
    elif case == "wrong_window":
        source["planned_end"] = "2026-12-12T09:00:00+00:00"
    elif case == "bad_window":
        source["planned_start"] = None
    elif case == "unparseable_window":
        source["planned_start"] = "not-a-timestamp"
    elif case == "wrong_safety":
        source["safety_conditions"] = {"requires_operator": False}
    elif case == "missing_weather":
        del source["weather_window_reference"]
    elif case == "wrong_weather":
        source["weather_window_reference"] = {"id": "wrong"}
    elif case == "wrong_actor_new":
        proof["replay"] = False
    handler, conn, entered, _ = _handler(monkeypatch, proof)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(handler("dec-1", req, USER))
    assert exc.value.status_code == 503
    # Each refusal keeps its exact detail (fix 4 moved this check out of the router).
    assert exc.value.detail == {
        "wrong_window": "authoritative manual plan window mismatch",
        "unparseable_window": "invalid authoritative manual plan window",
    }.get(case, "authoritative manual plan readback mismatch")
    assert entered == []
    conn.execute.assert_not_awaited()


def test_matching_owner_receipt_copies_persisted_actor_and_window_on_replay(monkeypatch):
    req = _request()
    proof = _proof(req)
    handler, conn, entered, remote = _handler(monkeypatch, proof)
    result = asyncio.run(handler("dec-1", req, USER))
    assert result["execution_plan_id"] == "plan-a" and result["replay"] is True
    assert entered == [TENANT]
    remote.assert_awaited_once()
    args = conn.execute.await_args.args
    assert "INSERT INTO irrigation_manual_execution_sources" in args[0]
    assert args[1:4] == (TENANT, "plan-a", "dec-1")
    assert args[9:11] == (5, 2500)
    assert args[12].isoformat() == proof["manual_plan_source"]["planned_start"]
    assert args[13].isoformat() == proof["manual_plan_source"]["planned_end"]
    assert json.loads(args[16]) == {
        k: proof["manual_plan_source"][k]
        for k in ("constraints", "safety_conditions", "weather_window_reference")
    }
    assert args[17] == ACTOR


def test_nonmanual_plan_keeps_existing_nonwriting_behavior(monkeypatch):
    req = _request()
    req.operation_type = "inspection"
    proof = _proof(req)
    del proof["manual_plan_source"]
    handler, conn, entered, _ = _handler(monkeypatch, proof)
    assert asyncio.run(handler("dec-1", req, USER))["state"] == "planned"
    assert entered == []
    conn.execute.assert_not_awaited()


def test_owner_projection_flows_through_bff_without_rewriting_original_actor(monkeypatch):
    req = _request()
    req.planned_start = "2026-12-12T07:00:00+00:00"
    req.planned_end = "2026-12-12T08:00:00+00:00"
    handler, conn, entered, _ = _handler(monkeypatch, _owner(_row(req)))
    result = asyncio.run(handler("dec-1", req, USER))
    assert result["replay"] is True
    assert entered == [TENANT]
    assert conn.execute.await_args.args[17] == ACTOR


def test_fresh_plan_with_matching_actor_is_accepted(monkeypatch):
    req = _request()
    proof = _proof(req) | {"replay": False, "created_by": USER.user_id}
    handler, conn, entered, _ = _handler(monkeypatch, proof)
    result = asyncio.run(handler("dec-1", req, USER))
    assert result["replay"] is False
    assert entered == [TENANT]
    assert conn.execute.await_args.args[17] == USER.user_id


@pytest.mark.parametrize("matched", [True, False, None])
def test_existing_manual_source_requires_owner_readback(monkeypatch, matched):
    req = _request()
    handler, conn, entered, _ = _handler(monkeypatch, _proof(req))
    conn.execute.return_value = "INSERT 0 0"
    conn.fetchval.return_value = matched
    if matched is True:
        assert asyncio.run(handler("dec-1", req, USER))["execution_plan_id"] == "plan-a"
    else:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(handler("dec-1", req, USER))
        assert exc.value.status_code == 409
    assert entered == [TENANT]
    conn.execute.assert_awaited_once()
    conn.fetchval.assert_awaited_once()
    sql, *args = conn.fetchval.await_args.args
    assert "IS NOT DISTINCT FROM" in sql
    assert "tenant_id=$1::uuid" in sql and "execution_plan_id=$2::text" in sql
    assert tuple(args) == conn.execute.await_args.args[1:]
    assert "UPDATE" not in sql and "DELETE" not in sql


def test_new_manual_source_needs_no_conflict_readback(monkeypatch):
    req = _request()
    handler, conn, _, _ = _handler(monkeypatch, _proof(req))
    assert asyncio.run(handler("dec-1", req, USER))["execution_plan_id"] == "plan-a"
    conn.fetchval.assert_not_awaited()
