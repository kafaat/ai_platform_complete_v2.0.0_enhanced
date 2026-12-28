"""Exercise the actual create handler against synthetic unique-index semantics.

This unit witness is not a PostgreSQL/RLS or concurrent transaction certification.
"""

from __future__ import annotations

import ast
import asyncio
import sqlite3
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "services/sahool-platform/api/routers/irrigation_engineering.py"
TENANT = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


class Store:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute(
            """CREATE TABLE executions (
                execution_id TEXT PRIMARY KEY, tenant_id TEXT, execution_plan_id TEXT,
                decision_id TEXT, plan_digest TEXT, execution_mode TEXT, idempotency_key TEXT,
                UNIQUE (tenant_id, execution_plan_id), UNIQUE (tenant_id, idempotency_key))"""
        )
        self.inserts = 0
        self.locked = None
        self.asked = []  # the plans whose advice was looked at

    @asynccontextmanager
    async def transaction(self):
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        finally:
            self.locked = None

    async def fetchrow(self, sql, *args):
        if "FROM irrigation_manual_execution_sources" in sql:
            assert "FOR UPDATE" in sql
            tenant, plan = args
            if plan not in {"plan-a", "plan-b"}:
                return None
            self.locked = (tenant, plan)
            return {
                "field_id": "pivot-a",
                "season_id": "wheat-1",
                "system_id": "sys-a",
                "execution_plan_id": plan,
                "plan_digest": f"digest-{plan}",
                "decision_id": f"decision-{plan}",
                "water_truth_digest": "truth",
                "target_depth_mm": 5,
                "target_volume_m3": 2500,
                "nominal_flow_m3_h": 90,
                "valid_from": datetime.now(UTC) - timedelta(hours=1),
                "valid_until": datetime.now(UTC) + timedelta(hours=1),
            }
        assert "INSERT INTO irrigation_manual_executions" in sql
        assert self.locked == (args[1], args[8])
        self.inserts += 1
        self.db.execute(
            """INSERT INTO executions VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (tenant_id, idempotency_key) DO NOTHING""",
            (args[0], args[1], args[8], args[7], args[9], args[11], args[17]),
        )
        changed = self.db.execute("SELECT changes()").fetchone()[0]
        row = dict(
            self.db.execute(
                "SELECT * FROM executions WHERE tenant_id=? AND idempotency_key=?",
                (args[1], args[17]),
            ).fetchone()
        )
        return row | {"state": "recommended", "idempotent_replay": not changed}

    async def fetchval(self, sql, *args):
        assert "FROM irrigation_manual_executions" in sql
        assert "tenant_id=$1::uuid" in sql and "execution_plan_id=$2" in sql
        assert "idempotency_key <> $3" in sql
        assert self.locked == args[:2]
        return bool(
            self.db.execute(
                """SELECT EXISTS (SELECT 1 FROM executions WHERE tenant_id=?
               AND execution_plan_id=? AND idempotency_key <> ?)""",
                args,
            ).fetchone()[0]
        )


@pytest.fixture
def handler():
    from api.farm_scope import (
        refuse_ungranted_field,  # the real one: off, it asks nothing
    )
    from api.irrigation_manual_execution import ManualExecutionState

    store = Store()

    @asynccontextmanager
    async def tenant_connection(user):
        yield store

    async def live_plan_recheck(row, tenant, *, conn, target):
        assert (conn, target) == (store, ManualExecutionState.RECOMMENDED)
        store.asked.append((tenant, row["execution_plan_id"]))

    tree = ast.parse(PATH.read_text(encoding="utf-8"))
    node = next(
        n
        for n in tree.body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "create_manual_execution"
    )
    node.decorator_list = []
    future = ast.parse("from __future__ import annotations").body[0]
    module = ast.fix_missing_locations(ast.Module(body=[future, node], type_ignores=[]))
    namespace = {
        "uuid": uuid,
        "datetime": datetime,
        "UTC": UTC,
        "HTTPException": HTTPException,
        "tenant_connection": tenant_connection,
        "refuse_ungranted_field": refuse_ungranted_field,
        "ManualExecutionState": ManualExecutionState,
        "_live_plan_recheck": live_plan_recheck,
        "Depends": lambda value: value,
        "require_permission": lambda value: value,
        "Permission": SimpleNamespace(IRRIGATION_MANAGE="irrigation:manage"),
    }
    exec(compile(module, str(PATH), "exec"), namespace)

    def call(plan="plan-a", key="key-a", mode="manual_estimated", tenant=TENANT):
        return asyncio.run(
            namespace["create_manual_execution"](
                SimpleNamespace(execution_plan_id=plan, idempotency_key=key, mode=mode),
                SimpleNamespace(tenant_id=tenant, user_id="operator"),
            )
        )

    try:
        yield call, store
    finally:
        store.db.close()


def test_exact_replay_returns_same_execution(handler):
    call, store = handler
    first, replay = call(), call()
    assert first["idempotent"] is False and replay["idempotent"] is True
    assert first["execution_id"] == replay["execution_id"]
    assert store.asked == [(TENANT, "plan-a")]  # a replay makes nothing, so nothing is asked
    assert store.db.execute("SELECT count(*) FROM executions").fetchone()[0] == 1


def test_second_key_for_one_owner_plan_is_explicit_conflict(handler):
    call, store = handler
    call()
    with pytest.raises(HTTPException) as exc:
        call(key="key-b")
    assert (exc.value.status_code, exc.value.detail) == (409, "MANUAL_EXECUTION_PLAN_ALREADY_USED")
    assert store.inserts == 1


def test_replay_cannot_switch_execution_mode(handler):
    call, store = handler
    call()
    with pytest.raises(HTTPException) as exc:
        call(mode="manual_measured")
    assert (exc.value.status_code, exc.value.detail) == (409, "IDEMPOTENCY_KEY_MODE_MISMATCH")
    assert (
        store.db.execute("SELECT execution_mode FROM executions").fetchone()[0]
        == "manual_estimated"
    )


def test_key_cannot_alias_another_plan(handler):
    call, _ = handler
    call()
    with pytest.raises(HTTPException) as exc:
        call(plan="plan-b")
    assert (exc.value.status_code, exc.value.detail) == (409, "IDEMPOTENCY_KEY_SOURCE_MISMATCH")


def test_distinct_plans_and_tenants_keep_independent_identity(handler):
    call, store = handler
    first = call()
    second = call(plan="plan-b", key="key-b")
    third = call(tenant=OTHER)
    assert len({first["execution_id"], second["execution_id"], third["execution_id"]}) == 3
    assert store.db.execute("SELECT count(*) FROM executions").fetchone()[0] == 3


def test_missing_owner_plan_never_inserts(handler):
    call, store = handler
    with pytest.raises(HTTPException) as exc:
        call(plan="missing")
    assert exc.value.status_code == 404
    assert store.inserts == 0
