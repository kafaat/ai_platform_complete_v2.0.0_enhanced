"""The human irrigation task must retain its ledger and recheck source quality."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.mark.unit
@pytest.mark.parametrize("change", ["none", "revision", "identity", "absent", "source", "late"])
def test_human_irrigation_task_rechecks_the_evidence(monkeypatch, change):
    from api import irrigation_runtime_orchestrator as water
    from api import platform_runtime
    from api import task_dispatch_evidence as tasks

    monkeypatch.setenv("IRRIGATION_TASK_TARGET_ID", "operator")
    monkeypatch.setenv("IRRIGATION_TASK_POLICY_VERSION", "p1")
    now = datetime.now(UTC)
    day = tasks.ledger_today()
    monkeypatch.setattr(tasks, "ledger_today", lambda: day)
    ledger = dict(ledger_id="first", ledger_date=day, updated_at=now)
    current = {
        **ledger,
        "weather_snapshot_id": "weather",
        "valid_until": now + timedelta(hours=1),
        "executability_digest": "a" * 64,
        "maximum_safe_depth_mm_event": 10,
    }
    if change == "revision":
        current["updated_at"] += timedelta(microseconds=1)
    if change == "identity":
        current["ledger_id"] = "replacement"
    if change == "absent":
        del ledger["updated_at"]
    conn = SimpleNamespace(fetchrow=AsyncMock(return_value=current))
    check = AsyncMock(return_value="water_salinity_gate_blocked" if change == "source" else None)
    monkeypatch.setattr(water, "water_quality_action_blocker", check)

    @asynccontextmanager
    async def connection(user, *, read_only):
        assert read_only
        yield conn

    monkeypatch.setattr(platform_runtime, "tenant_connection", connection)
    candidate = dict(
        field_id="f", season_id="s", requires_expert_review=False,
        provenance=dict(et0="weather", applied_water_status="recorded"),
        recommendation=dict(
            should_irrigate=True, forecast_hold=False, application={"gross_refill_mm": 4}
        ),
    )
    asyncio.run(tasks.bind(SimpleNamespace(tenant_id="t"), candidate, "p1", ledger))
    accepted = change in {"none", "late"}
    assert ("task_source" in candidate) is accepted
    assert ("dispatch_evidence" in candidate) is accepted
    if change != "absent":
        check.assert_awaited_once_with(conn, tenant_id="t", field_id="f", wait_for_writers=False)
    if change == "late":
        check.return_value = "water_quality_sample_required"
        assert asyncio.run(tasks.current(conn, "t", "f", "s")) is None
