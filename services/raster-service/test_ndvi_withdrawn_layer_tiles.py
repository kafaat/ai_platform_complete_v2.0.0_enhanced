"""Issued layer URLs must stop serving a product after confirmed withdrawal."""

import asyncio
from types import SimpleNamespace

import db_persist
import ndvi_revision
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from layer_lookup import resolve_field_layer
from raster_security_context import REQ_TENANT
from raster_settings import TRANSPARENT_PNG
from routers import tiles

TENANT = "00000000-0000-0000-0000-000000000001"
FOREIGN = "00000000-0000-0000-0000-000000000002"
FIELD = "field-withdrawn-layer"
LAYER = "issued-ndvi-layer"
DAY = "2026-01-03"


@pytest.fixture
def published_layer(monkeypatch, tmp_path):
    signed = {
        "field_id": FIELD,
        "tenant_id": TENANT,
        "index": "ndvi",
        "cog_url": "https://objects.example/signed-ndvi.tif",
        "acquisition_date": DAY,
        "scene_id": "cdse:sh:123",
        "geometry_revision": 1,
        "field_geometry_hash": "field-aoi",
        "algorithm_version": ndvi_revision.SIGNED_NATIVE,
        "signed_ndvi_verified": True,
        "asset_status": "ready",
        "valid_pixel_ratio": 1.0,
    }
    layers = {LAYER: signed}
    monkeypatch.setattr(tiles, "LAYERS", layers)
    monkeypatch.setattr(tiles, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(tiles, "TITILER_URL", "https://titiler.example")
    fetched = []

    async def owner(layer_id):
        # Ownership is an external read; the route's authorization is real.
        return TENANT if layer_id == LAYER else None

    async def fetch(cog_url, *args, **kwargs):
        fetched.append(cog_url)
        return TRANSPARENT_PNG

    monkeypatch.setattr(db_persist, "layer_owner_tenant", owner)
    monkeypatch.setattr(tiles, "fetch_registered_cog_tile", fetch)
    app = FastAPI()

    @app.middleware("http")
    async def tenant_context(request, call_next):
        token = REQ_TENANT.set(request.headers.get("X-Tenant-Id"))
        try:
            return await call_next(request)
        finally:
            REQ_TENANT.reset(token)

    app.include_router(tiles.router)
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client, layers=layers, signed=signed, fetched=fetched, root=tmp_path
        )


def request_layer(fixture, path, *, tenant=TENANT):
    if path == "cached_png":
        directory = fixture.root / LAYER
        directory.mkdir(exist_ok=True)
        (directory / "1_0_0.png").write_bytes(TRANSPARENT_PNG)
    url = f"/v1/layers/{LAYER}/tilejson" if path == "tilejson" else f"/v1/tiles/{LAYER}/1/0/0.png"
    return fixture.client.get(url, headers={"X-Tenant-Id": tenant})


@pytest.mark.parametrize("path", ["cached_png", "remote_png", "tilejson"])
def test_confirmed_ndvi_withdrawal_revokes_existing_layer_urls(monkeypatch, published_layer, path):
    fixture = published_layer
    legacy = {
        **fixture.signed,
        "cog_url": "https://objects.example/legacy-ndvi.tif",
        "algorithm_version": ndvi_revision.LEGACY_NATIVE,
        "signed_ndvi_verified": False,
    }

    async def fetch(*args, **kwargs):
        # A successful durable selection identifies the ready predecessor.
        return legacy

    monkeypatch.setattr(db_persist, "fetch_latest_asset", fetch)
    selected = asyncio.run(
        resolve_field_layer(
            FIELD,
            "ndvi",
            DAY,
            layers=fixture.layers,
            field_layers={FIELD: [LAYER]},
            tenant_getter=lambda: TENANT,
            logger=None,
            object_store_module=SimpleNamespace(exists_locally=lambda _: True),
        )
    )
    assert selected["cog_url"] == legacy["cog_url"]
    assert fixture.signed["asset_status"] == "stale"
    response = request_layer(fixture, path)
    assert response.status_code == 404
    assert fixture.fetched == []


@pytest.mark.parametrize("status", ["pending", "failed"])
@pytest.mark.parametrize("path", ["cached_png", "remote_png", "tilejson"])
def test_unpublished_layer_never_serves_pixels_or_a_tile_template(published_layer, status, path):
    fixture = published_layer
    fixture.signed["asset_status"] = status
    response = request_layer(fixture, path)
    assert response.status_code == 404
    assert fixture.fetched == []


@pytest.mark.parametrize("status", [None, "ready"])
@pytest.mark.parametrize("path", ["cached_png", "remote_png", "tilejson"])
def test_ready_legacy_layer_remains_addressable_by_issued_id(published_layer, status, path):
    fixture = published_layer
    fixture.signed.update(
        algorithm_version=ndvi_revision.LEGACY_NATIVE,
        signed_ndvi_verified=False,
        asset_status=status,
    )
    response = request_layer(fixture, path)
    assert response.status_code == 200
    if path == "tilejson":
        assert response.json()["tiles"][0].startswith(f"/api/raster/v1/tiles/{LAYER}/")
    else:
        assert response.content == TRANSPARENT_PNG


@pytest.mark.parametrize("path", ["cached_png", "remote_png", "tilejson"])
def test_withdrawn_layer_still_enforces_tenant_ownership_first(published_layer, path):
    fixture = published_layer
    fixture.signed["asset_status"] = "stale"
    response = request_layer(fixture, path, tenant=FOREIGN)
    assert response.status_code == 403
    assert fixture.fetched == []


@pytest.mark.parametrize("day", [None, "not-a-day"])
def test_an_undated_layer_is_asked_for_as_undated(monkeypatch, day):
    import raster_layer_publication as publication

    days = []

    async def row(_layer, _sql, _tenant, _field, _uri, _index, asked, *_identity):
        days.append(asked)

    monkeypatch.setattr(db_persist, "DATABASE_URL", "configured-test")
    monkeypatch.setattr(publication, "_require_row", row)
    layer = {"tenant_id": TENANT, "field_id": FIELD, "index": "ndmi", "cog_url": "file:///a.tif"}
    layer["acquisition_date"] = day
    asyncio.run(publication.require_native_layer_publication(layer, tenant_id=TENANT))
    assert days == [None]


@pytest.mark.parametrize(
    ("layer", "asked"),
    [
        ({"cog_url": "file:///a.tif"}, "file:///a.tif"),
        ({"raster_url": "file:///b.tif"}, "file:///b.tif"),
        ({"cog_url": "file:///a.tif", "raster_url": "file:///b.tif"}, "file:///a.tif"),
        ({"cog_url": "file:///a.tif", "tenant_id": None}, None),
        ({}, None),
    ],
)
def test_another_producers_layer_is_asked_for_under_the_file_it_names(monkeypatch, layer, asked):
    """Under either key. A tenant image without a file cannot be verified."""
    import raster_layer_publication as publication

    files = []

    async def row(_layer, sql, tenant, field, cog_uri, index, day, *identity):
        assert (sql, tenant, field) == (publication._OWN_PRODUCT, TENANT, FIELD)
        assert (index, day.isoformat(), identity) == ("ndmi", DAY, (None,) * 4)
        files.append(cog_uri)

    monkeypatch.setattr(db_persist, "DATABASE_URL", "configured-test")
    monkeypatch.setattr(publication, "_require_row", row)
    missing_file = not layer
    layer = {
        "tenant_id": TENANT,
        "field_id": FIELD,
        "index": "ndmi",
        "acquisition_date": DAY,
        **layer,
    }
    if missing_file:
        with pytest.raises(HTTPException) as failure:
            asyncio.run(publication.require_native_layer_publication(layer, tenant_id=TENANT))
        assert failure.value.status_code == 503 and not files
        return
    asyncio.run(publication.require_native_layer_publication(layer, tenant_id=TENANT))
    assert files == ([asked] if asked else [])
