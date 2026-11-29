"""Before v294 the inspection link table does not exist: measured on real PostgreSQL.

A store that has not applied v294 must refuse an inspection work order outright (no
work order without its link) and must keep the maintenance list on its old query. Inside
one transaction the link table is renamed away when it exists (rolled back afterwards),
so the pre-v294 shape is real rather than modelled by a stand-in connection.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid

import pytest

pytestmark = pytest.mark.integration

_CORE = os.path.join(os.path.dirname(__file__), "..", "services", "sahool-platform")
_DSN = os.environ.get("TEST_DATABASE_ADMIN_URL") or os.environ.get("TEST_DATABASE_URL")
LINKS = "equipment_maintenance_inspection_links"


def _load():
    if _CORE not in sys.path:
        sys.path.insert(0, _CORE)
    import api.main  # noqa: F401 - the app first: api.main includes the router at its end
    from api.equipment_models import MaintenanceRequest
    from api.routers import equipment

    return equipment, MaintenanceRequest


async def _pre_v294(body):
    import asyncpg

    conn = await asyncpg.connect(_DSN)
    try:
        tr = conn.transaction()
        await tr.start()
        try:
            if await conn.fetchval("SELECT to_regclass($1)", f"public.{LINKS}") is not None:
                await conn.execute(f"ALTER TABLE public.{LINKS} RENAME TO {LINKS}_hidden_pre_v294")
            return await body(conn)
        finally:
            await tr.rollback()
    finally:
        await conn.close()


@pytest.mark.skipif(not _DSN, reason="TEST_DATABASE_URL is not set")
def test_a_store_without_v294_refuses_before_any_lock_or_write():
    equipment, MaintenanceRequest = _load()
    from fastapi import HTTPException

    req = MaintenanceRequest(
        kind="repair",
        inspection={
            "field_id": "f-1",
            "task_id": str(uuid.uuid4()),
            "evidence_version": 1,
            "evidence_digest": "a" * 64,
        },
    )

    async def body(conn):
        before = await conn.fetchval("SELECT count(*) FROM equipment_maintenance")
        with pytest.raises(HTTPException) as refused:
            await equipment.existing_inspection_work_order(
                conn, str(uuid.uuid4()), "eqp-1", req.inspection
            )
        locks = await conn.fetchval(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
        )
        after = await conn.fetchval("SELECT count(*) FROM equipment_maintenance")
        return refused.value, locks, before, after

    refused, locks, before, after = asyncio.run(_pre_v294(body))
    assert refused.status_code == 409
    assert refused.detail["error"] == "inspection_work_order_unavailable"
    assert locks == 0
    assert after == before


@pytest.mark.skipif(not _DSN, reason="TEST_DATABASE_URL is not set")
def test_the_maintenance_list_keeps_its_old_query_before_v294():
    equipment, _ = _load()

    async def body(conn):
        return await equipment.maintenance_rows(conn, f"eqp-{uuid.uuid4()}")

    assert asyncio.run(_pre_v294(body)) == []
