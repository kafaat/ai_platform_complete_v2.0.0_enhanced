"""Automatic dispatch settlement → PostgreSQL outbox → registered learning worker.

Use TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL against a migrated disposable database.
Live seeds the device rows. Only the decision owner and broker transport are substituted.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from tests_v9.test_automatic_as_applied_producer_live_pg import (
    Live,
    _finalize,
    _local_noon,
    _measured_run,
)
from tests_v9.test_automatic_as_applied_producer_live_pg import (
    pytestmark as _producer_marks,
)

pytestmark = list(_producer_marks)


async def _events(live, kind="irrigation.execution.completed"):
    from api.event_bus import outbox_envelope

    rows = await live.admin.fetch(
        """SELECT e.*, o.nats_subject FROM events e JOIN event_outbox o USING (event_id)
            WHERE e.tenant_id=$1::uuid AND e.event_type=$2""",
        live.tenant,
        kind,
    )
    assert all(r["nats_subject"] == f"sahool.events.{kind}" for r in rows)
    return [outbox_envelope(row) for row in rows]


async def test_settlement_emits_once_and_concurrent_worker_deliveries_close_once(monkeypatch):
    async with Live(monkeypatch) as live:
        from workers import canonical_execution_learning_worker as worker

        plan, opened, _ = await _measured_run(live, end_m3=1060)
        state = {
            "operation_type": "irrigation",
            "execution_plan_id": plan.execution_plan_id,
            "execution_request": {"execution_request_id": opened, "target_id": live.actuator},
            "dispatch_authorization_id": plan.authorization_id,
            "field_id": live.field_id,
            "season_id": plan.season_id,
            "decision_id": plan.decision_id,
            "decision_value_digest": plan.decision_content_digest,
            "planned_start": plan.planned_start_at,
            "planned_end": plan.planned_end_at,
            "authorized_at": plan.planned_start_at,
            "constraints": {"max_irrigation_mm": plan.planned_depth_mm},
        }
        monkeypatch.setattr(live.rt, "_read_plan_state", AsyncMock(return_value=state))
        first = await live.rt.settle_tenant_dispatches(live._user())
        assert len(first) == 1 and first[0]["outcome"] == "settled", first
        assert await live.rt.settle_tenant_dispatches(live._user()) == []
        (event,) = await _events(live)
        assert event["entity_id"] == plan.execution_plan_id
        assert event["payload"]["source"] == "automatic"
        assert set(event["payload"]) == {"source", "run_id", "ledger_event_digest"}
        results = await asyncio.gather(
            *(worker.handle_envelope(live.app_pool, event) for _ in range(2))
        )
        assert sorted(r["status"] for r in results) == ["completed", "replayed"]
        (completed,) = await _events(live, "irrigation.closed_loop.completed")
        report = completed["payload"]
        assert report["learning_proposal"]["status"] == "blocked"
        assert report["learning_proposal"]["blocked_reason"] == "no_independent_measurement"
        assert report["learning_proposal"]["review_required"] is True
        assert report["learning_proposal"]["auto_adjust"] is False
        assert report["closed_loop"]["outcome_verified"] is False
        assert report["closed_loop"]["learning_eligible"] is False
        (record,) = await live.admin.fetch(
            "SELECT * FROM irrigation_outcome_evidence WHERE tenant_id=$1::uuid", live.tenant
        )
        evidence = json.loads(record["payload"])
        assert evidence["source"] == "automatic"
        assert evidence["volume_quality"] == "measured_meter"
        assert evidence["actual_depth_mm"] == pytest.approx(3.0)
        assert evidence["planned_depth_mm"] == pytest.approx(5.0)
        assert evidence["expected_depletion_after_mm"] is None
        assert record["measured_at"] == datetime.fromisoformat(plan.planned_end_at)
        assert record["outcome_status"] == "degraded"
        assert (
            evidence["source_digests"]["water_ledger_event_digest"]
            == event["payload"]["ledger_event_digest"]
        )
        assert (
            report["closed_loop"]["source_lineage"]["outcome_evidence_digest"]
            == record["outcome_evidence_digest"]
        )
        assert await live.ledger_mm(1) == pytest.approx(2.4)


async def test_ack_only_and_unbooked_emit_nothing_then_late_booking_emits_once(monkeypatch):
    async with Live(monkeypatch) as live:
        from workers import canonical_execution_learning_worker as worker

        start = _local_noon(1)
        plan = live.plan(start=start)
        opened = await live.command(plan, "open", start)
        closed = await live.command(plan, "close", start + timedelta(minutes=30))
        provisional = await live.produce(plan, opened, closed)
        assert provisional["volume_quality"] == "estimated_provisional"
        assert not await _events(live)
        await live.admin.execute(
            "UPDATE fields SET irrigation_efficiency_pct=NULL WHERE field_id=$1", live.field_id
        )
        for minute in (5, 10, 20, 25):
            await live.reading("water_flow_rate", 180, "m3/h", start + timedelta(minutes=minute))
        held = await live.produce(plan, opened, closed)
        assert held["status"] == "persisted"
        assert not await _events(live)
        await live.admin.execute(
            "UPDATE fields SET irrigation_efficiency_pct=80 WHERE field_id=$1", live.field_id
        )
        for _ in range(2):
            assert (await live.produce(plan, opened, closed))["status"] == "reconciled"
        (event,) = await _events(live)
        result = await worker.handle_envelope(live.app_pool, event)
        assert result["status"] == "completed"
        assert result["applied_volume_quality"] == "derived_flow_time"
        assert result["applied_depth_mm"] == pytest.approx(4.5)
        assert await live.ledger_mm(1) == pytest.approx(3.6)


async def test_event_cannot_supply_a_soil_observation_or_change_identity(monkeypatch):
    async with Live(monkeypatch) as live:
        from workers import canonical_execution_learning_worker as worker

        plan, opened, closed = await _measured_run(live)
        await live.produce(plan, opened, closed)
        (event,) = await _events(live)
        payload = event["payload"]
        for forged in (
            {
                **event,
                "payload": {**payload, "observed_depletion_after_mm": 80, "minimum_samples": 1},
            },
            {**event, "payload": {**payload, "ledger_event_digest": "0" * 64}},
            {**event, "entity_id": "unrelated"},
        ):
            with pytest.raises(ValueError, match="AUTOMATIC_COMPLETION"):
                await worker.handle_envelope(live.app_pool, forged)
        hidden = await worker.handle_envelope(live.app_pool, {**event, "tenant_id": live.other})
        assert worker.result_is_not_ready(event, hidden)
        assert not await _events(live, "irrigation.closed_loop.completed")
        assert (
            await live.admin.fetchval(
                "SELECT count(*) FROM irrigation_outcome_evidence WHERE tenant_id=$1::uuid",
                live.tenant,
            )
            == 0
        )


async def test_no_prior_balance_records_delivery_without_inventing_depletion(monkeypatch):
    async with Live(monkeypatch) as live:
        from workers import canonical_execution_learning_worker as worker

        plan, opened, closed = await _measured_run(live)
        await live.admin.execute("DELETE FROM water_ledger WHERE field_id=$1", live.field_id)
        await live.produce(plan, opened, closed)
        (event,) = await _events(live)
        result = await worker.handle_envelope(live.app_pool, event)
        assert result["status"] == "completed"
        assert result["learning_proposal"]["status"] == "blocked"
        evidence = json.loads(
            await live.admin.fetchval(
                "SELECT payload FROM irrigation_outcome_evidence WHERE tenant_id=$1::uuid",
                live.tenant,
            )
        )
        assert evidence["actual_depth_mm"] == pytest.approx(4.5)
        assert evidence["depletion_before_mm"] is None and evidence["depletion_after_mm"] is None


async def test_failed_outbox_insert_rolls_back_water_and_retries_once(monkeypatch):
    from tests_v9.test_automatic_as_applied_producer_live_pg import _restricted_after, asyncpg

    async with Live(monkeypatch) as live:
        plan, opened, closed = await _measured_run(live)
        revoke = "REVOKE INSERT ON event_outbox FROM {role}, PUBLIC"
        before = await live.ledger_mm(1)
        async with _restricted_after(live, revoke) as conn:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with conn.transaction():
                    await live.rt.record_automatic_irrigation_as_applied(
                        conn,
                        plan=plan,
                        actuator_device_id=live.actuator,
                        open_command_id=opened,
                        close_command_id=closed,
                    )
        assert await live.ledger_mm(1) == before
        assert not await _events(live)
        assert await live.count("irrigation_water_ledger_reconciliations", plan) == 0
        await live.produce(plan, opened, closed)
        await live.produce(plan, opened, closed)
        assert len(await _events(live)) == 1
        assert await live.ledger_mm(1) == pytest.approx((before or 0) + 3.6)


@pytest.mark.parametrize("direct_first", [False, True])
async def test_fixed_valve_evidence_does_not_depend_on_finalizer_order(monkeypatch, direct_first):
    from workers import canonical_execution_learning_worker as worker

    async with Live(monkeypatch) as live:
        plan, opened, closed = await _measured_run(live)
        booked = await live.produce(plan, opened, closed)
        (event,) = await _events(live)
        run_id = booked["producer"]["run_id"].upper()

        async def finalize(direct):
            if direct:
                return await _finalize(live, run_id, booked["reconciliation"])
            return await worker.handle_envelope(live.app_pool, event)

        assert (await finalize(direct_first))["status"] == "completed"
        assert (await finalize(not direct_first))["status"] == "replayed"
        (result,) = await _events(live, "irrigation.closed_loop.completed")
        assert result["payload"]["closed_loop"]["learning_eligible"] is False
        assert result["payload"]["learning_proposal"]["status"] == "blocked"
        data = await live.admin.fetchval(
            "SELECT payload FROM irrigation_outcome_evidence WHERE tenant_id=$1::uuid", live.tenant
        )
        assert json.loads(data)["expected_depletion_after_mm"] is None
