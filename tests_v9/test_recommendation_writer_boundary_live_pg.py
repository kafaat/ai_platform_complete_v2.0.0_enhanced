"""Exercise platform issuance across the outcome writer boundary and a real claim race.

Only the transport to decision-service is simulated. No deployment switches change.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from live_connection import rolled_back_connection

pytestmark = [pytest.mark.integration, pytest.mark.security]

_POST = "/api/v1/recommendations"
_REMOTE = "decision_service_sor"


@pytest.fixture
def platform(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs a migrated TEST_DATABASE_URL")
    pytest.importorskip("asyncpg")
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    from shared.ai.recommendation_runtime import flags

    monkeypatch.setattr(flags, "ENABLE_RUNTIME_PIPELINE_CONSUMER", False)


@asynccontextmanager
async def _client(monkeypatch, tenant, db, pool):
    from api import platform_runtime
    from api.routers import recommendations as rec
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    farm, field, season = (uuid4().hex for _ in range(3))
    await db.execute(
        "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,'owner')", farm, tenant
    )
    await db.execute(
        """INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha,crop)
           VALUES($1,$2::uuid,$3,'test',2,'wheat')""",
        field,
        tenant,
        farm,
    )
    await db.execute(
        """INSERT INTO seasons(season_id,tenant_id,field_id,crops,sowing_date,status)
           VALUES($1,$2::uuid,$3,'["wheat"]',CURRENT_DATE-30,'active')""",
        season,
        tenant,
        field,
    )
    monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
    actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
    app = FastAPI()
    app.include_router(rec.router)
    for route in rec.router.routes:
        for dep in route.dependant.dependencies:
            if dep.name == "user":
                app.dependency_overrides[dep.call] = lambda: actor
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, actor, {"field_id": field, "farm_id": farm, "crop": "wheat"}, season


@pytest.mark.parametrize("effective", ["shadow", "platform_sor", _REMOTE])
def test_issuance_stays_local_and_pending_feedback_never_trains(platform, monkeypatch, effective):
    from api import decision_sor_mode as switches

    # Ask for cutover with and without its last gate. Only this module sees synthetic values.
    settings = {"SAHOOL_DECISION_WRITE_MODE": "shadow" if effective == "shadow" else _REMOTE}
    monkeypatch.setattr(switches, "os", SimpleNamespace(getenv=settings.get))
    for gate in switches.get_platform_decision_sor_mode().missing_gates:
        settings[gate] = "true"
    if effective == "platform_sor":
        settings.pop("DECISION_SERVICE_PRODUCTION_CUTOVER_APPROVED")
    mode = switches.get_platform_decision_sor_mode()
    assert mode.effective_mode == effective
    assert "recommendations" not in switches.DECISION_SOR_TABLES
    assert "recommendation_outcomes" in switches.DECISION_SOR_TABLES
    asyncio.run(_pending(monkeypatch, effective))


async def _pending(monkeypatch, effective):
    from api.routers import learning
    from api.routers import recommendations as rec

    tenant = str(uuid4())
    bridge = AsyncMock()
    monkeypatch.setattr(rec, "_mirror_recommendation_outcome_to_service", bridge)
    async with rolled_back_connection() as conn:
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        async with _client(monkeypatch, tenant, conn, conn) as (client, actor, body, season):
            issue = await client.post(
                _POST + "/for-field", json=body, headers={"Idempotency-Key": str(uuid4())}
            )
            assert issue.status_code == 200 and issue.json()["persisted"] is True, issue.text
            rid = issue.json()["rec_id"]
            assert (
                await conn.fetchval(
                    "SELECT count(*) FROM recommendations WHERE rec_id=$1 AND tenant_id=$2::uuid",
                    rid,
                    tenant,
                )
                == 1
            )
            key = str(uuid4())

            async def feedback(**extra):
                return await client.post(
                    _POST + "/outcomes",
                    json={**body, "recommendation_id": rid, **extra},
                    headers={"Idempotency-Key": key},
                )

            assert (await feedback(season_id=uuid4().hex)).status_code == 422
            bridge.assert_not_awaited()
            ack = {"authoritative": True, "persisted": True, "outcome_id": 77}
            if effective == _REMOTE:
                bridge.side_effect = [
                    {"authoritative": False, "persisted": True, "outcome_id": 77},
                    {"authoritative": True, "persisted": False, "outcome_id": 77},
                    {"authoritative": True, "persisted": True},
                    ack,
                    {**ack, "replayed": True},
                ]
                for _ in range(3):
                    refused = await feedback()
                    assert refused.status_code == 503, refused.text
            elif effective == "shadow":
                bridge.side_effect = TimeoutError("unavailable mirror")
            else:
                bridge.return_value = ack  # a mirror's self-assertion cannot confer authority

            first, replay = await feedback(), await feedback()
            assert first.status_code == replay.status_code == 201, (first.text, replay.text)
            for call in bridge.await_args_list:
                payload = call.args[0]
                assert call.kwargs["tenant_id"] == tenant
                assert payload["outcome"] == "pending" and payload["idempotency_key"] == key
                assert payload["recommendation_id"] == rid and payload["season_id"] == season
                assert payload["metadata"]["actual_yield_t_ha"] is None
            local = await conn.fetch(
                """SELECT outcome_id,season_id,actual_yield_t_ha FROM recommendation_outcomes
                   WHERE tenant_id=$1::uuid AND recommendation_id=$2""",
                tenant,
                rid,
            )
            claims = await conn.fetchval(
                "SELECT count(*) FROM commands WHERE command_id=$1::uuid", key
            )
            if effective == _REMOTE:
                assert bridge.await_count == 5 and not local and claims == 0
                assert first.json()["authoritative_store"] == "decision-service"
                assert first.json()["outcome_id"] == replay.json()["outcome_id"] == 77
                assert replay.json()["replayed"] is True
            else:
                assert bridge.await_count == 1 and claims == 1
                assert first.json()["authoritative_store"] == "sahool-platform"
                assert first.json() == replay.json()
                assert [tuple(row) for row in local] == [(first.json()["outcome_id"], season, None)]

            status = await learning.learning_activation_status(user=actor)
            assert status["schema_ready"] and status["completed_outcomes"] == 0
            assert not status["can_activate"]
            assert await learning._read_prediction_outcomes(actor, "wheat") == []


def test_two_connections_claim_one_issuance_and_one_outbox_event(platform, monkeypatch):
    if not os.getenv("TEST_DATABASE_ADMIN_URL"):
        pytest.skip("needs TEST_DATABASE_ADMIN_URL to seed and clean a committed fixture")
    asyncio.run(_race(monkeypatch))


async def _race(monkeypatch):
    import asyncpg
    from api.command_store import CommandStore

    tenant, key = str(uuid4()), str(uuid4())
    ready = asyncio.Barrier(2)
    insert = CommandStore.insert

    async def together(store, command):
        await asyncio.wait_for(ready.wait(), timeout=15)
        return await insert(store, command)

    async with asyncpg.create_pool(os.environ["TEST_DATABASE_URL"], min_size=2, max_size=2) as pool:
        assert not await pool.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        )
        admin = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"])
        try:
            async with _client(monkeypatch, tenant, admin, pool) as (client, _, body, _):

                async def issue():
                    return await client.post(
                        _POST + "/for-field", json=body, headers={"Idempotency-Key": key}
                    )

                with monkeypatch.context() as race:
                    race.setattr(CommandStore, "insert", together)
                    async with asyncio.TaskGroup() as group:
                        attempts = [group.create_task(issue()) for _ in range(2)]
                one, two = (task.result() for task in attempts)
                assert one.status_code == two.status_code == 200, (one.text, two.text)
                assert one.json() == two.json() and one.json()["persisted"]
                # Same HTTP payload and actor, but the stored field has changed since commit.
                await admin.execute(
                    "UPDATE fields SET area_ha=3 WHERE tenant_id=$1::uuid AND field_id=$2",
                    tenant,
                    body["field_id"],
                )
                stale = await issue()
                assert stale.status_code == 409, stale.text
                assert stale.json()["detail"]["reason"] == "payload_mismatch"
                assert tuple(
                    await admin.fetchrow(
                        """SELECT ARRAY(SELECT rec_id FROM recommendations WHERE tenant_id=$1::uuid),
                              ARRAY(SELECT entity_id FROM events JOIN event_outbox USING(event_id)
                                    WHERE tenant_id=$1::uuid AND event_type='recommendation.created'),
                              ARRAY(SELECT status FROM commands WHERE command_id=$2::uuid)""",
                        tenant,
                        key,
                    )
                ) == ([one.json()["rec_id"]], [one.json()["rec_id"]], ["succeeded"])
        finally:
            try:
                async with admin.transaction():
                    await admin.execute("SET LOCAL session_replication_role = replica")
                    await admin.execute(
                        """DELETE FROM event_outbox USING events
                           WHERE event_outbox.event_id=events.event_id AND events.tenant_id=$1::uuid""",
                        tenant,
                    )
                    for table in (
                        "events",
                        "commands",
                        "recommendations",
                        "seasons",
                        "fields",
                        "farms",
                    ):
                        await admin.execute(f"DELETE FROM {table} WHERE tenant_id=$1::uuid", tenant)
            finally:
                await admin.close()
