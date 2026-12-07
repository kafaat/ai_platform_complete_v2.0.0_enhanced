"""WX-10.11a execution-request boundary against real Postgres."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
DB = os.getenv("DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not DB, reason="requires real Postgres")
TENANT = "00000000-0000-0000-0000-000000001111"
OTHER_TENANT = "00000000-0000-0000-0000-000000002222"


def _run(c):
    return asyncio.run(c)


async def _connect():
    import asyncpg

    return await asyncpg.connect(DB, statement_cache_size=0)


async def _seed(field_id=None, resources=None, *, planned_end=None, tenant=TENANT):
    did = "dec_" + uuid4().hex
    rid = "rev_" + uuid4().hex
    lin = "lin_" + uuid4().hex
    pid = "xplan_" + uuid4().hex
    aid = "dauth_" + uuid4().hex
    c = await _connect()
    try:
        await c.execute(
            "INSERT INTO decision_record(decision_id,tenant_id,decision_type,stage,decision_value,review_state,candidate_lineage_id,field_id) VALUES($1,$2::uuid,'candidate','candidate',$3::jsonb,'approved',$4,$5)",
            did,
            tenant,
            json.dumps({"candidate_lineage_id": lin}),
            lin,
            field_id,
        )
        await c.execute(
            "INSERT INTO decision_reviews(review_id,decision_id,tenant_id,action,previous_state,new_state,reason,reviewed_by,candidate_lineage_id,idempotency_key,request_hash,policy_version) VALUES($1,$2,$3::uuid,'approve','pending_approval','approved','ok','r',$4,$5,$6,'p1')",
            rid,
            did,
            tenant,
            lin,
            "r-" + uuid4().hex,
            uuid4().hex,
        )
        await c.execute(
            "INSERT INTO decision_execution_plans(execution_plan_id,tenant_id,decision_id,review_id,candidate_lineage_id,operation_type,status,idempotency_key,request_hash,created_by,required_resources,planned_end) VALUES($1,$2::uuid,$3,$4,$5,'irrigation','planned',$6,$7,'p',$8::jsonb,$9)",
            pid,
            tenant,
            did,
            rid,
            lin,
            "p-" + uuid4().hex,
            uuid4().hex,
            json.dumps(resources or []),
            planned_end,
        )
        await c.execute(
            "INSERT INTO decision_dispatch_authorizations(dispatch_authorization_id,tenant_id,execution_plan_id,decision_id,review_id,candidate_lineage_id,expected_plan_state,status,policy_version,weather_snapshot_id,resource_snapshot_id,authorization_reason,idempotency_key,request_hash,authorized_by) VALUES($1,$2::uuid,$3,$4,$5,$6,'planned','authorized','p1','w1','r1','ok',$7,$8,'m')",
            aid,
            tenant,
            pid,
            did,
            rid,
            lin,
            "a-" + uuid4().hex,
            uuid4().hex,
        )
        return aid, pid, did
    finally:
        await c.close()


def _payload(aid, pid, did, key=None):
    return SimpleNamespace(
        dispatch_authorization_id=aid,
        execution_plan_id=pid,
        decision_id=did,
        target_type="task",
        target_id="task-provider",
        operation_type="irrigation",
        command_payload={"minutes": 20},
        idempotency_key=key or "e-" + uuid4().hex,
    )


def test_create_execution_request_and_outbox():
    from persistence import create_execution_request

    aid, pid, did = _run(_seed())
    res = _run(
        create_execution_request(
            tenant_id=TENANT,
            dispatch_authorization_id=aid,
            requested_by="operator",
            payload=_payload(aid, pid, did),
        )
    )
    assert res["status"] == "ok" and res["execution_state"] == "queued"

    async def counts():
        c = await _connect()
        try:
            return await c.fetchval(
                "SELECT count(*) FROM decision_execution_requests WHERE execution_request_id=$1",
                res["execution_request_id"],
            ), await c.fetchval(
                "SELECT count(*) FROM decision_outbox_events WHERE event_type='EXECUTION_REQUEST_CREATED' AND aggregate_id=$1",
                res["execution_request_id"],
            )
        finally:
            await c.close()

    assert _run(counts()) == (1, 1)


@pytest.mark.parametrize(
    ("second_minutes", "expires_during_wait"),
    [
        pytest.param(20, False, id="same-payload"),
        pytest.param(30, False, id="different-payload"),
        pytest.param(20, True, id="same-payload-plan-expires"),
    ],
)
def test_concurrent_execution_request_handles_conflicting_insert(
    second_minutes, expires_during_wait, monkeypatch
):
    import persistence
    from main import ExecutionRequestIn

    async def exercise():
        before_expiry = datetime.now(UTC)
        planned_end = before_expiry + timedelta(hours=1) if expires_during_wait else None
        aid, pid, did = await _seed(planned_end=planned_end)
        first = ExecutionRequestIn.model_validate(vars(_payload(aid, pid, did)))
        second = ExecutionRequestIn.model_validate(
            {**first.model_dump(), "command_payload": {"minutes": second_minutes}}
        )

        async def submit(payload):
            return await persistence.create_execution_request(
                tenant_id=TENANT,
                dispatch_authorization_id=aid,
                requested_by="operator",
                payload=payload,
            )

        conn = await _connect()
        tasks = []
        if planned_end is not None:
            clock = before_expiry

            validate = persistence._execution_request_plan_violation

            def validate_at_controlled_time(plan, payload, *, now):
                return validate(plan, payload, now=clock)

            emit = persistence.emit_outbox_event

            async def emit_at_expiry(*args, **kwargs):
                nonlocal clock
                await emit(*args, **kwargs)
                # The winner has written its request and still holds the authorization lock.
                clock = planned_end + timedelta(seconds=1)

            monkeypatch.setattr(
                persistence, "_execution_request_plan_violation", validate_at_controlled_time
            )
            monkeypatch.setattr(persistence, "emit_outbox_event", emit_at_expiry)
        try:
            async with conn.transaction():
                await conn.fetchval(
                    "SELECT 1 FROM decision_dispatch_authorizations "
                    "WHERE dispatch_authorization_id=$1 FOR UPDATE",
                    aid,
                )
                tasks = [asyncio.create_task(submit(payload)) for payload in (first, second)]
                # Both requests must miss the replay lookup before either can write.
                async with asyncio.timeout(10):
                    while True:
                        await conn.execute("SELECT pg_stat_clear_snapshot()")
                        blocked = await conn.fetchval(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname=current_database() AND wait_event_type='Lock' "
                            "AND query LIKE '%FOR UPDATE OF a%'"
                        )
                        if blocked == 2:
                            break
                        await asyncio.sleep(0.01)
            results = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await conn.close()
        created = [result for result in results if result.get("replay") is False]
        assert len(created) == 1
        winner = created[0]
        assert winner["status"] == "ok"
        request_id = winner["execution_request_id"]
        other = next(result for result in results if result is not winner)
        if first.command_payload == second.command_payload:
            assert other["status"] == "ok", other
            assert other["execution_request_id"] == request_id
            assert other["replay"] is True
        else:
            assert other["status"] == "conflict"
            assert other["reason"] == "idempotency_key_payload_mismatch"
        conn = await _connect()
        try:
            requests = await conn.fetch(
                "SELECT execution_request_id FROM decision_execution_requests "
                "WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                TENANT,
                first.idempotency_key,
            )
            events = await conn.fetch(
                "SELECT aggregate_id FROM decision_outbox_events "
                "WHERE tenant_id=$1::uuid AND event_type='EXECUTION_REQUEST_CREATED' "
                "AND payload->>'dispatch_authorization_id'=$2",
                TENANT,
                aid,
            )
            assert [row["execution_request_id"] for row in requests] == [request_id]
            assert [row["aggregate_id"] for row in events] == [request_id]
        finally:
            await conn.close()

    _run(exercise())


@pytest.mark.parametrize("concurrent", [False, True], ids=["sequential", "concurrent"])
def test_same_idempotency_key_in_two_tenants_never_replays_across_tenants(concurrent):
    import persistence

    async def exercise():
        key = "shared-" + uuid4().hex
        seeds = {tenant: await _seed(tenant=tenant) for tenant in (TENANT, OTHER_TENANT)}

        async def submit(tenant):
            aid, pid, did = seeds[tenant]
            return await persistence.create_execution_request(
                tenant_id=tenant,
                dispatch_authorization_id=aid,
                requested_by="operator",
                payload=_payload(aid, pid, did, key=key),
            )

        if not concurrent:
            results = [await submit(TENANT), await submit(OTHER_TENANT)]
        else:
            conn = await _connect()
            tasks = []
            try:
                async with conn.transaction():
                    await conn.fetch(
                        "SELECT 1 FROM decision_dispatch_authorizations "
                        "WHERE dispatch_authorization_id = ANY($1::text[]) FOR UPDATE",
                        [seed[0] for seed in seeds.values()],
                    )
                    tasks = [asyncio.create_task(submit(t)) for t in (TENANT, OTHER_TENANT)]
                    # Both tenants must pass the replay lookup before either can write.
                    async with asyncio.timeout(10):
                        while True:
                            await conn.execute("SELECT pg_stat_clear_snapshot()")
                            blocked = await conn.fetchval(
                                "SELECT count(*) FROM pg_stat_activity "
                                "WHERE datname=current_database() AND wait_event_type='Lock' "
                                "AND query LIKE '%FOR UPDATE OF a%'"
                            )
                            if blocked == 2:
                                break
                            await asyncio.sleep(0.01)
                results = await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await conn.close()

        for result in results:
            assert result["status"] == "ok", result
            assert result["replay"] is False, result
        ids = [result["execution_request_id"] for result in results]
        assert len(set(ids)) == 2

        # A retry in each tenant replays only that tenant's own request.
        replays = [await submit(TENANT), await submit(OTHER_TENANT)]
        assert [r["execution_request_id"] for r in replays] == ids
        assert all(r["status"] == "ok" and r["replay"] is True for r in replays)

        conn = await _connect()
        try:
            for tenant, request_id in zip((TENANT, OTHER_TENANT), ids, strict=True):
                rows = await conn.fetch(
                    "SELECT execution_request_id, dispatch_authorization_id "
                    "FROM decision_execution_requests WHERE tenant_id=$1::uuid "
                    "AND idempotency_key=$2",
                    tenant,
                    key,
                )
                assert [
                    (r["execution_request_id"], r["dispatch_authorization_id"]) for r in rows
                ] == [(request_id, seeds[tenant][0])]
        finally:
            await conn.close()

    _run(exercise())


def test_equipment_request_uses_field_and_device_from_the_approved_chain():
    from persistence import create_execution_request

    async def exercise():
        aid, pid, did = await _seed("pivot", [{"device_id": "test-valve"}])
        c = await _connect()
        try:
            p = _payload(aid, pid, did)
            p.target_type, p.target_id = "equipment", "test-valve"
            p.command_payload = {
                "device_id": "test-valve",
                "command": "open_valve",
                "payload": {"field_id": "east", "duration_sec": 60},
            }

            async def submit():
                return await create_execution_request(
                    tenant_id=TENANT,
                    dispatch_authorization_id=aid,
                    requested_by="operator",
                    payload=p,
                )

            rejected = await submit()
            assert rejected["reason"] == "command_field_mismatch"
            assert (
                await c.fetchval(
                    "SELECT count(*) FROM decision_execution_requests WHERE decision_id=$1", did
                )
                == 0
            )
            p.command_payload["payload"]["field_id"] = "pivot"
            accepted = await submit()
            assert accepted["execution_state"] == "queued"
            assert (
                await c.fetchval(
                    "SELECT count(*) FROM decision_outbox_events WHERE aggregate_id=$1",
                    accepted["execution_request_id"],
                )
                == 1
            )
        finally:
            await c.close()

    _run(exercise())
