"""The command, recommendation and its outbox event share one RLS transaction."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from live_connection import rolled_back_connection

pytestmark = [pytest.mark.integration, pytest.mark.security]


@pytest.mark.parametrize("suffix", ["", "/for-field"], ids=["direct", "for-field"])
def test_keyed_issuance_rolls_back_then_replays_only_for_the_original_actor(monkeypatch, suffix):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs a migrated TEST_DATABASE_URL")
    pytest.importorskip("asyncpg")
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "platform_sor")
    asyncio.run(_exercise(monkeypatch, suffix))


async def _exercise(monkeypatch, suffix):
    from api import platform_runtime
    from api.event_bus import EventBus, EventType
    from api.routers import recommendations as rec
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from shared.ai.recommendation_runtime import flags

    tenant, key = str(uuid4()), str(uuid4())
    farm, field, season = uuid4().hex, uuid4().hex, uuid4().hex
    actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
    body = {"farm_id": farm, "field_id": field, "crop": "wheat"}
    if not suffix:
        body.update(tenant_id=tenant, validation={"quality_grade": "READY"})
    path = "/api/v1/recommendations" + suffix
    app = FastAPI()
    app.include_router(rec.router)
    for route in rec.router.routes:
        for dep in route.dependant.dependencies:
            if dep.name == "user":
                app.dependency_overrides[dep.call] = lambda: actor

    monkeypatch.setattr(flags, "ENABLE_RUNTIME_PIPELINE_CONSUMER", False)
    decide = Mock(wraps=rec.handle_recommendation_request)
    monkeypatch.setattr(rec, "handle_recommendation_request", decide)
    emit = EventBus.emit
    emitted = []

    async def fail_first_after_outbox(self, **kwargs):
        result = await emit(self, **kwargs)
        if kwargs["event_type"] == EventType.RECOMMENDATION_CREATED:
            emitted.append(kwargs["entity_id"])
            if len(emitted) == 1:
                raise RuntimeError("simulated failure after outbox write")
        return result

    monkeypatch.setattr(EventBus, "emit", fail_first_after_outbox)
    async with rolled_back_connection() as conn:
        monkeypatch.setattr(platform_runtime, "_DB_POOL", conn)
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await conn.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES ($1,$2::uuid,'test')", farm, tenant
        )
        await conn.execute(
            """INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha,crop)
               VALUES ($1,$2::uuid,$3,'test',2,'wheat')""",
            field,
            tenant,
            farm,
        )
        await conn.execute(
            """INSERT INTO seasons(season_id,tenant_id,field_id,crops,sowing_date,status)
               VALUES ($1,$2::uuid,$3,'["wheat"]',CURRENT_DATE-30,'active')""",
            season,
            tenant,
            field,
        )

        async def stored():
            return tuple(
                await conn.fetchrow(
                    """WITH issued AS (
                     SELECT event_id,entity_id FROM events
                     WHERE tenant_id=$1::uuid AND event_type='recommendation.created'
                   )
                   SELECT ARRAY(SELECT status FROM commands WHERE command_id=$2::uuid),
                          ARRAY(SELECT rec_id FROM recommendations WHERE tenant_id=$1::uuid),
                          ARRAY(SELECT entity_id FROM issued),
                          ARRAY(SELECT entity_id FROM issued JOIN event_outbox USING(event_id))""",
                    tenant,
                    key,
                )
            )

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Idempotency-Key": key},
        ) as client:
            failed = await client.post(path, json=body)
            assert failed.status_code == 503, failed.text
            assert len(emitted) == 1
            assert await stored() == ([], [], [], [])

            issued = await client.post(path, json=body)
            assert issued.status_code == 200, issued.text
            result = issued.json()
            assert result["persisted"] is True and result["season_id"] == season
            rid = result["rec_id"]
            assert emitted[1:] == [rid]
            expected = (["succeeded"], [rid], [rid], [rid])
            assert await stored() == expected

            replay = await client.post(path, json=body)
            assert replay.status_code == 200 and replay.json() == result, replay.text
            changed = await client.post(path, json={**body, "current_indicators": {"ndvi": 0.4}})
            assert changed.status_code == 409, changed.text
            assert changed.json()["detail"]["reason"] == "payload_mismatch"

            actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "other owner")
            denied = await client.post(path, json=body)
            assert denied.status_code == 409, denied.text
            assert denied.json()["detail"]["reason"] == "payload_mismatch"
            assert rid not in denied.text
            assert decide.call_count == 2
            assert await stored() == expected


@pytest.mark.asyncio
async def test_optional_owner_timeouts_keep_independent_inputs_and_denials_abort(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs a migrated TEST_DATABASE_URL")
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    import json

    import asyncpg
    from api import field_readiness as recommendation_evidence
    from api import persisted_canonical_repositories as owners
    from api import platform_runtime
    from api.api_models import RecommendationRequest
    from api.routers import recommendations
    from core.canonical_schemas import UserRole, UserSchema

    from shared.ai.recommendation_runtime import flags

    tenant = str(uuid4())
    farm, field, season = uuid4().hex, uuid4().hex, uuid4().hex
    user = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
    req = RecommendationRequest(
        tenant_id=tenant,
        farm_id=farm,
        field_id=field,
        crop="wheat",
        validation={"quality_grade": "HIGH", "blocking_observables": []},
    )

    async def timeout(conn, *args, **kwargs):
        await conn.execute("DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = '57014'; END $$")

    async def denied(conn, *args, **kwargs):
        await conn.execute("DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = '42501'; END $$")

    monkeypatch.setattr(flags, "ENABLE_RUNTIME_PIPELINE_CONSUMER", False)
    monkeypatch.setattr(owners, "load_nutrient_ledger", timeout)
    monkeypatch.setattr(recommendation_evidence, "_current_salinity_proof", timeout)
    async with rolled_back_connection() as conn:
        monkeypatch.setattr(platform_runtime, "_DB_POOL", conn)
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await conn.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES ($1,$2::uuid,'test')", farm, tenant
        )
        await conn.execute(
            """INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha,crop)
               VALUES ($1,$2::uuid,$3,'test',2,'wheat')""",
            field,
            tenant,
            farm,
        )
        await conn.execute(
            """INSERT INTO seasons(season_id,tenant_id,field_id,crops,cultivar,sowing_date,status)
               VALUES ($1,$2::uuid,$3,'["wheat"]','Saba',CURRENT_DATE-30,'active')""",
            season,
            tenant,
            field,
        )
        reply = await recommendations.recommendations(req, user=user, idem=str(uuid4()))
        data = json.loads(reply.body)
        assert data["persisted"] and data["requires_review"]
        assert data["recommendation"]["quality_grade"] == "BLOCKED"
        state = data["evidence_status"]
        assert state["unavailable"] == ["nutrients_unavailable", "water_quality_unavailable"]
        assert "I3" in state["blocking"]
        # Harvest yield now has a measurement path, but this season has no harvest.
        assert "G1" in state["missing"] and "G1" not in state["unsupported"]
        assert not {"O1", "O2", "O5"}.intersection(state["missing"])
        snapshot = await conn.fetchval(
            "SELECT provenance->'input_snapshot'->'canonical_agronomic_context' FROM recommendations WHERE rec_id=$1",
            data["rec_id"],
        )
        if isinstance(snapshot, str):
            snapshot = json.loads(snapshot)
        assert snapshot["observations"]["O1"] == season
        assert snapshot["snapshot_id"] == data["snapshot_id"]
        assert snapshot["limitations"] == state["unavailable"]
        monkeypatch.setattr(owners, "load_nutrient_ledger", denied)
        key = str(uuid4())
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await recommendations.recommendations(req, user=user, idem=key)
        assert not await conn.fetchval("SELECT 1 FROM commands WHERE command_id=$1::uuid", key)


@pytest.mark.asyncio
async def test_direct_without_farm_or_certificate_rechecks_scope_after_command_wait(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs a migrated TEST_DATABASE_URL")
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    from api import platform_runtime
    from api.command_store import CommandStore
    from api.routers import recommendations
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from shared.ai.recommendation_runtime import flags

    monkeypatch.setattr(flags, "ENABLE_RUNTIME_PIPELINE_CONSUMER", False)
    tenant = str(uuid4())
    farm, field = uuid4().hex, uuid4().hex
    actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
    app = FastAPI()
    app.include_router(recommendations.router)
    for route in recommendations.router.routes:
        for dep in route.dependant.dependencies:
            if dep.name == "user":
                app.dependency_overrides[dep.call] = lambda: actor

    async with rolled_back_connection() as db:
        monkeypatch.setattr(platform_runtime, "_DB_POOL", db)
        await db.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES ($1,$2::uuid,'test')", farm, tenant
        )
        await db.execute(
            """INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha,crop)
               VALUES ($1,$2::uuid,$3,'test',2,'wheat')""",
            field,
            tenant,
            farm,
        )
        body = dict(tenant_id=tenant, field_id=field, crop="wheat")
        headers = {"Idempotency-Key": str(uuid4())}
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client:
            path = "/api/v1/recommendations"
            first = await client.post(path, json=body)
            assert first.status_code == 200, first.text
            data = first.json()
            assert data["persisted"] and data["recommendation"]["quality_grade"] == "BLOCKED"
            assert (
                await db.fetchval(
                    "SELECT farm_id FROM recommendations WHERE rec_id=$1", data["rec_id"]
                )
                == farm
            )
            assert (await client.post(path, json=body)).json() == data
            get = CommandStore.get

            async def changed_while_waiting(self, command_id):
                record = await get(self, command_id)
                await db.execute("UPDATE fields SET area_ha=3 WHERE field_id=$1", field)
                return record

            monkeypatch.setattr(CommandStore, "get", changed_while_waiting)
            response = await client.post(path, json=body)
            assert (
                response.status_code == 409 and response.json()["detail"] == "field_context_changed"
            )
            assert data["rec_id"] not in response.text


@pytest.mark.asyncio
async def test_issued_observations_require_approved_whole_field_methods_and_one_sample(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs a migrated TEST_DATABASE_URL")
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    import json
    from datetime import UTC, datetime, timedelta

    from api import field_readiness as recommendation_evidence
    from api import platform_runtime
    from api.api_models import RecommendationRequest
    from api.routers import recommendations
    from core.canonical_schemas import UserRole, UserSchema

    from shared.ai.recommendation_runtime import flags
    from tests_v9.test_support.lab_samples_pg import seed_sample

    tenant = str(uuid4())
    farm, field, season = uuid4().hex, uuid4().hex, uuid4().hex
    user = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
    req = RecommendationRequest(tenant_id=tenant, farm_id=farm, field_id=field, crop="wheat")
    monkeypatch.setattr(flags, "ENABLE_RUNTIME_PIPELINE_CONSUMER", False)
    async with rolled_back_connection() as conn:
        monkeypatch.setattr(platform_runtime, "_DB_POOL", conn)
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await conn.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES ($1,$2::uuid,'test')", farm, tenant
        )
        await conn.execute(
            """INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha,crop)
            VALUES ($1,$2::uuid,$3,'test',2,'wheat')""",
            field,
            tenant,
            farm,
        )
        await conn.execute(
            """INSERT INTO seasons(season_id,tenant_id,field_id,crops,cultivar,sowing_date,status)
            VALUES ($1,$2::uuid,$3,'["wheat"]','Saba',CURRENT_DATE-30,'active')""",
            season,
            tenant,
            field,
        )
        today = datetime.now(UTC).date()

        async def sample(age, *rows):
            return await seed_sample(
                conn,
                tenant=tenant,
                field=field,
                status="approved",
                sampled_on=today - timedelta(days=age),
                results=rows,
            )

        async def issue():
            reply = await recommendations.recommendations(req, user=user, idem=str(uuid4()))
            data = json.loads(reply.body)
            assert reply.status_code == 200 and data["persisted"] and data["requires_review"]
            snapshot = await conn.fetchval(
                "SELECT provenance->'input_snapshot'->'canonical_agronomic_context' FROM recommendations WHERE rec_id=$1",
                data["rec_id"],
            )
            if isinstance(snapshot, str):
                snapshot = json.loads(snapshot)
            assert data["eligibility_id"] == snapshot["eligibility_id"]
            return data, snapshot["observations"]

        _, results = await sample(
            10,
            ("ec_dsm", 0, "dS/m", "saturated_paste", "approved"),
            ("ph", 7, "1", "lab", "approved"),
            ("organic_matter_pct", 1.4, "%", "Walkley-Black", "approved"),
            ("sand_pct", 40, "%", "hydrometer", "approved"),
            ("silt_pct", 40, "%", "hydrometer", "approved"),
            ("clay_pct", 20, "%", "hydrometer", "approved"),
        )
        await sample(8, ("ph", 9, "1", "lab", "unreviewed"))
        first, refs = await issue()
        assert refs["S3"] == results["ec_dsm"] and refs["S4"] == results["ph"]
        assert refs["S7"] == results["organic_matter_pct"]
        assert refs["S8"].split(",") == [results[t] for t in ("sand_pct", "silt_pct", "clay_pct")]
        await sample(
            6,
            ("sand_pct", 40, "%", "hydrometer", "approved"),
            ("ph", 7, "mg/kg", "lab", "approved"),
        )
        second, refs = await issue()
        assert first["eligibility_id"] != second["eligibility_id"]
        assert "S8" in second["evidence_status"]["missing"]
        assert "S4" in second["evidence_status"]["blocking"]
        assert "S3" in refs and "S7" in refs and "S8" not in refs

        async def timeout(*args, **kwargs):
            raise TimeoutError

        monkeypatch.setattr(recommendation_evidence, "approved_soil_percentages", timeout)
        third, refs = await issue()
        assert "soil_percentages_unavailable" in third["evidence_status"]["unavailable"]
        assert "S7" not in refs and "S3" in refs

        async def wrong_field(*args, **kwargs):
            return {"ph": {"field_id": "foreign-field", "available": False}}

        from fastapi import HTTPException

        monkeypatch.setattr(recommendation_evidence, "approved_soil_percentages", wrong_field)
        key = str(uuid4())
        with pytest.raises(HTTPException) as refusal:
            await recommendations.recommendations(req, user=user, idem=key)
        assert refusal.value.status_code == 409 and refusal.value.detail == "field_context_changed"
        assert not await conn.fetchval("SELECT 1 FROM commands WHERE command_id=$1::uuid", key)
