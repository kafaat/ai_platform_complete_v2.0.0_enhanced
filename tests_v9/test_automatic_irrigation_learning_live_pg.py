"""Automatic dispatch settlement → PostgreSQL outbox → registered learning worker.

Use TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL against a migrated disposable database.
Live seeds the device rows. Only the decision owner and broker transport are substituted.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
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

pytestmark = [pytest.mark.integration, *_producer_marks]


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


_RECONCILIATION = "UPDATE irrigation_water_ledger_reconciliations SET {} WHERE tenant_id=$1::uuid"
_TRUTH = "UPDATE canonical_as_applied_irrigation_truths SET {} WHERE tenant_id=$1::uuid"
_RUN = "UPDATE as_applied_irrigation_runs SET {} WHERE tenant_id=$1::uuid"
_ALTERED = {
    "not_booked": (_RECONCILIATION.format("status='persisted'"), None),
    "never_reconciled": (_RECONCILIATION.format("reconciled_at=NULL"), None),
    "swept_run": (_RUN.format("application_profile='swept_controller'"), None),
    "one_opening_of_a_run": (_RUN.format("run_opening=1"), None),
    "truth_unverified": (_TRUTH.format("verification_status='unverified'"), None),
    "truth_blocked": (_TRUTH.format("status='blocked'"), None),
    "truth_ineligible": (_TRUTH.format("water_ledger_eligible=false"), None),
    "truth_snapshot": (_TRUTH.format("snapshot=snapshot || '{\"actual_depth_mm\": 9}'"), None),
    "plan_digest": (_RUN.format("plan_digest=repeat('0',64)"), "PLAN_MISMATCH"),
    "plan_depth": (_RUN.format("planned_depth_mm=planned_depth_mm+1"), "PLAN_MISMATCH"),
    "booked_depth": (_RECONCILIATION.format("applied_depth_mm=9"), "POINTER_MISMATCH"),
    "authorization": (
        _RECONCILIATION.format(
            "payload=jsonb_set(payload,'{authorization_digest}',to_jsonb(repeat('0',64)))"
        ),
        "EVIDENCE_MISMATCH",
    ),
}


@pytest.mark.parametrize("altered", _ALTERED)
async def test_stored_rows_that_disagree_are_never_learned_from(monkeypatch, altered):
    from workers import canonical_execution_learning_worker as worker

    sql, refusal = _ALTERED[altered]
    async with Live(monkeypatch) as live:
        plan, opened, closed = await _measured_run(live)
        await live.produce(plan, opened, closed)
        (event,) = await _events(live)
        async with live.admin.transaction():
            await live.admin.execute("SET LOCAL session_replication_role = replica")
            assert (await live.admin.execute(sql, live.tenant)) == "UPDATE 1"
        if refusal:
            with pytest.raises(ValueError, match=refusal):
                await worker.handle_envelope(live.app_pool, event)
        else:
            answer = await worker.handle_envelope(live.app_pool, event)
            assert worker.result_is_not_ready(event, answer), answer
        for table in ("irrigation_outcome_evidence", "irrigation_learning_proposals"):
            count = f"SELECT count(*) FROM {table} WHERE tenant_id=$1::uuid"  # noqa: S608
            assert await live.admin.fetchval(count, live.tenant) == 0
        assert not await _events(live, "irrigation.closed_loop.completed")


async def test_only_a_booked_fixed_valve_run_is_announced_and_never_without_its_event(monkeypatch):
    async with Live(monkeypatch) as live:
        plan, opened, closed = await _measured_run(live)
        booked = await live.produce(plan, opened, closed)
        emit = live.rt._emit_automatic_completion
        result = {**booked["reconciliation"], "ledger_booked": True}
        # Without a connection: these two return before they need one.
        assert (
            await emit(None, SimpleNamespace(application_profile="swept_controller"), result)
            is None
        )
        assert await emit(None, plan, {**result, "ledger_booked": False}) is None
        transaction = live.admin.transaction()
        await transaction.start()
        try:
            # An emitter that answers nothing, seen by this transaction alone.
            schema = f"silent_{uuid.uuid4().hex}"
            await live.admin.execute(
                f"CREATE SCHEMA {schema};"
                f"CREATE FUNCTION {schema}.emit_event(text,text,text,uuid,jsonb,text,text,uuid,"
                "timestamptz) RETURNS uuid LANGUAGE sql AS 'SELECT NULL::uuid';"
                f"SET LOCAL search_path = {schema}, public"
            )
            with pytest.raises(RuntimeError, match="AUTOMATIC_COMPLETION_EVENT_REQUIRED"):
                await emit(live.admin, plan, result)
        finally:
            await transaction.rollback()


async def test_preflight_names_every_table_the_worker_writes_or_reads(monkeypatch):
    from workers import canonical_execution_learning_worker as worker

    async with Live(monkeypatch) as live:
        known = await live.admin.fetchval(
            "SELECT count(*) FROM unnest($1::text[]) t WHERE to_regclass('public.' || t) IS NOT NULL",
            list(worker.REQUIRED_TABLES),
        )
    assert known == len(set(worker.REQUIRED_TABLES)) == len(worker.REQUIRED_TABLES)
    assert {
        "as_applied_irrigation_runs",
        "canonical_as_applied_irrigation_truths",
        "irrigation_water_ledger_reconciliations",
        "irrigation_outcome_evidence",
        "irrigation_closed_loop_records",
        "irrigation_learning_proposals",
    } <= set(worker.REQUIRED_TABLES)


async def test_blocked_delivery_rows_never_hide_a_proposal_ready_for_review(monkeypatch):
    from api.learning_feedback import list_pending_learning_proposals

    async with Live(monkeypatch) as live:
        for n, status in enumerate(("blocked", "blocked", "review_ready")):
            await live.admin.execute(
                """INSERT INTO irrigation_learning_proposals
                   (tenant_id,field_id,season_id,proposal_id,status,review_required,auto_adjust,
                    proposed_parameter_changes,source_lineage,evidence_digest,proposal_digest,created_at)
                   VALUES ($1::uuid,$2,'s',$3,$4,TRUE,FALSE,'{}','{}',$5,$5,now()+$6*interval '1 s')""",
                live.tenant,
                live.field_id,
                f"p{n}-{uuid.uuid4().hex}",
                status,
                uuid.uuid4().hex * 2,
                n,
            )
        async with live.app_pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", live.tenant)
            for kind in (None, "irrigation"):
                page = await list_pending_learning_proposals(conn, kind=kind, limit=2)
                assert [item["status"] for item in page] == ["review_ready", "blocked"], kind


async def _planted(live, sql, *args):
    """A row only somebody writing past the platform would change."""
    async with live.admin.transaction():
        await live.admin.execute("SET LOCAL session_replication_role = replica")
        await live.admin.execute(sql, *args)


@pytest.mark.parametrize("applied", [60, 1, 0])
async def test_execution_feedback_consumes_bound_metered_delivery_not_agronomic_success(
    monkeypatch, applied
):
    """The actual producer's immutable rows feed the report; the owner HTTP contract is mocked."""
    async with Live(monkeypatch) as live:
        from api.routers import execution_feedback as router

        plan, opened, closed = await _measured_run(live, end_m3=1000 + applied)
        await live.admin.execute(
            """INSERT INTO seasons(season_id,field_id,tenant_id,crops,sowing_date,status)
               VALUES($1,$2,$3::uuid,'["wheat"]',CURRENT_DATE-30,'active')""",
            live.season_id,
            live.field_id,
            live.tenant,
        )
        try:
            rec = await live.produce(plan, opened, closed)
            assert rec["status"] == "reconciled", rec
            monkeypatch.setenv("FEATURE_EXECUTION_FEEDBACK", "1")
            monkeypatch.setattr(
                router,
                "get_platform_decision_sor_mode",
                lambda: SimpleNamespace(strict_decision_service_required=True),
            )
            head = {
                "decision_id": plan.decision_id,
                "field_id": live.field_id,
                "decision_type": "irrigation",
                "created_at": plan.planned_start_at,
            }
            page = {"authoritative": True, "tenant_id": live.tenant, "count": 1}
            heads = AsyncMock(return_value={**page, "decisions": [head]})
            monkeypatch.setattr(router, "read_decision_owner", heads)
            owner_state = {
                "authoritative": True,
                "bound": True,
                "tenant_id": live.tenant,
                "execution_plan_id": plan.execution_plan_id,
                "decision_id": plan.decision_id,
                "field_id": live.field_id,
                "season_id": plan.season_id,
                "dispatch_authorization_id": plan.authorization_id,
                "decision_value_digest": plan.decision_content_digest,
            }
            owner = AsyncMock(return_value=owner_state)
            monkeypatch.setattr(router, "get_execution_plan_state", owner)
            report = await router.execution_feedback_endpoint(user=live._user())
            (decision,) = report["decisions"]
            (delivery,) = decision["execution_evidence"]["deliveries"]
            assert delivery["planned_volume_m3"] == plan.planned_volume_m3 == pytest.approx(100)
            assert delivery["applied_volume_m3"] == pytest.approx(applied)
            if not applied:  # the valve was commanded and the meter did not move
                assert decision["loop_status"] == "execution_unknown", decision
                assert decision["execution_outcome"] is decision["executed_at"] is None
                assert decision["execution_evidence"]["status"] == "no_measured_water"
                assert "لم يُقَس فيه ماء" in decision["note_ar"]
                assert report["totals"]["executed"] == 0
                return
            assert decision["loop_status"] == "executed_unmeasured", decision
            assert decision["outcome_measured"] is False and decision["outcome_success"] is None
            assert report["totals"] == {"executed": 1, "failed": 0, "measured": 0, "closed_ok": 0}
            assert report["closure_rate"] is None
            assert delivery["volume_quality"] == "measured_meter"
            assert delivery["measurement_status"] == "measured"
            assert delivery["actual_depth_mm"] == pytest.approx(applied / 20)
            owner.assert_awaited_once_with(plan.execution_plan_id, tenant_id=live.tenant)
            # Refuse the exact same physical rows if the purported owner reply names another
            # tenant, plan/decision, field, season, authorization, or reviewed version.
            for key in (
                "tenant_id",
                "execution_plan_id",
                "decision_id",
                "field_id",
                "season_id",
                "dispatch_authorization_id",
                "decision_value_digest",
            ):
                owner.return_value = {**owner_state, key: "other"}
                report = await router.execution_feedback_endpoint(user=live._user())
                (decision,) = report["decisions"]
                assert decision["loop_status"] == "execution_unknown", (key, decision)
                assert decision["execution_evidence"]["status"] == "unavailable"
                assert decision["execution_evidence"]["deliveries"] == []
            # The decision's head and its plan name another field than the one that was watered.
            other = {"field_id": "other"}
            owner.return_value = owner_state | other
            heads.return_value = {**page, "decisions": [head | other]}
            (decision,) = (await router.execution_feedback_endpoint(user=live._user()))["decisions"]
            assert decision["loop_status"] == "execution_unknown", decision
            owner.return_value = owner_state
            heads.return_value = {**page, "decisions": [head]}
            # What was measured is no longer what was written, or was never verified.
            truth = "UPDATE canonical_as_applied_irrigation_truths SET "
            for change, back in (
                ("actual_end_at = actual_end_at + interval '1 s'",
                 "actual_end_at = actual_end_at - interval '1 s'"),
                ("verification_status = 'unverified'", "verification_status = 'verified'"),
            ):  # fmt: skip
                await _planted(
                    live, truth + change + " WHERE run_id = $1::uuid", delivery["run_id"]
                )
                report = await router.execution_feedback_endpoint(user=live._user())
                assert report["totals"]["executed"] == 0, change
                await _planted(live, truth + back + " WHERE run_id = $1::uuid", delivery["run_id"])
            # The booking names another entry of the water ledger than its row does.
            booked = await live.admin.fetchval(
                "SELECT ledger_event_digest FROM irrigation_water_ledger_reconciliations"
                " WHERE run_id = $1::uuid",
                delivery["run_id"],
            )
            for digest, executed in (("0" * 64, 0), (booked, 1)):
                await _planted(
                    live,
                    "UPDATE irrigation_water_ledger_reconciliations SET ledger_event_digest = $2"
                    " WHERE run_id = $1::uuid",
                    delivery["run_id"],
                    digest,
                )
                report = await router.execution_feedback_endpoint(user=live._user())
                assert report["totals"]["executed"] == executed, digest
        finally:
            await live.admin.execute("DELETE FROM seasons WHERE season_id=$1", live.season_id)
