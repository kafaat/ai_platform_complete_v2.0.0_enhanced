"""Both guarded adapters, the actual sync engine and PG, with a controlled owner product."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from live_connection import rolled_back_connection

pytestmark = [pytest.mark.integration, pytest.mark.security]


@pytest.mark.asyncio
async def test_non_executing_water_preview_changes_with_the_measurement(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs migrated PG")
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    from api import platform_runtime
    from api.routers import internal_service, recommendations
    from core.canonical_field_state import _digest, compose_canonical_field_state
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from shared.ai.recommendation_runtime import flags
    from shared.ai.recommendation_runtime.human_review_repository import InMemoryReviewRepository
    from shared.ai.recommendation_runtime.recommendation_events import RecommendationEventPublisher

    tenant = str(uuid4())
    farm, field, season = uuid4().hex, uuid4().hex, uuid4().hex
    actor = UserSchema(str(uuid4()), tenant, UserRole.OWNER, "owner")
    now = datetime.now(UTC)
    water = dict(
        schema_version="canonical_water_state.v1",
        tenant_id=tenant,
        field_id=field,
        season_id=season,
        crop="wheat",
        quality_status="verified",
        operational_eligible=True,
        depletion_mm=10,
        taw_mm=160,
        raw_mm=80,
        raw_fraction=0.5,
        ledger_date=now.date().isoformat(),
    )

    async def owner(*args, **kwargs):
        return compose_canonical_field_state(
            field_id=field,
            tenant_id=tenant,
            season_id=season,
            as_of_time=now.isoformat(),
            water={
                **water,
                "water_state_digest": _digest(water),
                "forecast_window_end_utc": (now + timedelta(days=1)).isoformat(),
            },
            weather={"schema_version": "canonical_weather_state.v1", "quality_status": "validated"},
            soil={"schema_version": "canonical_soil_state.v1", "quality_status": "verified"},
        ).to_dict()

    def unexpected(*args, **kwargs):
        pytest.fail("a preview wrote a review or published a recommendation")

    monkeypatch.setattr(flags, "ENABLE_RUNTIME_PIPELINE_CONSUMER", True)
    monkeypatch.setattr(internal_service, "_compose_canonical", owner)
    monkeypatch.setattr(RecommendationEventPublisher, "publish", unexpected)
    monkeypatch.setattr(InMemoryReviewRepository, "create_review", unexpected)
    app = FastAPI()
    app.include_router(recommendations.router)
    for route in recommendations.router.routes:
        for dep in route.dependant.dependencies:
            if dep.name == "user":
                app.dependency_overrides[dep.call] = lambda: actor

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
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            path = "/api/v1/recommendations"
            for suffix in ("", "/for-field"):
                body = {"crop": "wheat", "farm_id": farm, "field_id": field}
                if not suffix:
                    body.update(tenant_id=tenant, validation={"quality_grade": "HIGH"})
                for dr, reached in [(10, False), (120, True)]:
                    water["depletion_mm"] = dr
                    response = await client.post(path + suffix, json=body)
                    assert response.status_code == 200, response.text
                    data = response.json()
                    assert (
                        data["requires_review"] and not data["persisted"] and not data["delivered"]
                    )
                    assert data["runtime_pipeline"]["status"] == "preview"
                    assert (
                        data["runtime_pipeline"]["canonical_field_state_passed_to_engine"] is True
                    )
                    assert data["runtime_pipeline"]["events_published"] == 0
                    assert data["runtime_pipeline"]["review_id"] is None
                    rec = data["recommendation"]
                    assert rec["quality_grade"] == "BLOCKED"
                    assert rec["water_assessment"] == {
                        "status": "observed",
                        "available_fraction": 1 - dr / 160,
                        "threshold_reached": reached,
                        "informational_only": True,
                        "operational_allowed": False,
                    }
                    assert "rec_id" not in data
                from api import field_readiness as recommendation_evidence

                async def unrelated_source(*args, **kwargs):
                    return {"field_id": "unrelated-field", "enforced": False}

                with monkeypatch.context() as scoped:
                    scoped.setattr(
                        recommendation_evidence, "_current_salinity_proof", unrelated_source
                    )
                    refused = await client.post(path + suffix, json=body)
                    assert refused.status_code == 409
                    assert refused.json() == {"detail": "field_context_changed"}
                for k, v in [
                    ("raw_mm", 33),
                    ("depletion_mm", True),
                    ("ledger_date", "2001-01-01"),
                    ("crop", "barley"),
                    ("taw_mm", 0),
                ]:
                    original = water[k]
                    water[k] = v
                    res = await client.post(path + suffix, json=body)
                    assert res.status_code == 501 and "recommendation" not in res.json()
                    water[k] = original
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM recommendations WHERE tenant_id=$1::uuid", tenant
            )
            == 0
        )
