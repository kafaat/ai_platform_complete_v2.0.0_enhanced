"""Exercise an interrupted offline observation sync in disposable PostgreSQL.

Use W6_TEST_DATABASE_URL only for a migrated test database, with a restricted
role and SELECT/INSERT/UPDATE/DELETE on offline_pending_ops and
offline_synced_operations. The test drives the persistence layer directly.
"""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from api.offline_pending_db import (
    claim_pending,
    enqueue_pending,
    fetch_pending,
    get_pending_status,
    mark_processed,
    reclaim_stuck_processing,
)
from api.offline_sync_db import persist_synced_operation
from core.offline_first import OperationKind, PendingOperation


async def _connect(dsn, tenant):
    import asyncpg

    conn = await asyncpg.connect(dsn, timeout=8, command_timeout=10)
    try:
        assert not await conn.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        )
        await conn.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
        return conn
    except BaseException:
        await conn.close()
        raise


@pytest.mark.integration
@pytest.mark.asyncio
async def test_two_workers_disconnect_and_replay():
    dsn = os.getenv("W6_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set W6_TEST_DATABASE_URL for a disposable database with v15, v92 and v138")

    tenant = str(uuid4())
    created = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    raw = {
        "field_id": "w6-field",
        "season_id": "w6-season",
        "observable_id": "annual_water_capacity",
        "value": 1010,
        "unit": "m3/year",
        "synthetic": True,
        "measured_at": created,
    }
    op = PendingOperation(
        op_id=str(uuid4()),
        tenant_id=tenant,
        user_id="w6-lab",
        kind=OperationKind.OBSERVATION_CREATE,
        payload=raw,
        created_at=created,
    )
    a = await _connect(dsn, tenant)
    try:
        await enqueue_pending(a, op=op, tenant_id=tenant)
        b = await _connect(dsn, tenant)
        try:
            await enqueue_pending(b, op=op, tenant_id=tenant)
            claims = await asyncio.gather(
                claim_pending(a, op_id=op.op_id), claim_pending(b, op_id=op.op_id)
            )
            assert sorted(claims) == [False, True]
            winner = a if claims[0] else b
            # The ledger write commits but the worker exits before acknowledging it.
            await persist_synced_operation(winner, op=op, tenant_id=tenant)
        finally:
            await b.close()
        await a.close()
        a = await _connect(dsn, tenant)
        assert await get_pending_status(a, op_id=op.op_id) == "processing"
        assert await reclaim_stuck_processing(a, older_than_minutes=0) == 1
        pending = await fetch_pending(a)
        assert [x["op_id"] for x in pending] == [op.op_id]
        retry = pending[0]
        assert retry["payload"] == raw and retry["tenant_id"] == tenant
        assert await claim_pending(a, op_id=op.op_id)
        replay = PendingOperation(
            op_id=retry["op_id"],
            tenant_id=tenant,
            user_id=retry["user_id"],
            kind=OperationKind(retry["op_kind"]),
            payload=retry["payload"],
            created_at=retry["created_at"],
        )
        await persist_synced_operation(a, op=replay, tenant_id=tenant)
        await mark_processed(a, op_id=op.op_id)
        assert await get_pending_status(a, op_id=op.op_id) == "processed"
        assert not await claim_pending(a, op_id=op.op_id)
        assert await fetch_pending(a) == []
        query = "SELECT payload FROM offline_synced_operations WHERE op_id=$1"
        rows = await a.fetch(query, op.op_id)
        assert len(rows) == 1 and json.loads(rows[0]["payload"]) == raw
        other = await _connect(dsn, str(uuid4()))
        try:
            assert await get_pending_status(other, op_id=op.op_id) is None
            assert not await other.fetch(query, op.op_id)
        finally:
            await other.close()
    finally:
        if not a.is_closed():
            try:
                await a.execute("DELETE FROM offline_synced_operations WHERE op_id=$1", op.op_id)
                await a.execute("DELETE FROM offline_pending_ops WHERE op_id=$1", op.op_id)
            finally:
                await a.close()
