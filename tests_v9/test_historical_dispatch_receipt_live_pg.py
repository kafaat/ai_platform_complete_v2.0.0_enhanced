"""E03: legacy rows only. No producer, notification provider or device is started."""

import asyncio
import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sahool-platform"))
pytestmark = pytest.mark.integration


def test_e03_retired_even_in_platform_mode_with_readable_history(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL") or not os.getenv("TEST_DATABASE_ADMIN_URL"):
        pytest.skip("requires disposable PostgreSQL")
    import asyncpg
    from api import platform_runtime
    from api.routers import decision_dispatch as router
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import HTTPException

    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "1")
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "platform_sor")
    tenant = str(uuid4())
    user = UserSchema(str(uuid4()), tenant, UserRole("owner"), "legacy")

    async def case():
        admin = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"])
        pool = await asyncpg.create_pool(os.environ["TEST_DATABASE_URL"], min_size=1, max_size=3)
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)

        async def consume(channel="sms"):
            return await router.consume_dispatch_queue(channel=channel, limit=1, user=user)

        try:
            await admin.execute(
                """INSERT INTO dispatch_decisions
                 (decision_id,tenant_id,recommendation_id,action_type,state,risk_level,exec_status)
                 VALUES ($1,$2,'old','irrigation','ready','low','queued')""",
                str(uuid4()),
                tenant,
            )
            for call in (
                consume(),
                consume("unavailable"),
                router.execute_dispatch_endpoint(req=None, user=user),
                router.record_execution_outcome(req=None, user=user),
            ):
                with pytest.raises(HTTPException) as refusal:
                    await call
                assert refusal.value.status_code == 410
            history = await router.list_dispatch_queue(limit=1, user=user)
            assert history["legacy_writes_retired"] and history["count"] == 1
            assert (
                await admin.fetchval(
                    "SELECT exec_status FROM dispatch_decisions WHERE tenant_id=$1",
                    tenant,
                )
                == "queued"
            )
        finally:
            await admin.execute("DELETE FROM dispatch_decisions WHERE tenant_id=$1", tenant)
            await admin.close()
            await pool.close()

    asyncio.run(case())


def test_e03_historical_event_visibility_keeps_dispatch_scope():
    from api import farm_scope
    from api.routers.decision_dispatch import ON_VISIBLE_DISPATCH

    sql = farm_scope._seen()["dispatch_decision"]
    assert ON_VISIBLE_DISPATCH in sql and "WHERE decision_id = $1" in sql
    assert "FOR UPDATE" not in sql
