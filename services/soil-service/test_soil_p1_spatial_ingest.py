"""Spatial product, observation and profile transactions on live PostgreSQL."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import main
import pytest
import pytest_asyncio
import soil_store
from fastapi import FastAPI
from routers.p1_products import router

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def api(soil_db, monkeypatch):
    tenant = soil_db.tenant
    monkeypatch.setattr(main, "_pool", soil_db.pool)
    monkeypatch.setattr(main, "_REQ_TENANT", SimpleNamespace(get=lambda: tenant))
    monkeypatch.setattr(main, "_require_service_token", lambda token: None)
    monkeypatch.setattr(main, "_require_field_tenant", AsyncMock(return_value=tenant))
    app = FastAPI()
    app.include_router(router)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client, soil_db, tenant


async def count(db, table, tenant=None):
    assert table in {"soil_spatial_products", "soil_observations"}
    async with db.scope(tenant) as conn:
        return await conn.fetchval(f"SELECT count(*) FROM {table}")


def product(tenant, field="pivot-a", pid="product-a"):
    return {
        "product_id": f"{tenant}-{pid}",
        "tenant_id": tenant,
        "field_id": field,
        "dataset_version": "synthetic-v1",
        "geometry_hash": "a" * 64,
        "resolution_m": 250,
        "generated_at": "2025-01-01T00:00:00Z",
        "layers": [
            {"property": "ph", "depth_from_cm": 0, "depth_to_cm": 30, "mean": 7.0, "unit": "pH"}
        ],
    }


async def post(client, payload):
    return await client.post(
        f"/v1/fields/{payload['field_id']}/soil/soilgrids-spatial", json=payload
    )


async def test_exact_replay_returns_persisted_id(api):
    client, db, tenant = api
    p = product(tenant)
    a = await post(client, p)
    b = await post(client, {**p, "product_id": "new-client-id"})
    assert a.status_code == b.status_code == 201
    assert a.json() == b.json()
    assert await count(db, "soil_spatial_products") == await count(db, "soil_observations") == 1
    async with db.scope() as conn:
        stored = json.loads(await conn.fetchval("SELECT payload FROM soil_spatial_products"))
    assert stored["product_id"] == p["product_id"]


async def test_two_fields_same_geometry_do_not_share_observations(api):
    client, db, tenant = api
    a = await post(client, product(tenant))
    b = await post(client, product(tenant, "pivot-b", "product-b"))
    assert a.status_code == b.status_code == 201
    assert a.json()["observation_ids"] != b.json()["observation_ids"]
    assert await count(db, "soil_observations") == 2
    for reply, field in ((a, "pivot-a"), (b, "pivot-b")):
        async with db.scope() as conn:
            row = await conn.fetchrow(
                "SELECT field_id,source_id FROM soil_observations WHERE observation_id=$1",
                reply.json()["observation_ids"][0],
            )
        assert tuple(row) == (field, reply.json()["product_id"])


async def test_changed_product_refuses_without_overwrite(api):
    client, db, tenant = api
    p = product(tenant)
    assert (await post(client, p)).status_code == 201
    p["layers"][0]["mean"] = 8.0
    assert (await post(client, p)).status_code == 409
    async with db.scope() as conn:
        original = json.loads(await conn.fetchval("SELECT payload FROM soil_spatial_products"))
    assert original["layers"][0]["mean"] == 7.0


async def test_projection_failure_rolls_back_product_and_observation(api, monkeypatch):
    client, db, tenant = api

    async def fail_projection(*args, **kwargs):
        raise RuntimeError("projection unavailable")

    monkeypatch.setattr(soil_store, "rebuild_snapshot_in_transaction", fail_projection)
    assert (await post(client, product(tenant))).status_code == 500
    assert await count(db, "soil_spatial_products") == await count(db, "soil_observations") == 0


async def test_unknown_field_refused(api):
    client, db, tenant = api
    main._require_field_tenant.return_value = None
    assert (await post(client, product(tenant))).status_code == 403
    assert await count(db, "soil_spatial_products") == 0


async def test_duplicate_layer_refused(api):
    client, db, tenant = api
    p = product(tenant)
    p["layers"].append(dict(p["layers"][0]))
    assert (await post(client, p)).status_code == 422
    assert await count(db, "soil_spatial_products") == 0


async def test_legacy_same_field_reused_not_duplicated(api):
    client, db, tenant = api
    p = product(tenant)
    a = await post(client, p)
    assert a.status_code == 201
    async with db.scope() as conn:
        await conn.execute(
            "UPDATE soil_observations SET idempotency_key=$1",
            f"soilgrids:synthetic-v1:{'a' * 64}:ph:0.0:30.0",
        )
    b = await post(client, p)
    assert b.status_code == 201 and a.json() == b.json()
    assert await count(db, "soil_observations") == 1


async def test_legacy_other_field_does_not_hide_new_evidence(api):
    client, db, tenant = api
    assert (await post(client, product(tenant))).status_code == 201
    async with db.scope() as conn:
        await conn.execute(
            "UPDATE soil_observations SET idempotency_key=$1",
            f"soilgrids:synthetic-v1:{'a' * 64}:ph:0.0:30.0",
        )
    b = await post(client, product(tenant, "pivot-b", "product-b"))
    assert b.status_code == 201
    assert await count(db, "soil_observations") == 2


async def test_corrupt_observation_provenance_refused(api):
    client, db, tenant = api
    p = product(tenant)
    assert (await post(client, p)).status_code == 201
    async with db.scope() as conn:
        await conn.execute("UPDATE soil_observations SET provenance='{}'")
    assert (await post(client, p)).status_code == 409


async def test_other_tenant_cannot_reuse_product_id(api, monkeypatch):
    client, db, tenant = api
    assert (await post(client, product(tenant))).status_code == 201
    other = db.other_tenant
    monkeypatch.setattr(main, "_REQ_TENANT", SimpleNamespace(get=lambda: other))
    main._require_field_tenant.return_value = other
    assert (
        await post(client, {**product(other), "product_id": product(tenant)["product_id"]})
    ).status_code == 409
    assert (await post(client, product(other, pid="product-other"))).status_code == 201
    for owner in (tenant, other):
        assert (
            await count(db, "soil_spatial_products", owner)
            == await count(db, "soil_observations", owner)
            == 1
        )


async def get_product(client, field="pivot-a"):
    return await client.get(f"/v1/fields/{field}/soil/soilgrids-spatial")


async def test_spatial_readback_preserves_source_and_does_not_write(api):
    client, db, tenant = api
    p = product(tenant)
    assert (await post(client, p)).status_code == 201
    assert (await post(client, product(tenant, "pivot-b", "product-b"))).status_code == 201
    for field, pid in (("pivot-a", "product-a"), ("pivot-b", "product-b")):
        response = await get_product(client, field)
        assert response.status_code == 200
        assert response.json()["field_id"] == field
        assert response.json()["product_id"] == product(tenant, field, pid)["product_id"]
    assert await count(db, "soil_spatial_products") == await count(db, "soil_observations") == 2


async def test_spatial_readback_requires_current_owner(api):
    client, db, tenant = api
    assert (await post(client, product(tenant))).status_code == 201
    main._require_field_tenant.return_value = None
    assert (await get_product(client)).status_code == 403
    assert await count(db, "soil_spatial_products") == 1


@pytest.mark.parametrize(
    "key,value",
    [
        ("product_id", "wrong-product"),
        ("field_id", "pivot-b"),
        ("tenant_id", "other-tenant"),
        ("geometry_hash", "b" * 64),
        ("dataset_version", "other-version"),
        ("layers", []),
    ],
)
async def test_spatial_readback_rejects_corrupted_payload(api, key, value):
    client, db, tenant = api
    assert (await post(client, product(tenant))).status_code == 201
    async with db.scope() as conn:
        payload = json.loads(await conn.fetchval("SELECT payload FROM soil_spatial_products"))
        payload[key] = value
        await conn.execute(
            "UPDATE soil_spatial_products SET payload=$1::jsonb", json.dumps(payload)
        )
    assert (await get_product(client)).status_code == 503
    assert await count(db, "soil_spatial_products") == await count(db, "soil_observations") == 1


@pytest.mark.parametrize(
    "mutation",
    [
        "DELETE FROM soil_observations",
        "UPDATE soil_observations SET provenance='{}'",
        "UPDATE soil_observations SET value_json='8.0'",
        "UPDATE soil_observations SET source_id='wrong-product'",
        "UPDATE soil_observations SET field_id='pivot-b'",
    ],
)
async def test_spatial_readback_rejects_missing_or_mismatched_projection(api, mutation):
    client, db, tenant = api
    assert (await post(client, product(tenant))).status_code == 201
    async with db.scope() as conn:
        await conn.execute(mutation)
    before = await count(db, "soil_observations")
    assert (await get_product(client)).status_code == 503
    assert await count(db, "soil_observations") == before


async def test_spatial_readback_excludes_other_product_types(api):
    client, db, tenant = api
    assert (await post(client, product(tenant))).status_code == 201
    async with db.scope() as conn:
        await conn.execute("UPDATE soil_spatial_products SET product_type='unrelated'")
    assert (await get_product(client)).status_code == 404


async def test_spatial_readback_does_not_fall_back_to_older_product(api):
    client, db, tenant = api
    p = product(tenant)
    assert (await post(client, p)).status_code == 201
    newer = {**p, "dataset_version": "synthetic-v2", "product_id": f"{tenant}-newer"}
    assert (await post(client, newer)).status_code == 201
    async with db.scope() as conn:
        await conn.execute(
            "UPDATE soil_spatial_products SET created_at='2026-01-01' WHERE product_id=$1",
            p["product_id"],
        )
        await conn.execute(
            "UPDATE soil_spatial_products SET created_at='2026-02-01' WHERE product_id=$1",
            newer["product_id"],
        )
        await conn.execute("DELETE FROM soil_observations WHERE source_id=$1", newer["product_id"])
    assert (await get_product(client)).status_code == 503
    assert await count(db, "soil_observations") == 1


async def test_spatial_readback_supports_legacy_projection(api):
    client, db, tenant = api
    assert (await post(client, product(tenant))).status_code == 201
    async with db.scope() as conn:
        await conn.execute(
            "UPDATE soil_observations SET idempotency_key=$1",
            f"soilgrids:synthetic-v1:{'a' * 64}:ph:0.0:30.0",
        )
    assert (await get_product(client)).status_code == 200
    assert await count(db, "soil_observations") == 1


async def test_spatial_readback_is_tenant_scoped(api, monkeypatch):
    client, db, tenant = api
    assert (await post(client, product(tenant))).status_code == 201
    other = db.other_tenant
    monkeypatch.setattr(main, "_REQ_TENANT", SimpleNamespace(get=lambda: other))
    main._require_field_tenant.return_value = other
    assert (await get_product(client)).status_code == 404


@pytest.mark.parametrize(
    ("depth_from", "depth_to", "stored_from", "stored_to"),
    [
        (7.125, 30, "7.13", "30.00"),
        (7.135, 30, "7.13", "30.00"),
        (5.005, 30, "5.00", "30.00"),
        (2.675, 30, "2.67", "30.00"),
        (0.015, 30, "0.01", "30.00"),
        (0, 15.005, "0.00", "15.01"),
        (0, 15.995, "0.00", "15.99"),
        (0, 1.005, "0.00", "1.00"),
    ],
)
async def test_fractional_depths_read_back_and_replay(
    api, depth_from, depth_to, stored_from, stored_to
):
    """Ingest, read back and replay agree at fractional depths (lab, PG 16.15, #1827).

    asyncpg binds a float depth as its exact binary value and NUMERIC(8,2) rounds that
    value (15.995 is stored as 15.99), so the 'same row' check must round the same value.
    At ffe15822 each of 5.005, 2.675, 0.015, 15.995 and 1.005 gave 201 / 503 / 409.
    """
    client, db, tenant = api
    p = product(tenant)
    p["layers"][0].update(depth_from_cm=depth_from, depth_to_cm=depth_to)
    first = await post(client, p)
    assert first.status_code == 201, first.text
    async with db.scope() as conn:
        stored = await conn.fetchrow("SELECT depth_from_cm, depth_to_cm FROM soil_observations")
    assert (str(stored["depth_from_cm"]), str(stored["depth_to_cm"])) == (stored_from, stored_to)
    read = await get_product(client)
    assert read.status_code == 200, read.text
    replay = await post(client, p)
    assert replay.status_code == 201, replay.text
    assert replay.json() == first.json()
    assert await count(db, "soil_spatial_products") == await count(db, "soil_observations") == 1
