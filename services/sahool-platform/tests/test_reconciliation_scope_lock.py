"""Unit regression for the RLS-backed gate around the run lock, not a PG receipt."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from api import irrigation_closed_loop_runtime as mod

RUN = "00000000-0000-0000-0000-000000000001"
BLOCKED = {"status": "blocked", "reason": "AS_APPLIED_RUN_NOT_FOUND"}


class DownstreamReached(Exception):
    """Stop before new writes or the retry engine; those have their own integration tests."""


class GateConn:
    def __init__(self, mode, allowed=True):
        self.mode = mode
        self.allowed = allowed
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()
        self.scope_checks = []
        self.reconciliation_reads = 0
        self.lock_calls = 0

    async def fetchval(self, sql, *args):
        assert "app.enforce_farm_scope" in sql and "JOIN fields" in sql
        assert args == (RUN,)
        self.scope_checks.append(self.allowed)
        return self.allowed

    async def execute(self, sql, *args):
        assert "pg_advisory_xact_lock" in sql
        assert args == (f"irrigation-run:{RUN}",)
        self.lock_calls += 1
        self.waiting.set()
        await self.release.wait()

    async def fetchrow(self, sql, *args):
        assert "irrigation_water_ledger_reconciliations" in sql
        self.reconciliation_reads += 1
        if self.mode == "new":
            return None
        status = "persisted" if self.mode == "unbooked" else "reconciled"
        return {
            "status": status,
            "payload": json.dumps({"status": status, "observed_at": "fixture"}),
        }


@pytest.fixture(autouse=True)
def isolate_downstream(monkeypatch):
    async def load_plan(conn, run_id):
        return SimpleNamespace(field_id="field")

    async def stop(*args, **kwargs):
        raise DownstreamReached

    monkeypatch.setattr(mod, "_load_plan", load_plan)

    async def no_overlap(conn, field_id, truth):
        return False

    monkeypatch.setattr(mod, "_load_receipts", stop)
    monkeypatch.setattr(mod, "manual_irrigation_overlaps", no_overlap)
    monkeypatch.setattr(mod, "_retry_unbooked_reconciliation", stop)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["replay", "new", "unbooked"])
@pytest.mark.parametrize("revoke", [False, True])
async def test_user_scope_around_run_lock(mode, revoke):
    conn = GateConn(mode)
    request = asyncio.create_task(mod.reconcile_irrigation_run_for_user(conn, run_id=RUN))
    try:
        await asyncio.wait_for(conn.waiting.wait(), timeout=2)
        if revoke:
            conn.allowed = False
        conn.release.set()
        if revoke:
            assert await asyncio.wait_for(request, timeout=2) == BLOCKED
            assert conn.reconciliation_reads == 0
        elif mode == "replay":
            assert (await asyncio.wait_for(request, timeout=2))["idempotent_replay"] is True
        else:
            with pytest.raises(DownstreamReached):
                await asyncio.wait_for(request, timeout=2)
        assert conn.lock_calls == 1
    finally:
        if not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)


@pytest.mark.asyncio
async def test_initial_denial_does_not_acquire_lock():
    conn = GateConn("replay", allowed=False)
    assert await mod.reconcile_irrigation_run_for_user(conn, run_id=RUN) == BLOCKED
    assert conn.scope_checks == [False]
    assert conn.lock_calls == conn.reconciliation_reads == 0


@pytest.mark.asyncio
async def test_internal_worker_retains_existing_tenant_wide_contract():
    conn = GateConn("replay", allowed=False)
    conn.release.set()
    result = await mod.reconcile_irrigation_run(conn, run_id=RUN)
    assert result["idempotent_replay"] is True
    assert conn.scope_checks == []
    assert conn.lock_calls == conn.reconciliation_reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("after_lock", [False, True])
async def test_selected_field_guard_prevents_unrelated_ledger_replay(monkeypatch, after_lock):
    from unittest.mock import AsyncMock

    conn = GateConn("replay")
    conn.release.set()
    plans = [SimpleNamespace(field_id="other")]
    if after_lock:
        plans.insert(0, SimpleNamespace(field_id="field"))
    monkeypatch.setattr(mod, "_load_plan", AsyncMock(side_effect=plans))
    out = await mod.reconcile_irrigation_run_for_user(conn, run_id=RUN, expected_field_id="field")
    assert out == BLOCKED
    assert conn.lock_calls == int(after_lock)
    assert conn.reconciliation_reads == 0


@pytest.mark.asyncio
async def test_selected_field_guard_accepts_matching_scope():
    conn = GateConn("replay")
    conn.release.set()
    await mod.reconcile_irrigation_run_for_user(conn, run_id=RUN, expected_field_id="field")
    assert conn.scope_checks == [True, True]
    assert conn.reconciliation_reads == 1
