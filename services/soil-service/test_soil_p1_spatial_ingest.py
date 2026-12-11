"""Spatial product → observation → profile transaction regression (SQL surrogate).

SQLite and a projection boundary double do not prove PostgreSQL/RLS or the full composer.
"""

import hashlib
import json
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import main
import pytest
import soil_store
from fastapi import FastAPI
from fastapi.testclient import TestClient
from routers.p1_products import router

pytestmark = pytest.mark.unit


class Store:
    def __init__(self):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE soil_spatial_products (
              product_id TEXT PRIMARY KEY, tenant_id TEXT, field_id TEXT, product_type TEXT,
              dataset_version TEXT, geometry_hash TEXT, payload TEXT,
              created_at TEXT DEFAULT CURRENT_TIMESTAMP,
              UNIQUE(tenant_id,field_id,product_type,dataset_version,geometry_hash));
            CREATE TABLE soil_observations (
              observation_id TEXT PRIMARY KEY, tenant_id TEXT, field_id TEXT, property TEXT,
              value_json TEXT, unit TEXT, depth_from_cm REAL, depth_to_cm REAL, observed_at TEXT,
              source_type TEXT, source_id TEXT, provenance TEXT, quality_status TEXT,
              confidence REAL, idempotency_key TEXT, UNIQUE(tenant_id,idempotency_key));
        """)
        self.fail_projection = False

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        with self.db:
            yield

    async def execute(self, query, *args):
        assert query.startswith("SELECT set_config")

    def _query(self, query, args):
        query = query.replace("::jsonb", "").replace("::uuid", "").replace("FOR SHARE", "")
        params = []

        def bind(match):
            params.append(args[int(match[1]) - 1])
            return "?"

        return self.db.execute(re.sub(r"\$(\d+)", bind, query), params)

    async def fetch(self, query, *args):
        rows = [dict(row) for row in self._query(query, args).fetchall()]
        for row in rows:
            if "observed_at" in row:
                row["observed_at"] = datetime.fromisoformat(row["observed_at"])
        return rows

    async def fetchrow(self, query, *args):
        rows = await self.fetch(query, *args)
        return rows[0] if rows else None

    @asynccontextmanager
    async def scoped(self, pool, tenant):
        assert pool is self and tenant
        with self.db:
            yield self

    async def persist(self, conn, o):
        assert conn is self
        return (
            self.db.execute(
                "INSERT OR IGNORE INTO soil_observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    o.observation_id,
                    o.tenant_id,
                    o.field_id,
                    o.property,
                    json.dumps(o.value),
                    o.unit,
                    o.depth_from_cm,
                    o.depth_to_cm,
                    o.observed_at.isoformat(),
                    o.source_type.value,
                    o.source_id,
                    json.dumps(o.provenance),
                    o.quality_status.value,
                    o.confidence,
                    o.idempotency_key,
                ),
            ).rowcount
            == 1
        )

    async def persist_separate(self, pool, o):
        with self.db:
            return await self.persist(pool, o)

    async def rebuild(self, conn, *, tenant_id, field_id):
        assert conn is self
        if self.fail_projection:
            raise RuntimeError("projection unavailable")
        ids = self.db.execute(
            "SELECT observation_id FROM soil_observations WHERE tenant_id=? AND field_id=? ORDER BY 1",
            (tenant_id, field_id),
        ).fetchall()
        return SimpleNamespace(
            profile_hash=hashlib.sha256(str([row[0] for row in ids]).encode()).hexdigest()
        )

    def count(self, table):
        assert table in {"soil_spatial_products", "soil_observations"}
        return self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


@pytest.fixture
def api(monkeypatch):
    store = Store()
    tenant = "11111111-1111-4111-8111-111111111111"
    monkeypatch.setattr(main, "_pool", store)
    monkeypatch.setattr(main, "_REQ_TENANT", SimpleNamespace(get=lambda: tenant))
    monkeypatch.setattr(main, "_require_service_token", lambda token: None)
    monkeypatch.setattr(main, "_require_field_tenant", AsyncMock(return_value=tenant))
    monkeypatch.setattr(soil_store, "tenant_transaction", store.scoped)
    monkeypatch.setattr(soil_store, "persist_observation_in_transaction", store.persist)
    monkeypatch.setattr(soil_store, "persist_observation", store.persist_separate)
    monkeypatch.setattr(soil_store, "rebuild_snapshot_in_transaction", store.rebuild)
    monkeypatch.setattr(soil_store, "rebuild_snapshot_locked", store.rebuild)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, store, tenant
    store.db.close()


def product(tenant, field="pivot-a", pid="product-a"):
    return {
        "product_id": pid,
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


def post(client, payload):
    return client.post(f"/v1/fields/{payload['field_id']}/soil/soilgrids-spatial", json=payload)


def test_exact_replay_returns_persisted_id(api):
    client, store, tenant = api
    p = product(tenant)
    a = post(client, p)
    b = post(client, {**p, "product_id": "new-client-id"})
    assert a.status_code == b.status_code == 201
    assert a.json() == b.json()
    assert store.count("soil_spatial_products") == store.count("soil_observations") == 1
    assert (
        json.loads(store.db.execute("SELECT payload FROM soil_spatial_products").fetchone()[0])[
            "product_id"
        ]
        == "product-a"
    )


def test_two_fields_same_geometry_do_not_share_observations(api):
    client, store, tenant = api
    a = post(client, product(tenant))
    b = post(client, product(tenant, "pivot-b", "product-b"))
    assert a.status_code == b.status_code == 201
    assert a.json()["observation_ids"] != b.json()["observation_ids"]
    assert store.count("soil_observations") == 2
    for reply, field in ((a, "pivot-a"), (b, "pivot-b")):
        row = store.db.execute(
            "SELECT field_id,source_id FROM soil_observations WHERE observation_id=?",
            (reply.json()["observation_ids"][0],),
        ).fetchone()
        assert tuple(row) == (field, reply.json()["product_id"])


def test_changed_product_refuses_without_overwrite(api):
    client, store, tenant = api
    p = product(tenant)
    assert post(client, p).status_code == 201
    p["layers"][0]["mean"] = 8.0
    assert post(client, p).status_code == 409
    original = json.loads(
        store.db.execute("SELECT payload FROM soil_spatial_products").fetchone()[0]
    )
    assert original["layers"][0]["mean"] == 7.0


def test_projection_failure_rolls_back_product_and_observation(api):
    client, store, tenant = api
    store.fail_projection = True
    assert post(client, product(tenant)).status_code == 500
    assert store.count("soil_spatial_products") == store.count("soil_observations") == 0


def test_unknown_field_refused(api):
    client, store, tenant = api
    main._require_field_tenant.return_value = None
    assert post(client, product(tenant)).status_code == 403
    assert store.count("soil_spatial_products") == 0


def test_duplicate_layer_refused(api):
    client, store, tenant = api
    p = product(tenant)
    p["layers"].append(dict(p["layers"][0]))
    assert post(client, p).status_code == 422
    assert store.count("soil_spatial_products") == 0


def test_legacy_same_field_reused_not_duplicated(api):
    client, store, tenant = api
    p = product(tenant)
    a = post(client, p)
    assert a.status_code == 201
    with store.db:
        store.db.execute(
            "UPDATE soil_observations SET idempotency_key=?",
            (f"soilgrids:synthetic-v1:{'a' * 64}:ph:0.0:30.0",),
        )
    b = post(client, p)
    assert b.status_code == 201 and a.json() == b.json()
    assert store.count("soil_observations") == 1


def test_legacy_other_field_does_not_hide_new_evidence(api):
    client, store, tenant = api
    assert post(client, product(tenant)).status_code == 201
    with store.db:
        store.db.execute(
            "UPDATE soil_observations SET idempotency_key=?",
            (f"soilgrids:synthetic-v1:{'a' * 64}:ph:0.0:30.0",),
        )
    b = post(client, product(tenant, "pivot-b", "product-b"))
    assert b.status_code == 201
    assert store.count("soil_observations") == 2


def test_corrupt_observation_provenance_refused(api):
    client, store, tenant = api
    p = product(tenant)
    assert post(client, p).status_code == 201
    with store.db:
        store.db.execute("UPDATE soil_observations SET provenance='{}'")
    assert post(client, p).status_code == 409


def test_other_tenant_cannot_reuse_product_id(api, monkeypatch):
    client, store, tenant = api
    assert post(client, product(tenant)).status_code == 201
    other = "22222222-2222-4222-8222-222222222222"
    monkeypatch.setattr(main, "_REQ_TENANT", SimpleNamespace(get=lambda: other))
    main._require_field_tenant.return_value = other
    assert post(client, product(other)).status_code == 409
    assert post(client, product(other, pid="product-other")).status_code == 201
    assert store.count("soil_spatial_products") == store.count("soil_observations") == 2


def get_product(client, field="pivot-a"):
    return client.get(f"/v1/fields/{field}/soil/soilgrids-spatial")


def test_spatial_readback_preserves_source_and_does_not_write(api):
    client, store, tenant = api
    p = product(tenant)
    assert post(client, p).status_code == 201
    assert post(client, product(tenant, "pivot-b", "product-b")).status_code == 201
    for field, pid in (("pivot-a", "product-a"), ("pivot-b", "product-b")):
        response = get_product(client, field)
        assert response.status_code == 200
        assert response.json()["field_id"] == field
        assert response.json()["product_id"] == pid
    assert store.count("soil_spatial_products") == store.count("soil_observations") == 2


def test_spatial_readback_requires_current_owner(api):
    client, store, tenant = api
    assert post(client, product(tenant)).status_code == 201
    main._require_field_tenant.return_value = None
    assert get_product(client).status_code == 403
    assert store.count("soil_spatial_products") == 1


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
def test_spatial_readback_rejects_corrupted_payload(api, key, value):
    client, store, tenant = api
    assert post(client, product(tenant)).status_code == 201
    with store.db:
        payload = json.loads(
            store.db.execute("SELECT payload FROM soil_spatial_products").fetchone()[0]
        )
        payload[key] = value
        store.db.execute("UPDATE soil_spatial_products SET payload=?", (json.dumps(payload),))
    assert get_product(client).status_code == 503
    assert store.count("soil_spatial_products") == store.count("soil_observations") == 1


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
def test_spatial_readback_rejects_missing_or_mismatched_projection(api, mutation):
    client, store, tenant = api
    assert post(client, product(tenant)).status_code == 201
    with store.db:
        store.db.execute(mutation)
    before = store.count("soil_observations")
    assert get_product(client).status_code == 503
    assert store.count("soil_observations") == before


def test_spatial_readback_excludes_other_product_types(api):
    client, store, tenant = api
    assert post(client, product(tenant)).status_code == 201
    with store.db:
        store.db.execute("UPDATE soil_spatial_products SET product_type='unrelated'")
    assert get_product(client).status_code == 404


def test_spatial_readback_does_not_fall_back_to_older_product(api):
    client, store, tenant = api
    p = product(tenant)
    assert post(client, p).status_code == 201
    newer = {**p, "dataset_version": "synthetic-v2", "product_id": "newer"}
    assert post(client, newer).status_code == 201
    with store.db:
        store.db.execute(
            "UPDATE soil_spatial_products SET created_at='2026-01-01' WHERE product_id='product-a'"
        )
        store.db.execute(
            "UPDATE soil_spatial_products SET created_at='2026-02-01' WHERE product_id='newer'"
        )
        store.db.execute("DELETE FROM soil_observations WHERE source_id='newer'")
    assert get_product(client).status_code == 503
    assert store.count("soil_observations") == 1


def test_spatial_readback_supports_legacy_projection(api):
    client, store, tenant = api
    assert post(client, product(tenant)).status_code == 201
    with store.db:
        store.db.execute(
            "UPDATE soil_observations SET idempotency_key=?",
            (f"soilgrids:synthetic-v1:{'a' * 64}:ph:0.0:30.0",),
        )
    assert get_product(client).status_code == 200
    assert store.count("soil_observations") == 1


def test_spatial_readback_is_tenant_scoped(api, monkeypatch):
    client, store, tenant = api
    assert post(client, product(tenant)).status_code == 201
    other = "22222222-2222-4222-8222-222222222222"
    monkeypatch.setattr(main, "_REQ_TENANT", SimpleNamespace(get=lambda: other))
    main._require_field_tenant.return_value = other
    assert get_product(client).status_code == 404
