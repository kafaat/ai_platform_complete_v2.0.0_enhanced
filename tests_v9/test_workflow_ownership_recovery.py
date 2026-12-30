"""Exercise the published ownership map and durable failure boundaries."""

from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services/sahool-platform")
    )
    return import_module("core.workflow_engine")


def resolve(path):
    module, _, attr = path.rpartition(".")
    return getattr(import_module(module), attr)


@pytest.mark.unit
def test_ownership_points_to_registered_endpoints(engine):
    from api.routers import irrigation_engineering, irrigation_mpc, pest_escalation, registry

    catalog = registry.list_registry_workflows(user=None)
    ownership = catalog["ownership"]
    assert set(ownership["definitions"]) == {item["id"] for item in catalog["workflows"]}
    assert not ownership["definitions"]["irrigation_cycle"]["executable"]
    endpoints = {
        route.path: route.endpoint
        for module in (irrigation_engineering, irrigation_mpc, pest_escalation)
        for route in module.router.routes
        if "POST" in route.methods
    }
    for spec in ownership["operations"].values():
        handler = endpoints[spec["post"]]
        owner = resolve(spec["owner"])
        assert handler is owner or owner.__name__ in handler.__code__.co_names


@pytest.mark.integration
def test_ownership_live_suspend_race_and_lost_final_ack(engine):
    from api.routers.registry import list_registry_workflows

    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires workflow_state migrations through v135")
    item = list_registry_workflows(user=None)["ownership"]["operations"]["pest_escalation"]
    run = resolve(item["owner"])
    tenant, wid = str(uuid4()), str(uuid4())
    entered, release = Event(), Event()
    effects = []

    class LostFinalAck(engine.PostgresWorkflowStore):
        def save(self, state):
            super().save(state)
            if state.status == engine.WorkflowStatus.COMPLETED:
                raise ConnectionError("ack lost")

    a = LostFinalAck(dsn, tenant, worker_id="a")
    b = engine.PostgresWorkflowStore(dsn, tenant, worker_id="b")

    def accept(ctx):
        effects.append(ctx["field_id"])
        entered.set()
        assert release.wait(10)
        return {"executed": True, "execution_ref": "receipt"}

    def invoke(store, **values):
        return run(
            wid,
            tenant_id=tenant,
            store=store,
            initial_context=values,
            execute_fn=accept,
            safety_gate_fn=lambda ctx: {"allowed": True},
        )

    async def cleanup():
        import asyncpg

        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("SELECT set_config('app.current_tenant', $1, false)", tenant)
            await conn.execute("DELETE FROM workflow_state WHERE workflow_id=$1", wid)
        finally:
            await conn.close()

    try:
        first = invoke(a, field_id="f", pest_type="locust", severity=0.9)
        assert first.status == engine.WorkflowStatus.SUSPENDED
        assert invoke(b).status == engine.WorkflowStatus.SUSPENDED
        with pytest.raises(engine.WorkflowInputConflict):
            invoke(b, field_id="other", approval_status="approved")
        with pytest.raises(engine.WorkflowInputConflict):
            invoke(b, approval_status="not_required")
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(invoke, a, approval_status="approved")
            try:
                assert entered.wait(10)
                with pytest.raises(engine.WorkflowLeasedError):
                    invoke(b, approval_status="approved")
                with pytest.raises(engine.WorkflowLeasedError):
                    b.save(first)
            finally:
                release.set()
            with pytest.raises(ConnectionError, match="ack lost"):
                result.result()
        restored = invoke(b, approval_status="approved")
        assert restored.status == engine.WorkflowStatus.COMPLETED
        assert restored.step_results["execute"]["execution_ref"] == "receipt"
        assert effects == ["f"]
        with pytest.raises(engine.WorkflowLeasedError):
            a.save(first)
    finally:
        asyncio.run(cleanup())


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.unit
def test_ambiguous_cancellation_is_not_replayed(engine, use_async):
    memory = engine.InMemoryWorkflowStore()
    calls = []

    def save(state):
        if state.compensated_steps:
            raise ConnectionError("lost cancellation checkpoint")
        memory.save(state)

    class AsyncStore:
        async def load(self, wid):
            return memory.load(wid)

        async def save(self, state):
            save(state)

    class Store:
        load = staticmethod(memory.load)

        def save(self, state):
            save(state)

    def fail(ctx):
        raise ValueError("follow-up refused")

    def invoke():
        steps = [
            engine.WorkflowStep(
                "execute",
                lambda ctx: calls.append("accept") or {},
                compensate=lambda ctx: calls.append("cancel"),
            ),
            engine.WorkflowStep("follow_up", fail),
        ]
        if use_async:
            return asyncio.run(
                engine.run_workflow_async(
                    "wf",
                    steps,
                    store=AsyncStore(),
                    compensate_on_failure=True,
                )
            )
        return engine.run_workflow("wf", steps, store=Store(), compensate_on_failure=True)

    with pytest.raises(ConnectionError):
        invoke()
    restored = invoke()
    assert restored.status == engine.WorkflowStatus.COMPENSATION_FAILED
    assert restored.compensation_failures[0]["error"] == "compensation_outcome_unknown"
    assert calls == ["accept", "cancel"]


@pytest.mark.integration
def test_the_worker_keeps_its_lease_through_every_step_of_a_rollback(engine):
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires workflow_state migrations through v135")
    tenant, wid = str(uuid4()), str(uuid4())
    undone = []
    steps = [
        engine.WorkflowStep(name, lambda ctx: {}, compensate=lambda ctx, n=name: undone.append(n))
        for name in ("first", "second")
    ]

    def refused(ctx):
        raise ValueError("last step refused")

    async def cleanup():
        import asyncpg

        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("SELECT set_config('app.current_tenant', $1, false)", tenant)
            await conn.execute("DELETE FROM workflow_state WHERE workflow_id=$1", wid)
        finally:
            await conn.close()

    try:
        ended = engine.run_workflow(
            wid,
            [*steps, engine.WorkflowStep("last", refused)],
            store=engine.PostgresWorkflowStore(dsn, tenant, worker_id="a"),
            tenant_id=tenant,
            compensate_on_failure=True,
        )
        assert ended.status == engine.WorkflowStatus.COMPENSATED
        assert undone == ["second", "first"]
    finally:
        asyncio.run(cleanup())


@pytest.mark.unit
@pytest.mark.parametrize(("said", "waits"), [("pending", True), ("approved", False), (None, False)])
def test_a_step_waits_for_a_decision_only_while_none_was_given(engine, said, waits):
    step = engine.WorkflowStep("ask", lambda ctx: {}, suspends=lambda ctx: True)
    state = engine.WorkflowState(
        workflow_id="w",
        current_step="ask",
        completed_steps=["ask"],
        context={"approval_status": said},
    )
    assert engine._awaiting_decision(state, [step]) is waits
