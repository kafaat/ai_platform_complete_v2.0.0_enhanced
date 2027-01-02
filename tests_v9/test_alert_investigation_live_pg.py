"""HTTP lifecycle on a disposable transaction with active tenant RLS."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration


class _TransactionPool:
    """Bind the router to one live PostgreSQL transaction, rolled back after all requests."""

    def __init__(self, connection):
        self.connection = connection

    @asynccontextmanager
    async def acquire(self):
        assert self.connection.is_in_transaction()
        assert await self.connection.fetchval("SELECT row_security_active('alert_investigations')")
        yield self.connection


def test_investigation_privacy_replay_review_and_appeal(monkeypatch):
    import asyncpg
    import httpx

    sys_path = Path(__file__).resolve().parents[1] / "services/sahool-platform"
    monkeypatch.syspath_prepend(str(sys_path))
    from api import main, platform_runtime
    from core.canonical_schemas import UserRole, UserSchema

    async def run():
        dsn = os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv("TEST_DATABASE_URL")
        if not dsn:
            if os.getenv("CI"):
                pytest.fail("live alert test requires a migrated database")
            pytest.skip("requires TEST_DATABASE_ADMIN_URL")
        db = await asyncpg.connect(dsn)
        tx = db.transaction()
        await tx.start()
        try:
            role = "inv_case_" + uuid4().hex[:10]
            tenant = str(uuid4())
            alert, doc = uuid4().hex, uuid4().hex
            await db.execute(
                """INSERT INTO alerts(alert_id,tenant_id,alert_type,severity)
                                VALUES($1,$2,'other','critical')""",
                alert,
                tenant,
            )
            await db.execute(
                """INSERT INTO documents(doc_id,tenant_id,category,title,storage_ref)
                                VALUES($1,$2,'lab_result','case','proof')""",
                doc,
                tenant,
            )
            if await db.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
            ):
                await db.execute(
                    f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                    f'GRANT USAGE ON SCHEMA public TO "{role}";'
                    f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}";'
                    f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
                    f'SET LOCAL ROLE "{role}"'
                )
            assert await db.fetchval("SELECT row_security_active('alert_investigations')")

            monkeypatch.setattr(platform_runtime, "_DB_POOL", _TransactionPool(db))
            actor = UserSchema(
                user_id="reporter", tenant_id=tenant, role=UserRole.OWNER, name_ar="مالك"
            )
            monkeypatch.setitem(main.app.dependency_overrides, main.get_current_user, lambda: actor)
            base = "/api/v1/alerts"
            query = {"investigation_for": alert}
            entry = {
                "event_id": str(uuid4()),
                "action": "open",
                "expected_revision": 0,
                "note": "private case note",
                "doc_id": doc,
                "doc_version": 1,
            }
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="http://lab"
            ) as client:

                async def submit(expected, **overrides):
                    res = await client.patch(
                        f"{base}/{alert}/acknowledge", json={**entry, **overrides}
                    )
                    assert res.status_code == expected, res.text
                    return res.json()

                invalid = await client.get(base, params={"investigation_for": " "})
                assert invalid.status_code == 422
                assert invalid.json()["detail"] == "invalid_alert_id"
                await submit(422, doc_version=2)
                transition = await submit(409, action="appeal")
                assert transition["detail"] == "alert_investigation_transition"
                first = await submit(200)
                assert first["investigation"][0]["actor_id"] == "reporter"
                assert await submit(200) == first
                await submit(409, note="changed")
                assert entry["note"] not in (await client.get(base)).text
                actor = replace(actor, role=UserRole.MANAGER)
                assert (await client.get(base, params=query)).status_code == 403
                await submit(403)
                actor = replace(actor, role=UserRole.OWNER, tenant_id=str(uuid4()))
                assert (await client.get(base, params=query)).json() == []
                await submit(404)
                actor = replace(actor, tenant_id=tenant)
                entry.update(action="confirm", event_id=str(uuid4()), expected_revision=1)
                await submit(403)
                actor = replace(actor, user_id="investigator")
                await submit(200)
                actor = replace(actor, user_id="reporter")
                entry.update(action="appeal", event_id=str(uuid4()), expected_revision=2)
                await submit(200)
                entry.update(action="reverse", event_id=str(uuid4()), expected_revision=3)
                await submit(403)
                actor = replace(actor, user_id="investigator")
                await submit(403)
                actor = replace(actor, user_id="reviewer")
                await db.execute(
                    "UPDATE documents SET storage_ref='replacement' WHERE doc_id=$1", doc
                )
                await submit(409)
                await db.execute("UPDATE documents SET storage_ref='proof' WHERE doc_id=$1", doc)
                assert len((await submit(200))["investigation"]) == 4
                res = await client.get(base, params=query)
                assert "no-store" in res.headers["cache-control"]
                assert [r["action"] for r in res.json()[0]["investigation"]] == [
                    "open",
                    "confirm",
                    "appeal",
                    "reverse",
                ]
                async with platform_runtime.tenant_connection(actor) as conn:
                    assert (
                        await conn.execute(
                            "UPDATE alerts SET status='resolved' WHERE alert_id=$1", alert
                        )
                        == "UPDATE 1"
                    )
                replayed = await submit(200)
                assert replayed["status"] == "resolved"
                assert len(replayed["investigation"]) == 4
                with pytest.raises(asyncpg.PostgresError, match="alert_investigation_immutable"):
                    async with db.transaction():
                        await db.execute(
                            "DELETE FROM alert_investigations WHERE tenant_id=$1", tenant
                        )
        finally:
            await tx.rollback()
            await db.close()

    asyncio.run(run())
