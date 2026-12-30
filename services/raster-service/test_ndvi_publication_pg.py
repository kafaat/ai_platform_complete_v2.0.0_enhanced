"""Independent ASGI registries must consult durable native NDVI publication state.

These are two application instances/event loops in one test process, with real
PostgreSQL and separate layer maps. The remote tile renderer alone is substituted.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import os
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import db_persist as db
import ndvi_revision
import pytest
import raster_read_pool
from fastapi import FastAPI
from fastapi.testclient import TestClient
from layer_lookup import resolve_field_layer
from raster_security_context import REQ_TENANT
from raster_settings import TRANSPARENT_PNG
from routers import tiles

DB = os.getenv("RASTER_TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DB, reason="restricted PostgreSQL required"),
]
DAY = "2025-03-15"
MASK = "cdse-native-scl-datamask/2"
PATHS = ("cached_png", "remote_png", "tilejson")


@asynccontextmanager
async def connection(tenant):
    conn = await asyncpg.connect(DB, statement_cache_size=0)
    try:
        await conn.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
        yield conn
    finally:
        await conn.close()


@pytest.fixture
def publication(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DATABASE_URL", DB)
    monkeypatch.setenv("RASTER_READ_POOL_SIZE", "0")
    tenant, layer_id = str(uuid4()), "native-" + uuid4().hex
    layer = {
        "tenant_id": tenant,
        "field_id": "fld_" + uuid4().hex,
        "index": "ndvi",
        "cog_url": "https://objects.example/" + layer_id + ".tif",
        "acquisition_date": DAY,
        "scene_id": "cdse:sh:123",
        "algorithm_version": ndvi_revision.SIGNED_NATIVE,
        "qa_mask_version": MASK,
        "geometry_revision": 1,
        "field_geometry_hash": "geometry-a",
        "valid_pixel_ratio": 0.8,
        "signed_ndvi_verified": True,
        "asset_status": "ready",
    }
    tenants = {tenant}
    stack = ExitStack()

    def insert(row, status="ready", index="ndvi"):
        key = uuid4().hex
        tenants.add(row["tenant_id"])
        qa = {
            "scene_id": row["scene_id"],
            "acquisition_datetime": row["acquisition_date"] + "T07:00:00Z",
            "algorithm_version": row["algorithm_version"],
            "qa_mask_version": MASK,
            "native_valid_pixels": 20,
            "input_checksum": "a" * 64,
            "request_sha256": "b" * 64,
        }
        provenance = {
            "provider": "cdse",
            "current_cog_uri": row["cog_url"],
            "observation_payload": {"tenant_id": row["tenant_id"], "field_id": row["field_id"]},
            "stats": {"cloud_mask_applied": True, "cdse_native_qa": qa},
        }
        assert asyncio.run(
            db.insert_raster_asset(
                field_id=row["field_id"],
                tenant_id=row["tenant_id"],
                scene_id=row["scene_id"],
                acquisition_date=row["acquisition_date"],
                satellite="sentinel-2",
                index_name=index,
                cloud_pct=0.0,
                srid=4326,
                cog_uri=row["cog_url"],
                bands={},
                nodata=None,
                footprint=None,
                provenance=provenance,
                valid_pixel_ratio=0.8,
                geometry_revision=row["geometry_revision"],
                field_geometry_hash=row["field_geometry_hash"],
                algorithm_version=row["algorithm_version"],
                qa_mask_version=MASK,
                product_identity_key=key,
                processing_job_id=layer_id,
                asset_status=status,
            )
        )
        return key

    def change(key, owner, outcome):
        async def run():
            async with connection(owner) as conn:
                if outcome == "deleted":
                    await conn.execute(
                        "DELETE FROM raster_assets WHERE tenant_id=$1::uuid AND product_identity_key=$2",
                        owner,
                        key,
                    )
                elif outcome == "invalid_receipt":
                    await conn.execute(
                        "UPDATE raster_assets SET provenance=jsonb_set(provenance,"
                        "'{stats,cdse_native_qa,input_checksum}', '\"invalid\"') "
                        "WHERE tenant_id=$1::uuid AND product_identity_key=$2",
                        owner,
                        key,
                    )
                elif outcome == "empty":
                    await conn.execute(
                        "UPDATE raster_assets SET valid_pixel_ratio=0 "
                        "WHERE tenant_id=$1::uuid AND product_identity_key=$2",
                        owner,
                        key,
                    )
                else:
                    await conn.execute(
                        "UPDATE raster_assets SET asset_status=$3 "
                        "WHERE tenant_id=$1::uuid AND product_identity_key=$2",
                        owner,
                        key,
                        outcome,
                    )

        asyncio.run(run())

    def worker(row=None):
        name = "ndvi_worker_" + uuid4().hex
        spec = importlib.util.spec_from_file_location(name, tiles.__file__)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.LAYERS = {layer_id: copy.deepcopy(row or layer)}
        root = tmp_path / name
        root.mkdir()
        module.UPLOAD_DIR = str(root)
        module.TITILER_URL = "https://titiler.example"
        rendered = []

        async def remote_tile(uri, *_args, **_kwargs):
            rendered.append(uri)
            return TRANSPARENT_PNG

        module.fetch_registered_cog_tile = remote_tile

        @asynccontextmanager
        async def lifespan(_app):
            async with raster_read_pool.serve(DB):
                yield

        app = FastAPI(lifespan=lifespan)

        @app.middleware("http")
        async def request_tenant(request, call_next):
            token = REQ_TENANT.set(request.headers.get("X-Tenant-Id"))
            try:
                return await call_next(request)
            finally:
                REQ_TENANT.reset(token)

        app.include_router(module.router)
        client = stack.enter_context(TestClient(app))
        return SimpleNamespace(module=module, client=client, root=root, rendered=rendered)

    def request(instance, path, owner=tenant):
        if path == "cached_png":
            directory = instance.root / layer_id
            directory.mkdir(exist_ok=True)
            (directory / "1_0_0.png").write_bytes(TRANSPARENT_PNG)
        url = (
            f"/v1/layers/{layer_id}/tilejson"
            if path == "tilejson"
            else f"/v1/tiles/{layer_id}/1/0/0.png"
        )
        return instance.client.get(url, headers={"X-Tenant-Id": owner})

    primary = insert(layer)
    try:
        yield SimpleNamespace(
            connection=connection,
            tenant=tenant,
            layer_id=layer_id,
            layer=layer,
            primary=primary,
            insert=insert,
            change=change,
            worker=worker,
            request=request,
        )
    finally:
        stack.close()

        async def clear():
            for owner in tenants:
                async with connection(owner) as conn:
                    await conn.execute("DELETE FROM raster_assets WHERE tenant_id=$1::uuid", owner)

        asyncio.run(clear())


@pytest.mark.parametrize("pool_size", [0, 1])
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    "outcome", ["stale", "failed", "pending", "deleted", "invalid_receipt", "empty"]
)
def test_uninformed_worker_rechecks_durable_publication(
    monkeypatch, publication, pool_size, path, outcome
):
    case = publication
    monkeypatch.setenv("RASTER_READ_POOL_SIZE", str(pool_size))
    first, second = case.worker(), case.worker()
    for instance in (first, second):
        assert case.request(instance, path).status_code == 200
    assert first.module.LAYERS is not second.module.LAYERS
    case.change(case.primary, case.tenant, outcome)
    resolved = asyncio.run(
        resolve_field_layer(
            case.layer["field_id"],
            "ndvi",
            DAY,
            layers=first.module.LAYERS,
            field_layers={case.layer["field_id"]: [case.layer_id]},
            tenant_getter=lambda: case.tenant,
            logger=None,
            object_store_module=SimpleNamespace(exists_locally=lambda _uri: True),
        )
    )
    assert resolved is None
    assert first.module.LAYERS[case.layer_id]["asset_status"] == "stale"
    assert second.module.LAYERS[case.layer_id]["asset_status"] == "ready"
    before = len(second.rendered)
    response = case.request(second, path)
    assert response.status_code == 404
    assert len(second.rendered) == before
    assert second.module.LAYERS[case.layer_id]["asset_status"] == "stale"


@pytest.mark.parametrize(
    "dimension",
    [
        "tenant_id",
        "field_id",
        "acquisition_date",
        "scene_id",
        "geometry_revision",
        "field_geometry_hash",
        "cog_url",
        "algorithm_version",
    ],
)
def test_other_observation_cannot_authorize_or_revoke_issued_url(publication, dimension):
    case = publication
    changes = {
        "tenant_id": str(uuid4()),
        "field_id": "fld_other",
        "acquisition_date": "2025-03-16",
        "scene_id": "cdse:sh:456",
        "geometry_revision": 2,
        "field_geometry_hash": "geometry-b",
        "cog_url": "https://objects.example/other.tif",
        "algorithm_version": ndvi_revision.LEGACY_NATIVE,
    }
    other = {**case.layer, dimension: changes[dimension]}
    case.change(case.primary, case.tenant, "deleted")
    other_key = case.insert(other)
    unknown = case.worker()
    assert case.request(unknown, "remote_png").status_code == 404
    assert unknown.rendered == []
    case.insert(case.layer)
    case.change(other_key, other["tenant_id"], "failed")
    healthy = case.worker()
    assert case.request(healthy, "remote_png").status_code == 200
    assert healthy.rendered == [case.layer["cog_url"]]


@pytest.mark.parametrize(
    "missing",
    [
        "index",
        "algorithm_version",
        "tenant_id",
        "field_id",
        "acquisition_date",
        "scene_id",
        "cog_url",
        "field_geometry_hash",
    ],
)
def test_incomplete_signed_identity_is_not_a_legacy_escape(publication, missing):
    case = publication
    incomplete = {**case.layer, missing: None}
    instance = case.worker(incomplete)
    assert case.request(instance, "cached_png").status_code == 404
    assert instance.rendered == []


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("unavailable", ["refused", "unconfigured"])
def test_signed_authority_outage_blocks_without_confirming_withdrawal(
    monkeypatch, publication, path, unavailable
):
    case = publication
    instance = case.worker()
    assert case.request(instance, path).status_code == 200

    async def authorized(_layer_id):
        # Isolate publication availability after successful independent authorization.
        return case.tenant

    monkeypatch.setattr(db, "layer_owner_tenant", authorized)
    monkeypatch.setattr(
        db,
        "DATABASE_URL",
        "postgresql://127.0.0.1:1/unreachable" if unavailable == "refused" else "",
    )
    before = len(instance.rendered)
    response = case.request(instance, path)
    assert response.status_code == 503
    assert len(instance.rendered) == before
    assert instance.module.LAYERS[case.layer_id]["asset_status"] == "ready"
    monkeypatch.setattr(db, "DATABASE_URL", DB)
    assert case.request(instance, path).status_code == 200


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("index", ["ndvi", "ndmi"])
@pytest.mark.parametrize("outcome", ["stale", "deleted", "empty", "rewritten"])
def test_an_issued_address_of_any_producer_follows_its_own_row(publication, path, index, outcome):
    """No request for the field has come since: the address itself asks."""
    case = publication
    row = {
        **case.layer,
        "index": index,
        "algorithm_version": "another-producer/1",
        "cog_url": f"https://objects.example/{index}-{case.layer_id}.tif",
        "signed_ndvi_verified": False,
    }
    key = case.insert(row, index=index)
    instance = case.worker(row)
    assert case.request(instance, path).status_code == 200
    # Another file of the same observation neither revokes this address nor stands for it.
    other = case.insert({**row, "cog_url": "https://objects.example/other.tif"}, index=index)
    case.change(other, case.tenant, "stale")
    assert case.request(instance, path).status_code == 200
    case.change(other, case.tenant, "ready")
    if outcome == "rewritten":

        async def rewrite():
            async with case.connection(case.tenant) as conn:
                done = await conn.execute(
                    "UPDATE raster_assets SET cog_uri='https://objects.example/new.tif' "
                    "WHERE product_identity_key=$1",
                    key,
                )
                assert done == "UPDATE 1"

        asyncio.run(rewrite())
    else:
        case.change(key, case.tenant, outcome)
    before = len(instance.rendered)
    assert case.request(instance, path).status_code == 404
    assert len(instance.rendered) == before


@pytest.mark.parametrize("path", PATHS)
def test_an_outage_does_not_confirm_another_producers_withdrawal(monkeypatch, publication, path):
    case = publication
    row = {
        **case.layer,
        "algorithm_version": "another-producer/1",
        "cog_url": "https://objects.example/another.tif",
        "signed_ndvi_verified": False,
    }
    case.insert(row)
    instance = case.worker(row)

    async def authorized(_layer_id):
        return case.tenant

    monkeypatch.setattr(db, "layer_owner_tenant", authorized)
    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://127.0.0.1:1/unreachable")
    assert case.request(instance, path).status_code == 503
    assert instance.module.LAYERS[case.layer_id]["asset_status"] == "ready"
    monkeypatch.setattr(db, "DATABASE_URL", DB)
    assert case.request(instance, path).status_code == 200


@pytest.mark.parametrize("index", ["ndmi", "ndvi"])
@pytest.mark.parametrize("asked", [DAY, "latest"])
def test_an_image_read_once_is_not_built_on_after_another_worker_withdrew_it(
    monkeypatch, publication, index, asked
):
    """A prescription and the maps read by field and day, not by the issued address."""
    case = publication
    case.change(case.primary, case.tenant, "deleted")
    said = {"index": index, "algorithm_version": "another-producer/1", "scene_id": "s"}
    row = {**case.layer, **said, "cog_url": "https://objects.example/new.tif"}
    before = {**row, "cog_url": "https://objects.example/before.tif"}
    before["acquisition_date"] = "2025-03-01"
    key = case.insert(row, index=index)
    case.insert(before, index=index)
    layers, by_field = {}, {}

    def resolve():
        return asyncio.run(
            resolve_field_layer(
                row["field_id"],
                index,
                asked,
                layers=layers,
                field_layers=by_field,
                tenant_getter=lambda: case.tenant,
                logger=None,
                object_store_module=SimpleNamespace(exists_locally=lambda _uri: True),
            )
        )

    assert [resolve()["cog_url"] for _ in range(2)] == [row["cog_url"]] * 2
    case.change(key, case.tenant, "stale")
    left = before["cog_url"] if asked == "latest" else None
    assert (resolve() or {}).get("cog_url") == left
    # Nor does an outage bring the withdrawn one back.
    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://127.0.0.1:1/unreachable")
    with pytest.raises(ConnectionError):
        resolve()
    monkeypatch.setattr(db, "DATABASE_URL", DB)
    assert (resolve() or {}).get("cog_url") == left


@pytest.mark.parametrize("path", PATHS)
def test_protected_publication_responses_are_not_cached(publication, path):
    case = publication
    response = case.request(case.worker(), path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("path", PATHS)
def test_explicit_ready_legacy_remains_addressable_with_signed_successor(publication, path):
    case = publication
    old = {
        **case.layer,
        "algorithm_version": ndvi_revision.LEGACY_NATIVE,
        "cog_url": "https://objects.example/old.tif",
        "signed_ndvi_verified": False,
    }
    case.insert(old)
    instance = case.worker(old)
    assert case.request(instance, path).status_code == 200
    if path == "remote_png":
        assert instance.rendered == [old["cog_url"]]


def test_publication_uses_raw_cog_identity_and_resets_pooled_tenant(monkeypatch, publication):
    case = publication
    monkeypatch.setenv("RASTER_READ_POOL_SIZE", "1")
    instance = case.worker()
    monkeypatch.setattr(
        instance.module, "public_cog_url", lambda _uri: "https://cdn.example/display.tif"
    )
    assert case.request(instance, "remote_png").status_code == 200
    assert instance.rendered == ["https://cdn.example/display.tif"]

    async def probe():
        lease = await raster_read_pool.connect(DB, db._connect)
        try:
            return await lease.fetchval("SELECT current_setting('app.current_tenant',true)")
        finally:
            await lease.close()

    assert not instance.client.portal.call(probe)
    assert case.request(instance, "remote_png", owner=str(uuid4())).status_code == 403
    assert not instance.client.portal.call(probe)


@pytest.mark.parametrize("column", ["index", "acquisition_date", "scene_id", "geometry_revision"])
def test_a_reused_uri_does_not_authorize_an_old_layer(publication, column):
    case = publication
    first = {**case.layer, "algorithm_version": "other/1", "signed_ndvi_verified": False}
    worker = case.worker(first)
    key = case.insert(first)
    assert case.request(worker, "cached_png").status_code == 200
    case.change(key, case.tenant, "stale")
    values = {
        "index": "ndmi",
        "acquisition_date": "2025-02-01",
        "scene_id": "other",
        "geometry_revision": 2,
    }
    second = {**first, column: values[column]}
    case.insert(second, index=second["index"])
    assert case.request(worker, "cached_png").status_code == 404
