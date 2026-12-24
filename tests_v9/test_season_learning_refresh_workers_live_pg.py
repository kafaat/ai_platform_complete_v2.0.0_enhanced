"""Role separation, bounded refresh work and fault recovery against the migrated schema."""

from __future__ import annotations

import asyncio
import importlib
import os
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security]


def _exercise(case, monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    required = os.getenv("GOVERNED_LEARNING_REVIEW_CERTIFICATION_REQUIRED") == "1"
    dsn = os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv("TEST_DATABASE_URL")
    if not dsn and not required:
        pytest.skip("needs migrated review DB with an admin role")
    assert dsn, "GOVERNED_LEARNING_REVIEW_CERTIFICATION_REQUIRED requires a review DB"
    asyncpg = importlib.import_module("asyncpg") if required else pytest.importorskip("asyncpg")

    async def run():
        conn = await asyncpg.connect(dsn, timeout=5)
        tx = conn.transaction()
        try:
            await tx.start()
            if not await conn.fetchval(
                "SELECT (rolcreaterole OR rolsuper) AND (rolbypassrls OR rolsuper) "
                "FROM pg_roles WHERE rolname=current_user"
            ):
                if required:
                    pytest.fail("set TEST_DATABASE_ADMIN_URL to a role able to create test roles")
                pytest.skip("needs TEST_DATABASE_ADMIN_URL for throwaway roles")
            tenant = str(uuid4())
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
            await case(conn, tenant, monkeypatch)
        finally:
            await tx.rollback()
            await conn.close()

    asyncio.run(run())


async def _write(conn, tenant, n, *, actual=4.2):
    await conn.execute(
        """INSERT INTO recommendation_outcomes
           (tenant_id,field_id,farm_id,season_id,crop,recommendation_id,
            predicted_yield_t_ha,actual_yield_t_ha,accepted,matured_within_lag)
           VALUES ($1,$2,$3,$4,'wheat',$5,4,$6,true,$6::numeric IS NOT NULL)""",
        tenant,
        f"field-{n}",
        f"farm-{n}",
        f"ss-{n}",
        f"rec-{n}",
        actual,
    )


async def _close(conn, tenant, n):
    from api.learning_feedback import process_season_closed_event

    return await process_season_closed_event(
        conn,
        event_id=str(uuid4()),
        tenant_id=tenant,
        field_id=f"field-{n}",
        season_id=f"ss-{n}",
        minimum_outcomes=1,
    )


def test_decision_writer_needs_no_access_to_review_queue(monkeypatch):
    _exercise(_decision_writer, monkeypatch)


async def _decision_writer(conn, tenant, _):
    from api.learning_feedback import process_pending_season_refresh

    await _close(conn, tenant, 1)
    role = f"decision_{uuid4().hex}"
    await conn.execute(
        f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
        f'GRANT USAGE ON SCHEMA public TO "{role}";'
        f'GRANT INSERT ON recommendation_outcomes TO "{role}";'
        f'GRANT USAGE ON SEQUENCE recommendation_outcomes_outcome_id_seq TO "{role}";'
        f'SET LOCAL ROLE "{role}"'
    )
    assert not await conn.fetchval(
        "SELECT has_table_privilege('season_learning_refresh_requests','UPDATE')"
    )
    await _write(conn, tenant, 1)
    await conn.execute("RESET ROLE")
    refreshed = await process_pending_season_refresh(conn, tenant_id=tenant)
    assert refreshed["status"] == "review_ready"
    assert refreshed["evaluation"]["outcome_count"] == 1


def test_feedback_does_not_suspend_peer_reviews_or_leave_empty_cursors(monkeypatch):
    _exercise(_fanout, monkeypatch)


async def _fanout(conn, tenant, _):
    from api.learning_feedback import list_pending_learning_proposals

    role = f"review_{uuid4().hex}"
    await conn.execute(
        f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
        f'GRANT USAGE ON SCHEMA public TO "{role}";'
        f'GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO "{role}";'
        f'GRANT DELETE ON recommendation_outcomes TO "{role}";'
        f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
        f'SET LOCAL ROLE "{role}"'
    )
    for n in range(10):
        await _write(conn, tenant, n)
    for n in range(10):
        assert (await _close(conn, tenant, n))["status"] == "review_ready"

    async def count():
        items = await list_pending_learning_proposals(conn, kind="model_promotion", limit=20)
        return len(items)

    assert await count() == 10
    await _write(conn, tenant, 12, actual=None)
    assert await count() == 10
    await conn.execute(
        """UPDATE recommendation_outcomes SET accepted=false
           WHERE tenant_id=$1 AND recommendation_id='rec-12'""",
        tenant,
    )
    await conn.execute(
        "DELETE FROM recommendation_outcomes WHERE tenant_id=$1 AND recommendation_id='rec-12'",
        tenant,
    )
    assert await count() == 10
    assert not await conn.fetchval(
        "SELECT EXISTS(SELECT FROM season_learning_refresh_requests "
        "WHERE tenant_id=$1 AND latest_learning_digest IS NULL)",
        tenant,
    )
    await _write(conn, tenant, 13)
    assert await count() == 0
    await conn.execute(
        "DELETE FROM recommendation_outcomes WHERE tenant_id=$1 AND recommendation_id='rec-13'",
        tenant,
    )
    assert not await conn.fetchval(
        "SELECT EXISTS(SELECT FROM season_learning_refresh_requests "
        "WHERE tenant_id=$1 AND latest_learning_digest IS NULL)",
        tenant,
    )
    await conn.execute("RESET ROLE")


def test_failed_oldest_request_moves_back_and_the_next_requests_commit(monkeypatch):
    _exercise(_deferred, monkeypatch)


async def _deferred(conn, tenant, monkeypatch):
    from api import learning_feedback, platform_runtime, scheduler

    for n in range(4):
        await _close(conn, tenant, n)
        await _write(conn, tenant, n)
    sql = """SELECT request_id,field_id,queued_at FROM season_learning_refresh_requests
             WHERE tenant_id=$1 AND request_id IS NOT NULL ORDER BY queued_at, request_id"""
    before = await conn.fetch(sql, tenant)
    assert len(before) == 4
    failed = before[0]

    class Jobs:
        @asynccontextmanager
        async def acquire(self):
            yield self

        async def fetch(self, query):
            # Scope discovery to this test's tenant, even in a shared test DB.
            return await conn.fetch(
                query.replace("WHERE request_id", "WHERE tenant_id=$1 AND request_id"), tenant
            )

    @asynccontextmanager
    async def transaction(user):
        assert str(user.tenant_id) == tenant
        async with conn.transaction():
            yield conn

    close = learning_feedback.process_season_closed_event
    attempts = []

    async def fail_once(db, **kwargs):
        attempts.append(kwargs["field_id"])
        result = await close(db, **kwargs)
        if kwargs["field_id"] == failed["field_id"]:
            # Fail after projection, forcing a database savepoint rollback.
            await db.execute("SELECT 1 / 0")
        return result

    monkeypatch.setattr(platform_runtime, "tenant_connection", transaction)
    monkeypatch.setattr(learning_feedback, "process_season_closed_event", fail_once)
    with pytest.raises(RuntimeError, match="season learning refresh deferred"):
        await scheduler.run_season_learning_refresh(Jobs())
    after = await conn.fetch(sql, tenant)
    assert [row["request_id"] for row in after] == [failed["request_id"]]
    assert after[0]["queued_at"] > before[-1]["queued_at"]
    assert attempts.count(failed["field_id"]) == 1
    monkeypatch.setattr(learning_feedback, "process_season_closed_event", close)
    assert await scheduler.run_season_learning_refresh(Jobs()) == 1
    assert not await conn.fetch(sql, tenant)
