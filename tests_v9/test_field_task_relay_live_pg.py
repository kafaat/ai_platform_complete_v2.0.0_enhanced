"""DATA-01 PR-2 live: the owner's task events reach the platform's events table exactly once.

The owner (field-management-service store functions, in-process) creates and updates a task; its
outbox holds TASK_CREATED and TASK_UPDATED. ``api.field_task_owner.relay_task_events`` copies
them through the platform's own ``EventBus.emit`` and acks them. Measured: one ``task.created``
and one ``task.updated`` in ``events`` carrying the owner's event ids; a second relay finds
nothing pending; re-emitting the same owner rows (a crash between insert and ack) is a duplicate,
not a second event; another tenant's relay sees nothing.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]
asyncpg = pytest.importorskip("asyncpg")
DSN = os.getenv("TEST_DATABASE_URL") or ""
ADMIN = os.getenv("TEST_DATABASE_ADMIN_URL") or DSN
pytestmark.append(pytest.mark.skipif(not DSN, reason="declared skip (not a pass): no database"))
ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
SQUARE = json.dumps(
    {
        "type": "Polygon",
        "coordinates": [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15.01], [44, 15]]],
    }
)


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    os.environ.setdefault("JWT_SECRET", "x" * 40)
    import api.main as main
    from api import field_task_owner

    return main, field_task_owner


async def _tenant_tx(pool, tenant, work):
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
        return await work(conn)


def test_owner_events_are_relayed_once_and_per_tenant(monkeypatch):
    main, client = _platform()
    from tests_v9.field_task_owner_inprocess import install

    install(monkeypatch, DSN)

    async def go():
        admin = await asyncpg.connect(ADMIN)
        pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        monkeypatch.setattr(main, "_DB_POOL", pool)
        try:
            tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
            field = f"f-{uuid.uuid4().hex[:10]}"
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, geometry)"
                " VALUES ($1, $1, $2::uuid, $3::jsonb)",
                field,
                tenant,
                SQUARE,
            )
            created = await client.create_task(
                tenant,
                {
                    "field_id": field,
                    "task_type": "irrigation",
                    "source_event_type": "weather_operation_plan",
                    "event_payload": {"source": "weather_operation_plan"},
                },
                "relay-" + uuid.uuid4().hex,
            )
            task_id = created["task"]["task_id"]
            await client.update_task(tenant, task_id, {"status": "in_progress"})
            first = await _tenant_tx(pool, tenant, lambda c: client.relay_task_events(c, tenant))
            second = await _tenant_tx(pool, tenant, lambda c: client.relay_task_events(c, tenant))
            theirs = await _tenant_tx(pool, other, lambda c: client.relay_task_events(c, other))
            # A crash after the insert and before the ack: the same owner rows come back.
            await admin.execute(
                "UPDATE field_task_event_outbox SET delivered_at = NULL WHERE task_id = $1::uuid",
                task_id,
            )
            replayed = await _tenant_tx(pool, tenant, lambda c: client.relay_task_events(c, tenant))
            rows = await admin.fetch(
                "SELECT event_type, payload FROM events WHERE entity_type = 'task'"
                " AND entity_id = $1 ORDER BY occurred_at",
                task_id,
            )
            return (
                first,
                second,
                theirs,
                replayed,
                [(r["event_type"], json.loads(r["payload"])["owner_event_id"]) for r in rows],
            )
        finally:
            await pool.close()
            await admin.close()

    first, second, theirs, replayed, rows = asyncio.run(go())
    assert first == {"relayed": 2, "duplicates": 0, "acknowledged": 2}
    assert second["relayed"] == 0 and theirs["relayed"] == 0
    assert replayed == {"relayed": 0, "duplicates": 2, "acknowledged": 2}
    assert [t for t, _ in rows] == ["task.created", "task.updated"]
    assert len({owner for _, owner in rows}) == 2
