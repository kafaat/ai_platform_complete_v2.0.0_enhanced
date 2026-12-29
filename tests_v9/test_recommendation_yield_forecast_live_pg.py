"""Actual issuance, immutable historical harvest evidence, feedback and learning under RLS.

Uses a migrated test database, a synthetic owner and in-process ASGI. Only the harvest
clock is advanced to exercise the real wheat maturity window without waiting a season.
"""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from live_connection import LiveConnection

pytestmark = [pytest.mark.integration, pytest.mark.security]


def test_forecast_issuance_through_weighed_harvest_and_evaluation(monkeypatch, tmp_path):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs migrated TEST_DATABASE_URL through v333")
    asyncpg = pytest.importorskip("asyncpg")
    platform = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
    if str(platform) not in sys.path:
        sys.path.insert(0, str(platform))
    monkeypatch.setenv("SAHOOL_TENANT_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("SAHOOL_DECISION_WRITE_MODE", "platform_sor")
    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "false")
    asyncio.run(_scenario(asyncpg, monkeypatch, _exercise))


def test_the_guarded_routes_ask_the_owners_and_never_fall_back(monkeypatch, tmp_path):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs migrated TEST_DATABASE_URL")
    asyncpg = pytest.importorskip("asyncpg")
    platform = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
    if str(platform) not in sys.path:
        sys.path.insert(0, str(platform))
    monkeypatch.setenv("SAHOOL_TENANT_DATA_ROOT", str(tmp_path))
    asyncio.run(_scenario(asyncpg, monkeypatch, _guarded))


async def _scenario(asyncpg, monkeypatch, exercise):
    conn = await asyncpg.connect(os.environ["TEST_DATABASE_URL"], timeout=5)
    transaction = conn.transaction()
    try:
        await transaction.start()
        if await conn.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ):
            role = f"forecast_{uuid4().hex}"
            await conn.execute(
                f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                f'GRANT USAGE ON SCHEMA public TO "{role}";'
                f'GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO "{role}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
                f'SET LOCAL ROLE "{role}"'
            )
        tenant = str(uuid4())
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await exercise(conn, tenant, monkeypatch, asyncpg)
    finally:
        await transaction.rollback()
        await conn.close()


async def _guarded(conn, tenant, monkeypatch, asyncpg):
    """The flag on, both routes, the real tenant connection and the real composer."""
    from api import platform_runtime
    from api.routers import internal_service
    from api.routers import recommendations as rec
    from core.canonical_field_state import compose_canonical_field_state
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from shared.ai.recommendation_runtime import flags
    from shared.ai.recommendation_runtime.recommendation_runtime_pipeline import (
        RecommendationRuntimePipeline,
    )

    actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
    farm, field = uuid4().hex, uuid4().hex
    await conn.execute(
        "INSERT INTO farms(farm_id,tenant_id,name) VALUES ($1,$2::uuid,'guarded')", farm, tenant
    )
    await conn.execute(
        """INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha,crop,lat,lon)
           VALUES ($1,$2::uuid,$3,'guarded field',2,'wheat',15.3,44.2)""",
        field,
        tenant,
        farm,
    )

    def legacy(_request):
        pytest.fail("the legacy engine answered a guarded request")

    monkeypatch.setattr(flags, "ENABLE_RUNTIME_PIPELINE_CONSUMER", True)
    monkeypatch.setattr(platform_runtime, "_DB_POOL", LiveConnection(conn))
    monkeypatch.setattr(rec, "handle_recommendation_request", legacy)
    app = FastAPI()
    app.include_router(rec.router)
    for route in rec.router.routes:
        for dep in route.dependant.dependencies:
            if dep.name == "user":
                app.dependency_overrides[dep.call] = lambda: actor

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def ask(code, status):
            body = {"field_id": field, "farm_id": farm, "crop": "wheat"}
            direct = {**body, "tenant_id": tenant, "validation": {"quality_grade": "READY"}}
            for path, sent in (("/for-field", body), ("", direct)):
                answer = await client.post("/api/v1/recommendations" + path, json=sent)
                told = answer.json()
                assert answer.status_code == code, answer.text
                assert told["runtime_pipeline"]["status"] == status
                assert "recommendation" not in told and "delivered" not in told
            return told["runtime_pipeline"] | {"detail": told["detail"]}

        # A field nobody has measured yet, read by the real composer.
        assert (await ask(422, "blocked_ineligible_field_state"))["reasons"]

        # What the person can put right themselves is said as it is, not as an outage.
        await conn.execute("UPDATE fields SET lat=NULL, lon=NULL WHERE field_id=$1", field)
        unplaced = await ask(422, "blocked_field_state_refused")
        assert "إحداثيّات" in unplaced["detail"] and unplaced["events_published"] == 0

        async def qualified(live, *, tenant_id, field_id):
            assert (tenant_id, field_id) == (tenant, field)
            assert await live.fetchval("SELECT name FROM fields WHERE field_id=$1", field)
            product = {"tenant_id": tenant, "field_id": field, "season_id": "s"}
            return compose_canonical_field_state(
                field_id=field,
                season_id="s",
                as_of_time=datetime.now(UTC).isoformat(),
                weather={
                    "schema_version": "canonical_weather_state.v1",
                    "quality_status": "validated",
                },
                water={
                    "schema_version": "canonical_water_state.v1",
                    "quality_status": "verified",
                    **product,
                },
                soil={"schema_version": "canonical_soil_state.v1", "quality_status": "verified"},
            ).to_dict()

        monkeypatch.setattr(internal_service, "_compose_canonical", qualified)
        await ask(501, "refused_canonical_state_not_passed_to_engine")
        monkeypatch.setattr(
            RecommendationRuntimePipeline, "execute", AsyncMock(side_effect=RuntimeError("down"))
        )
        assert (await ask(503, "guarded_runtime_failed"))["event_delivery"] == "unknown"


async def _exercise(conn, tenant, monkeypatch, asyncpg):
    from api import harvest_models as harvest
    from api import platform_runtime
    from api.learning_feedback import process_season_closed_event
    from api.routers import harvest_traceability as lots
    from api.routers import recommendations as rec
    from core.canonical_schemas import UserRole, UserSchema
    from core.engines import harvest_traceability as custody
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
    field, farm, other_farm, target = (uuid4().hex for _ in range(4))
    now = datetime.now(UTC)
    today = now.date()

    for module in (rec, lots, harvest):
        monkeypatch.setattr(module, "_emit_domain_event", AsyncMock())
    monkeypatch.setattr(platform_runtime, "_DB_POOL", LiveConnection(conn))
    monkeypatch.setattr(
        rec, "_mirror_recommendation_outcome_to_service", AsyncMock(return_value={})
    )
    await conn.execute(
        """INSERT INTO farms(farm_id,tenant_id,name)
            VALUES ($1,$2::uuid,'current'), ($3,$2::uuid,'other')""",
        farm,
        tenant,
        other_farm,
    )
    await conn.execute(
        """INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha,crop,region)
           VALUES ($1,$2::uuid,$3,'forecast field',2,'wheat',' Ibb  North')""",
        field,
        tenant,
        farm,
    )

    async def season(sid, sowing, status="closed", crop="wheat"):
        await conn.execute(
            """INSERT INTO seasons(season_id,tenant_id,field_id,crops,sowing_date,status)
               VALUES ($1,$2::uuid,$3,jsonb_build_array($4::text),$5,$6)""",
            sid,
            tenant,
            field,
            crop,
            sowing,
            status,
        )

    async def seal(sid, kg, day, crop="wheat"):
        lot = uuid4().hex
        await conn.execute(
            """INSERT INTO harvest_lots(harvest_lot_id,tenant_id,field_id,season_id,crop,
                                         harvest_date,quantity_kg)
               VALUES ($1,$2::uuid,$3,$4,$5,$6,$7)""",
            lot,
            tenant,
            field,
            sid,
            crop,
            day,
            kg,
        )
        await lots.add_custody_event(
            lot,
            lots.CustodyEventCreateRequest(
                event_type="harvest", quantity_kg=kg, occurred_at=day.isoformat() + "T00:00:00Z"
            ),
            idem=None,
            user=actor,
        )
        return await lots.reconcile_field_harvest(
            field,
            sid,
            harvest.HarvestReconciliationRequest(harvested_area_ha=2, lot_ids=[lot]),
            user=actor,
        )

    app = FastAPI()
    app.include_router(rec.router)
    for route in rec.router.routes:
        for dep in route.dependant.dependencies:
            if dep.name == "user":
                app.dependency_overrides[dep.call] = lambda: actor

    await season(target, today - timedelta(days=10), "active")
    await conn.execute("UPDATE seasons SET cultivar='Saba' WHERE season_id=$1", target)
    path = "/api/v1/recommendations"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def issue(crop="wheat", *, direct=False, indicator=88):
            response = await client.post(
                path if direct else path + "/for-field",
                json={
                    **(
                        {"tenant_id": tenant, "validation": {"quality_grade": "HIGH"}}
                        if direct
                        else {"growth_stage": "untrusted"}
                    ),
                    "field_id": field,
                    "crop": crop,
                    "current_indicators": {"predicted_yield_t_ha": indicator},
                },
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["delivered"] and body["persisted"] and body["season_id"] == target
            return body

        before = await issue()
        assert before["recommendation"]["predicted_yield_t_ha"] is None
        sources = []
        for n, kg in enumerate((4600, 9000, 7200), start=1):
            sid = uuid4().hex
            day = today - timedelta(days=365 * n)
            await season(sid, day - timedelta(days=140))
            proof = await seal(sid, kg, day)
            sources.append(proof["harvest_digest"])
            if n == 2:
                assert (await issue())["recommendation"]["predicted_yield_t_ha"] is None
        assert (
            await conn.fetchval("SELECT harvest_farm_id FROM seasons WHERE season_id=$1", sid)
            == farm
        )
        with pytest.raises(asyncpg.PostgresError, match="harvest_snapshot_immutable"):
            async with conn.transaction():
                await conn.execute(
                    "UPDATE seasons SET harvest_farm_id='other' WHERE season_id=$1", sid
                )
        # No retrospective attribution. The seal timestamp is the actual DB wall time,
        # even when all setup writes use the same test transaction.
        from api.field_models import FieldRecommendationRequest
        from api.harvest_models import _load_history

        as_of = datetime.fromisoformat(before["timestamp"]).astimezone(UTC)
        scope = FieldRecommendationRequest(field_id=field, farm_id=farm, crop="wheat")
        assert await _load_history(conn, actor, scope, target, as_of) is None
        # A newer different crop is never used in place of a matching one.
        other_sid = uuid4().hex
        await season(other_sid, today - timedelta(days=190), crop="barley")
        await seal(other_sid, 50000, today - timedelta(days=40), crop="barley")
        # Compare independent requests on identical owner rows. Neither the shadow
        # issuance nor its event may survive the savepoint.
        shadow = conn.transaction()
        await shadow.start()
        try:
            direct = await issue(direct=True, indicator=88.0)
            changed = await issue(direct=True, indicator=89)
            assert direct["eligibility_id"] != changed["eligibility_id"]
        finally:
            await shadow.rollback()
        good = await issue()
        assert not await conn.fetchval(
            "SELECT 1 FROM recommendations WHERE rec_id=$1", direct["rec_id"]
        )
        assert good["snapshot_id"] != direct["snapshot_id"]
        for key in ("eligibility_id", "season_id", "requires_review", "evidence_status"):
            assert good[key] == direct[key], key
        forecast = good["recommendation"]
        for key in ("status", "quality_grade", "predicted_yield_t_ha", "yield_forecast"):
            assert forecast[key] == direct["recommendation"][key], key
        assert forecast["predicted_yield_t_ha"] == 3.6, forecast
        assert forecast["status"] == "blocked" and forecast["quality_grade"] == "BLOCKED"
        view = forecast["yield_forecast"]
        assert view["informational_only"] is True
        assert view["method"] == "verified_harvest_median.v1" and not view["calibrated"]
        assert view["sample_size"] == 3
        assert [view["observed_min_t_ha"], view["observed_max_t_ha"]] == [2.3, 4.5]
        # A field of no known region is in no region's calibration, and keeps its forecast.
        for nowhere in (None, "  "):
            region = conn.transaction()
            await region.start()
            try:
                await conn.execute("UPDATE fields SET region=$1 WHERE field_id=$2", nowhere, field)
                unplaced = await issue()
                assert unplaced["recommendation"]["predicted_yield_t_ha"] == 3.6, nowhere
                stored = (await client.get(f"{path}/{unplaced['rec_id']}")).json()
                named = stored["explanation"]["provenance"]
                assert "yield_forecast" in named and "yield_prediction_context" not in named
            finally:
                await region.rollback()
        # The same proven seasons with the newest one sown before the previous harvest ended.
        seen = {}
        verify = harvest._verify_history

        def overlapping(rows, *records, **about):
            seen["disjoint"] = verify(rows, *records, **about)
            newest, *older = map(dict, rows)
            newest["sowing_date"] = today - timedelta(days=365 * 2)
            seen["overlapping"] = verify([newest, *older], *records, **about)

        with monkeypatch.context() as patched:
            patched.setattr(harvest, "_verify_history", overlapping)
            assert (await issue())["recommendation"]["predicted_yield_t_ha"] is None
        assert len(seen["disjoint"]) == 3 and seen["overlapping"] is None
        rid = good["rec_id"]
        full = (await client.get(path + "/" + rid)).json()
        assert full["recommendation"] == forecast
        lineage = full["explanation"]["provenance"]["yield_forecast"]
        assert [item["harvest_digest"] for item in lineage["history"]] == sources
        assert lineage["as_of"] == full["issued_at"]
        about = {"crop_id": "wheat", "region": "ibb north", "cultivar": "Saba"}
        about["model_version"] = view["method"]
        assert full["explanation"]["provenance"]["yield_prediction_context"] == about
        feedback = {
            "field_id": field,
            "crop": "wheat",
            "season_id": target,
            "recommendation_id": rid,
            "accepted": False,
        }
        forged = await client.post(
            path + "/outcomes", json={**feedback, "predicted_yield_t_ha": 88}
        )
        assert forged.status_code == 422, forged.text
        for change, code in (
            ({"accepted": True}, "محجوبة"),
            ({"actual_yield_t_ha": 9}, "verified_harvest_required"),
        ):
            denied = await client.post(path + "/outcomes", json={**feedback, **change})
            assert denied.status_code == 422, denied.text
            assert code in str(denied.json()["detail"])
        headers = {"Idempotency-Key": str(uuid4())}
        pending = await client.post(path + "/outcomes", json=feedback, headers=headers)
        assert pending.status_code == 201 and pending.json()["predicted_yield_t_ha"] == 3.6, (
            pending.text
        )
        other = await client.post(path + "/for-field", json={"field_id": field, "crop": "barley"})
        assert other.status_code == 422 and other.json()["detail"] == "crop_mismatch"
        assert "3.6" not in other.text
        await conn.execute("UPDATE fields SET farm_id=$1 WHERE field_id=$2", other_farm, field)
        # The new farm's people never had it; the owner still holds both farms.
        owner, actor = actor, UserSchema(str(uuid4()), tenant, UserRole.MANAGER, "manager")
        actor.farm_scope_loaded, actor.farm_ids_access = True, [other_farm]
        assert (await client.get(path + "/" + rid)).status_code == 403
        replay = await client.post(path + "/outcomes", json=feedback, headers=headers)
        assert replay.status_code == 403
        actor = owner
        assert (await client.get(path + "/" + rid)).status_code == 200
        mismatch = await client.post(
            path + "/outcomes", json={**feedback, "predicted_yield_t_ha": 88}
        )
        assert mismatch.status_code == 409 and "3.6" not in mismatch.text
        assert (await issue())["recommendation"]["predicted_yield_t_ha"] is None
        await conn.execute("UPDATE fields SET farm_id=$1 WHERE field_id=$2", farm, field)
        await conn.execute("UPDATE fields SET area_ha=4 WHERE field_id=$1", field)
        assert (await issue())["recommendation"]["predicted_yield_t_ha"] is None
        await conn.execute("UPDATE fields SET area_ha=2 WHERE field_id=$1", field)

        scope_check = conn.transaction()
        await scope_check.start()
        try:
            await conn.execute(
                """INSERT INTO harvest_lots(harvest_lot_id, tenant_id, field_id, crop,
                         harvest_date, quantity_kg) VALUES ($1,$2::uuid,$3,'wheat',$4,900)""",
                uuid4().hex,
                tenant,
                field,
                today - timedelta(days=1),
            )
            assert (await issue())["recommendation"]["predicted_yield_t_ha"] is None
        finally:
            await scope_check.rollback()

        with monkeypatch.context() as failed:
            failed.setattr(rec, "_persist_recommendation", AsyncMock(return_value=False))
            response = await client.post(
                path + "/for-field", json={"field_id": field, "crop": "wheat"}
            )
            assert not response.json()["persisted"]
            assert response.json()["recommendation"]["predicted_yield_t_ha"] is None

        class AtHarvest(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(days=120)

        with monkeypatch.context() as clock:
            clock.setattr(harvest, "datetime", AtHarvest)
            clock.setattr(custody, "datetime", AtHarvest)
            final = await seal(target, 8400, today + timedelta(days=120))
        assert final["outcomes"]["recorded"] == 1, final["outcomes"]
        assert (await issue())["recommendation"]["predicted_yield_t_ha"] is None
        assert (await client.get(path + "/" + rid)).json()["recommendation"] == forecast
        row = await conn.fetchrow(
            "SELECT * FROM recommendation_outcomes WHERE recommendation_id=$1", rid
        )
        assert row["outcome_id"] == pending.json()["outcome_id"]
        assert row["predicted_yield_t_ha"] == Decimal("3.6")
        assert row["actual_yield_t_ha"] == Decimal("4.2")
        assert row["matured_within_lag"] and not row["accepted"]
        from core.outcome_reconciler import recommendation_outcome_eligibility

        assert recommendation_outcome_eligibility(dict(row))["reason"] == "not_accepted"
        # The calibration of that crop, region, cultivar and method finds this very pair.
        from api.routers import learning

        # One transaction holds this test, so its now() is older than the wall time of issue.
        recorded = datetime.now(UTC) + timedelta(days=120)
        await conn.execute(
            "UPDATE recommendation_outcomes SET outcome_recorded_at=$1 WHERE recommendation_id=$2",
            recorded,
            rid,
        )

        class AfterHarvest(datetime):
            @classmethod
            def now(cls, tz=None):
                return (recorded + timedelta(days=2)).astimezone(tz)

        cutoff = recorded + timedelta(days=1)
        with monkeypatch.context() as clock:
            clock.setattr(learning, "datetime", AfterHarvest)
            for region, cultivar, pairs in (
                ("IBB North", "Saba", 1),
                ("taiz", "Saba", 0),
                ("ibb north", "Red", 0),
                ("ibb north", None, 0),
            ):
                found = await learning.prediction_calibration_status(
                    crop_id="wheat",
                    user=actor,
                    region=region,
                    cultivar=cultivar,
                    model_version=view["method"],
                    cutoff=cutoff,
                )
                assert found["fit_pairs"] == pairs, found
        await conn.execute("UPDATE seasons SET status='closed' WHERE season_id=$1", target)
        event = await process_season_closed_event(
            conn, event_id=str(uuid4()), tenant_id=tenant, field_id=field, season_id=target
        )
        evaluation = event["evaluation"]
        assert evaluation["mae_t_ha"] == 0.6
        assert evaluation["independent_units"] == 1 and evaluation["status"] == "blocked"
