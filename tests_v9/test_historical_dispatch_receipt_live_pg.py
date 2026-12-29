"""E03: legacy rows only. No producer, notification provider or device is started."""
import asyncio
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sahool-platform"))
pytestmark = pytest.mark.integration


def test_e03_claim_history_exactly_once_without_claiming_delivery(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL") or not os.getenv("TEST_DATABASE_ADMIN_URL"):
        pytest.skip("requires disposable PostgreSQL")
    import asyncpg
    from fastapi import HTTPException
    from api import platform_runtime
    from api.routers import decision_dispatch as router
    from core.canonical_schemas import UserRole, UserSchema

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
                str(uuid4()), tenant,
            )
            with monkeypatch.context() as patch:
                patch.setattr(router, "get_platform_decision_sor_mode",
                              lambda: SimpleNamespace(platform_writes_required=False))
                history = await router.list_dispatch_queue(limit=1, user=user)
                assert history["legacy_writes_retired"] and history["count"] == 1
                with pytest.raises(HTTPException) as refusal:
                    await consume()
                assert refusal.value.status_code == 409
            with pytest.raises(HTTPException) as unsupported:
                await consume("unavailable")
            assert unsupported.value.status_code == 422
            first, second = await asyncio.gather(consume(), consume())
            assert sorted([first["consumed"], second["consumed"]]) == [0, 1]
            assert {first["delivery_status"], second["delivery_status"]} == {"empty", "prepared_only"}
            assert not first["device_dispatched"] and not second["device_dispatched"]
            notification, = first["notifications"] + second["notifications"]
            assert notification["requires_human_action"] and notification["channel"] == "sms"
            assert not (await router.list_dispatch_queue(limit=1, user=user))["count"]
        finally:
            await admin.execute("DELETE FROM dispatch_decisions WHERE tenant_id=$1", tenant)
            await admin.close()
            await pool.close()

    asyncio.run(case())
