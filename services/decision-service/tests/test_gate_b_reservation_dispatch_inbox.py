"""IRR-F01 Gate B-delivery (thin inbox) — decision-service reservation dispatch-intent inbox,
against real Postgres.

Certifies that a delivered reservation dispatch INTENT is recorded idempotently (dedup on
tenant+source_event_id), that a corrupted redelivery is rejected, that the delivery receipt is
append-preserving, that a consumer heartbeat advances — and CRUCIALLY that recording a delivery
does NOT create an execution_request (delivery ≠ fulfillment).
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

DB = os.getenv("DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not DB, reason="requires real Postgres")

from persistence import (  # noqa: E402
    RESERVATION_INBOX_CONSUMER,
    close_pools,
    record_reservation_dispatch_intent,
)

TENANT = "00000000-0000-0000-0000-0000000000b1"
OTHER_TENANT = "00000000-0000-0000-0000-0000000000b2"


def _run(c):
    return asyncio.run(c)


async def _connect():
    import asyncpg

    return await asyncpg.connect(DB, statement_cache_size=0)


def _intent(**over):
    base = dict(
        evaluation_id="eval_" + uuid4().hex,
        reservation_ids=["res_" + uuid4().hex],
        execution_ref_type="manual_execution",
        execution_ref_id="mx-b",
        correlation_id=str(uuid4()),
        causation_id=None,
        raw_payload={"state": "dispatch_requested"},
    )
    base.update(over)
    return SimpleNamespace(**base)


async def _count_inbox(conn, tenant, event_id):
    return await conn.fetchval(
        "SELECT count(*) FROM decision_reservation_dispatch_inbox "
        "WHERE tenant_id=$1::uuid AND source_event_id=$2",
        tenant,
        event_id,
    )


def test_first_delivery_records_receipt_without_execution_request():
    async def go():
        event_id = "evt_" + uuid4().hex
        payload = _intent()
        res = await record_reservation_dispatch_intent(
            tenant_id=TENANT,
            source_event_id=event_id,
            event_type="irrigation.reservation.dispatch_requested",
            payload=payload,
        )
        assert res["status"] == "received"
        assert res["persisted"] is True and res["replay"] is False
        assert res["dispatch_state"] == "received" and res["receipt_id"].startswith("rcpt_")

        conn = await _connect()
        try:
            assert await _count_inbox(conn, TENANT, event_id) == 1
            # Delivery must NOT have created an execution_request.
            assert (
                await conn.fetchval(
                    "SELECT count(*) FROM decision_execution_requests "
                    "WHERE tenant_id=$1::uuid AND execution_request_id=$2",
                    TENANT,
                    res["inbox_id"],
                )
                == 0
            )
            # Heartbeat advanced for this consumer.
            hb = await conn.fetchrow(
                "SELECT last_event_id, processed_count FROM decision_consumer_heartbeats "
                "WHERE consumer_name=$1",
                RESERVATION_INBOX_CONSUMER,
            )
            assert hb is not None and hb["processed_count"] >= 1
        finally:
            await conn.close()

    _run(go())


def test_redelivery_is_idempotent_same_receipt_no_duplicate():
    async def go():
        event_id = "evt_" + uuid4().hex
        payload = _intent()
        first = await record_reservation_dispatch_intent(
            tenant_id=TENANT,
            source_event_id=event_id,
            event_type="irrigation.reservation.dispatch_requested",
            payload=payload,
        )
        second = await record_reservation_dispatch_intent(
            tenant_id=TENANT,
            source_event_id=event_id,
            event_type="irrigation.reservation.dispatch_requested",
            payload=payload,
        )
        assert second["status"] == "duplicate" and second["replay"] is True
        assert second["inbox_id"] == first["inbox_id"]
        assert second["receipt_id"] == first["receipt_id"]
        conn = await _connect()
        try:
            assert await _count_inbox(conn, TENANT, event_id) == 1
        finally:
            await conn.close()

    _run(go())


def test_same_event_different_payload_is_rejected_conflict():
    async def go():
        event_id = "evt_" + uuid4().hex
        await record_reservation_dispatch_intent(
            tenant_id=TENANT,
            source_event_id=event_id,
            event_type="irrigation.reservation.dispatch_requested",
            payload=_intent(evaluation_id="eval_A"),
        )
        clash = await record_reservation_dispatch_intent(
            tenant_id=TENANT,
            source_event_id=event_id,
            event_type="irrigation.reservation.dispatch_requested",
            payload=_intent(evaluation_id="eval_B"),
        )
        assert clash["status"] == "conflict"
        assert clash["reason"] == "source_event_payload_mismatch"
        conn = await _connect()
        try:
            assert await _count_inbox(conn, TENANT, event_id) == 1  # no second row
        finally:
            await conn.close()

    _run(go())


def test_dispatch_failed_records_failure_notice():
    async def go():
        event_id = "evt_" + uuid4().hex
        res = await record_reservation_dispatch_intent(
            tenant_id=TENANT,
            source_event_id=event_id,
            event_type="irrigation.reservation.dispatch_failed",
            payload=_intent(raw_payload={"reason": "actuator_nak"}),
        )
        assert res["status"] == "failure_notice" and res["dispatch_state"] == "failure_notice"

    _run(go())


def test_inbox_is_append_preserving():
    async def go():
        event_id = "evt_" + uuid4().hex
        await record_reservation_dispatch_intent(
            tenant_id=TENANT,
            source_event_id=event_id,
            event_type="irrigation.reservation.dispatch_requested",
            payload=_intent(),
        )
        conn = await _connect()
        try:
            import asyncpg

            with pytest.raises(asyncpg.PostgresError):
                await conn.execute(
                    "DELETE FROM decision_reservation_dispatch_inbox "
                    "WHERE tenant_id=$1::uuid AND source_event_id=$2",
                    TENANT,
                    event_id,
                )
        finally:
            await conn.close()

    _run(go())


def test_dedup_is_per_tenant():
    async def go():
        event_id = "evt_" + uuid4().hex  # same event id, two tenants
        a = await record_reservation_dispatch_intent(
            tenant_id=TENANT,
            source_event_id=event_id,
            event_type="irrigation.reservation.dispatch_requested",
            payload=_intent(),
        )
        b = await record_reservation_dispatch_intent(
            tenant_id=OTHER_TENANT,
            source_event_id=event_id,
            event_type="irrigation.reservation.dispatch_requested",
            payload=_intent(),
        )
        assert a["status"] == "received" and b["status"] == "received"
        assert a["inbox_id"] != b["inbox_id"]

    _run(go())


@pytest.mark.parametrize(
    "event_type",
    ["irrigation.reservation.dispatch_requested", "irrigation.reservation.dispatch_failed"],
)
@pytest.mark.parametrize(
    "field,original,changed",
    [
        ("correlation_id", "corr-A", "corr-B"),
        ("correlation_id", None, "corr-A"),
        ("causation_id", "cause-A", "cause-B"),
        ("causation_id", "cause-A", None),
    ],
)
def test_redelivery_cannot_change_lineage(event_type, field, original, changed):
    async def go():
        event_id = "evt_" + uuid4().hex
        payload = _intent(**{field: original})
        args = dict(tenant_id=TENANT, source_event_id=event_id, event_type=event_type)
        first = await record_reservation_dispatch_intent(**args, payload=payload)
        assert first["status"] in {"received", "failure_notice"}
        altered = SimpleNamespace(**(vars(payload) | {field: changed}))
        conflict = await record_reservation_dispatch_intent(**args, payload=altered)
        assert conflict == {"status": "conflict", "reason": "source_event_payload_mismatch"}
        replay = await record_reservation_dispatch_intent(**args, payload=payload)
        assert replay["status"] == "duplicate"
        assert replay["receipt_id"] == first["receipt_id"]
        other = await record_reservation_dispatch_intent(
            **(args | {"tenant_id": OTHER_TENANT}), payload=altered
        )
        assert other["status"] == first["status"]
        assert other["receipt_id"] != first["receipt_id"]

    _run(go())


async def _wait_for_blocked_writer(observer, blocker_pid, statement_prefix, task):
    async with asyncio.timeout(15):
        while not task.done():
            # The observer holds a row lock in its transaction. Refresh its view of activity.
            await observer.execute("SELECT pg_stat_clear_snapshot()")
            pid = await observer.fetchval(
                """SELECT pid FROM pg_stat_activity
                   WHERE datname=current_database() AND usename=current_user
                     AND wait_event_type='Lock' AND starts_with(query, $2)
                     AND $1::integer=ANY(pg_blocking_pids(pid))""",
                blocker_pid,
                statement_prefix,
            )
            if pid is not None:
                return pid
            await asyncio.sleep(0.02)
    raise AssertionError(
        f"Delivery finished without waiting in {statement_prefix}: {task.result()}"
    )


@pytest.mark.parametrize(
    "event_type,initial_status",
    [
        ("irrigation.reservation.dispatch_requested", "received"),
        ("irrigation.reservation.dispatch_failed", "failure_notice"),
    ],
)
@pytest.mark.parametrize("changed", [None, "correlation_id", "causation_id", "evaluation_id"])
def test_concurrent_redelivery_preserves_committed_winner(
    monkeypatch, event_type, initial_status, changed
):
    monkeypatch.setenv("DECISION_DB_POOL_MAX", "2")

    async def go():
        args = dict(tenant_id=TENANT, source_event_id="evt_" + uuid4().hex, event_type=event_type)
        original = _intent(correlation_id="race-correlation", causation_id="race-causation")
        contender_payload = SimpleNamespace(**vars(original))
        if changed is not None:
            setattr(contender_payload, changed, f"{getattr(original, changed)}-other")

        observer = await _connect()
        tasks = []
        try:
            async with observer.transaction():
                # Pause the winner's transaction after it has inserted the inbox row. Both
                # writers still use the real persistence function and pool.
                await observer.execute(
                    "INSERT INTO decision_consumer_heartbeats(consumer_name) VALUES($1) "
                    "ON CONFLICT DO NOTHING",
                    RESERVATION_INBOX_CONSUMER,
                )
                await observer.fetchval(
                    "SELECT 1 FROM decision_consumer_heartbeats WHERE consumer_name=$1 FOR UPDATE",
                    RESERVATION_INBOX_CONSUMER,
                )
                winner = asyncio.create_task(
                    record_reservation_dispatch_intent(**args, payload=original)
                )
                tasks.append(winner)
                winner_pid = await _wait_for_blocked_writer(
                    observer,
                    observer.get_server_pid(),
                    "INSERT INTO decision_consumer_heartbeats",
                    winner,
                )
                contender = asyncio.create_task(
                    record_reservation_dispatch_intent(**args, payload=contender_payload)
                )
                tasks.append(contender)
                await _wait_for_blocked_writer(
                    observer,
                    winner_pid,
                    "INSERT INTO decision_reservation_dispatch_inbox",
                    contender,
                )

            first, replay = await asyncio.wait_for(asyncio.gather(winner, contender), timeout=15)
            assert first["status"] == initial_status
            assert first["replay"] is False
            if changed is None:
                assert replay == {**first, "status": "duplicate", "replay": True}
            else:
                assert replay == {"status": "conflict", "reason": "source_event_payload_mismatch"}

            async with observer.transaction():
                await observer.execute("SELECT set_config('app.current_tenant', $1, true)", TENANT)
                rows = await observer.fetch(
                    "SELECT event_type, evaluation_id, correlation_id, causation_id, receipt_id "
                    "FROM decision_reservation_dispatch_inbox "
                    "WHERE tenant_id=$1::uuid AND source_event_id=$2",
                    TENANT,
                    args["source_event_id"],
                )
            assert [tuple(row) for row in rows] == [
                (
                    event_type,
                    original.evaluation_id,
                    original.correlation_id,
                    original.causation_id,
                    first["receipt_id"],
                )
            ]
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await close_pools()
            await observer.close(timeout=5)

    _run(go())
