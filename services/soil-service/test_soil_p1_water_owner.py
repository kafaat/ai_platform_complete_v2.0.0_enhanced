"""Water evidence replay on PostgreSQL with the restricted application role."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import main
import p1_store
import pytest
import pytest_asyncio
from fastapi import FastAPI
from p1_products import build_water_profile
from routers.p1_products import router

from shared.contracts.soil import IrrigationWaterSample

pytestmark = pytest.mark.integration


async def rows(db, table):
    assert table in {"irrigation_water_samples", "irrigation_water_profiles"}
    async with db.scope() as conn:
        return [tuple(row) for row in await conn.fetch(f"SELECT * FROM {table} ORDER BY 1")]


def records(
    db,
    *,
    sample_id="synthetic-sample",
    tenant_id=None,
    field_id="pivot-a",
    source_id="well-a",
    approved=False,
    profile_id="synthetic-profile",
):
    tenant_id = tenant_id or db.tenant
    time = datetime(2026, 11, 24, tzinfo=UTC)
    sample = IrrigationWaterSample(
        sample_id=f"{db.tenant}-{sample_id}",
        tenant_id=tenant_id,
        field_id=field_id,
        source_id=source_id,
        sampled_at=time,
        approved=approved,
        ecw_ds_m=1.5,
        na_meq_l=2,
        ca_meq_l=3,
        mg_meq_l=1,
        hco3_meq_l=2,
    )
    profile = build_water_profile(sample).model_copy(
        update={"profile_id": f"{db.tenant}-{profile_id}"}
    )
    return sample, profile


async def save(db, **kwargs):
    return await p1_store.save_water(db.pool, *records(db, **kwargs))


async def test_first_write(soil_db):
    assert (await save(soil_db))["profile_id"] == f"{soil_db.tenant}-synthetic-profile"
    assert len(await rows(soil_db, "irrigation_water_samples")) == 1
    assert len(await rows(soil_db, "irrigation_water_profiles")) == 1


async def test_exact_replay_preserves_profile_identity(soil_db):
    original = await save(soil_db)
    assert await save(soil_db, profile_id="new-generated-id") == original
    assert (await rows(soil_db, "irrigation_water_profiles"))[0][0] == original["profile_id"]


@pytest.mark.parametrize(
    "changed",
    [
        {"field_id": "pivot-b"},
        {"tenant_id": "other"},
        {"source_id": "well-b"},
        {"approved": True},
    ],
)
async def test_reused_sample_id_cannot_change_evidence(soil_db, changed):
    await save(soil_db)
    before = [
        await rows(soil_db, table)
        for table in ("irrigation_water_samples", "irrigation_water_profiles")
    ]
    if changed.get("tenant_id") == "other":
        changed = {"tenant_id": soil_db.other_tenant}
    with pytest.raises(ValueError, match="water sample identity unavailable"):
        await save(soil_db, profile_id="new-generated-id", **changed)
    assert before == [
        await rows(soil_db, table)
        for table in ("irrigation_water_samples", "irrigation_water_profiles")
    ]


async def test_inconsistent_historical_profile_is_not_rewritten(soil_db):
    await save(soil_db)
    async with soil_db.scope() as conn:
        await conn.execute(
            """UPDATE irrigation_water_profiles SET payload=jsonb_set(payload,'{profile_id}','"wrong"')"""
        )
    before = await rows(soil_db, "irrigation_water_profiles")
    with pytest.raises(ValueError, match="water profile differs from stored evidence"):
        await save(soil_db, profile_id="new-generated-id")
    assert await rows(soil_db, "irrigation_water_profiles") == before


async def test_mismatched_projection_rolls_back_sample(soil_db):
    sample, profile = records(soil_db)
    profile.field_id = "pivot-b"
    with pytest.raises(ValueError, match="water profile does not reference its sample"):
        await p1_store.save_water(soil_db.pool, sample, profile)
    assert await rows(soil_db, "irrigation_water_samples") == []
    assert await rows(soil_db, "irrigation_water_profiles") == []


async def test_new_sample_is_a_separate_evidence_record(soil_db):
    await save(soil_db)
    await save(soil_db, sample_id="new-sample", profile_id="new-profile", approved=True)
    assert len(await rows(soil_db, "irrigation_water_samples")) == 2
    assert len(await rows(soil_db, "irrigation_water_profiles")) == 2


async def read(db, tenant=None, source="well-a"):
    return await p1_store.get_latest(
        db.pool, tenant or db.tenant, "irrigation_water_profiles", "source_id", source
    )


async def test_read_replays_original_water_engine(soil_db):
    original = await save(soil_db)
    assert await read(soil_db) == original
    assert await read(soil_db, tenant=soil_db.other_tenant) is None
    assert await read(soil_db, source="well-b") is None


@pytest.mark.parametrize(
    "corruption",
    [
        "UPDATE irrigation_water_profiles SET payload=jsonb_set(payload,'{sar}','99')",
        """UPDATE irrigation_water_profiles SET payload=jsonb_set(payload,'{approval_status}','"approved"')""",
        "UPDATE irrigation_water_profiles SET field_id='pivot-b'",
        """UPDATE irrigation_water_samples SET payload=jsonb_set(payload,'{tenant_id}','"tenant-b"')""",
        "UPDATE irrigation_water_samples SET approved=true",
        """UPDATE irrigation_water_samples SET payload=jsonb_set(payload,'{source_id}','"well-b"')""",
    ],
)
async def test_read_blocks_inconsistent_historical_owner_evidence(soil_db, corruption):
    await save(soil_db)
    async with soil_db.scope() as conn:
        await conn.execute(corruption)
    with pytest.raises(ValueError, match="water (sample|profile)"):
        await read(soil_db)


@pytest_asyncio.fixture
async def api(soil_db, monkeypatch):
    monkeypatch.setattr(main, "_pool", soil_db.pool)
    monkeypatch.setattr(main, "_require_service_token", lambda token: None)
    owner = AsyncMock(return_value=soil_db.tenant)
    monkeypatch.setattr(main, "_require_field_tenant", owner)
    app = FastAPI()
    app.include_router(router)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        token = main._REQ_TENANT.set(soil_db.tenant)
        try:
            return await call_next(request)
        finally:
            main._REQ_TENANT.reset(token)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client, owner


async def test_api_replay_and_conflicting_approval(api, soil_db):
    client, _ = api
    sample, _ = records(soil_db)
    payload = sample.model_dump(mode="json")
    url = "/v1/soil/irrigation-water/samples"
    first = await client.post(url, json=payload)
    assert first.status_code == 201
    assert (await client.post(url, json=payload)).json() == first.json()
    assert (await client.post(url, json={**payload, "approved": True})).status_code == 409
    assert (
        await client.get("/v1/soil/irrigation-water/sources/well-a/profile")
    ).json() == first.json()


async def test_api_unknown_field_owner_is_refused(api, soil_db):
    client, owner = api
    owner.return_value = None
    sample, _ = records(soil_db)
    result = await client.post(
        "/v1/soil/irrigation-water/samples", json=sample.model_dump(mode="json")
    )
    assert result.status_code == 403
    assert await rows(soil_db, "irrigation_water_samples") == []


async def test_api_inconsistent_historical_profile_is_unavailable(api, soil_db):
    client, _ = api
    await save(soil_db)
    async with soil_db.scope() as conn:
        await conn.execute(
            "UPDATE irrigation_water_profiles SET payload=jsonb_set(payload,'{sar}','99')"
        )
    assert (await client.get("/v1/soil/irrigation-water/sources/well-a/profile")).status_code == 503
