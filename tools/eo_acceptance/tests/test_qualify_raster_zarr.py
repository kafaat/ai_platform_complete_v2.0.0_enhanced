"""Focused owner and physical-corruption tests for the read-only bridge."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tools.eo_acceptance import qualify_raster_zarr as bridge

TENANT = str(uuid4())
FIELD = "fld_qualify"


@pytest.fixture
def fixture(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    file = source / "test.tif"
    file.write_bytes(b"fixture only")
    layer = {
        "asset_status": "ready",
        "index": "ndmi",
        "acquisition_date": "2026-01-01",
        "_catalogue_version": (1, "3"),
        "cog_url": file.as_uri(),
    }
    calls = []

    async def owner(field_id):
        calls.append(("owner", field_id))
        return TENANT

    async def fetch(fid, idx, **kw):
        calls.append(("fetch", fid, idx, kw))
        return dict(layer)

    async def confirm(reads):
        calls.append(("confirm", reads[0][0]["_catalogue_version"], reads[0][1]))

    db = SimpleNamespace(
        field_owner_tenant=owner,
        fetch_latest_asset=fetch,
        confirm_asset_versions=confirm,
    )
    store = SimpleNamespace(to_gdal_path=lambda uri: uri.removeprefix("file://"))
    args = {
        "db": db,
        "store": store,
        "tenant_id": TENANT,
        "field_id": FIELD,
        "indicator": "ndmi",
        "date": "2026-01-01",
        "fixture_root": source,
        "output": tmp_path / "bundle",
    }
    return SimpleNamespace(file=file, layer=layer, calls=calls, args=args)


def test_owner_mismatch_stops_before_read_or_output(fixture):
    async def other(_field):
        return str(uuid4())

    fixture.args["db"].field_owner_tenant = other
    with pytest.raises(ValueError, match="field_owner_mismatch"):
        asyncio.run(bridge.qualify_ready_asset(**fixture.args))
    assert fixture.calls == [] and not fixture.args["output"].exists()


@pytest.mark.parametrize("state", ["pending", "failed", "stale"])
def test_not_ready_stops_before_open(fixture, state):
    fixture.layer["asset_status"] = state
    with pytest.raises(ValueError, match="ready_asset_required"):
        asyncio.run(bridge.qualify_ready_asset(**fixture.args))
    assert fixture.calls[1][3] == {
        "date": "2026-01-01",
        "tenant_id": TENANT,
        "required": True,
    }
    assert not fixture.args["output"].exists()


def test_source_outside_qualification_root_rejected(fixture, tmp_path):
    outside = tmp_path / "outside.tif"
    outside.write_bytes(b"outside")
    fixture.layer["cog_url"] = outside.as_uri()
    with pytest.raises(ValueError, match="outside_fixture_root"):
        asyncio.run(bridge.qualify_ready_asset(**fixture.args))
    assert not fixture.args["output"].exists()


def test_explicit_date_not_changed(fixture):
    fixture.layer["acquisition_date"] = "2026-01-02"
    with pytest.raises(ValueError, match="catalogue_date_mismatch"):
        asyncio.run(bridge.qualify_ready_asset(**fixture.args))
    assert not fixture.args["output"].exists()


def test_source_symlinked_parent_is_rejected(fixture, tmp_path):
    linked = fixture.args["fixture_root"] / "linked"
    external = tmp_path / "external"
    external.mkdir()
    (external / "x.tif").write_bytes(b"wrong source")
    linked.symlink_to(external, target_is_directory=True)
    fixture.layer["cog_url"] = (linked / "x.tif").as_uri()
    with pytest.raises(ValueError, match="unsafe_fixture_link"):
        asyncio.run(bridge.qualify_ready_asset(**fixture.args))
    assert not fixture.args["output"].exists()


def test_existing_output_is_never_replaced(fixture):
    destination = fixture.args["output"]
    destination.mkdir()
    with pytest.raises(ValueError, match="output_exists"):
        asyncio.run(bridge.qualify_ready_asset(**fixture.args))
    assert destination.is_dir() and not list(destination.iterdir()) and not fixture.calls


def test_cloud_store_not_qualified(fixture, monkeypatch):
    fixture.layer["cog_url"] = "s3://not-an-authorized-fixture/asset.tif"
    with pytest.raises(ValueError, match="unqualified_source_store"):
        asyncio.run(bridge.qualify_ready_asset(**fixture.args))
    assert not fixture.args["output"].exists()

    # The positive admission is a pure guard test, not a remote-read claim.
    bucket = "geo-r14-" + "a" * 32
    uri = f"s3://{bucket}/synthetic/indicator.tif"
    endpoint = "http://127.0.0.1:19000"
    settings = {
        "GEO_R17_REMOTE_READY_LIVE_REQUIRED": "1",
        "SAHOOL_S3_ACCEPTANCE_DISPOSABLE": "1",
        "S3_TEST_HOST_PORT": "19000",
        "S3_TEST_PROJECT": "sahool-s3-acceptance-1234abcd",
        "S3_TEST_IMAGE_ID": "sha256:" + "0" * 64,
        "S3_BUCKET": bucket,
        "S3_ENDPOINT": endpoint,
        "S3_ALLOW_FILE_FALLBACK": "false",
        "S3_USE_SSL": "false",
        "S3_ALLOW_PLAINTEXT_LOOPBACK": "true",
        "S3_ACCESS_KEY": "disposable-test-key",
        "S3_SECRET_KEY": "disposable-test-secret",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    store = SimpleNamespace(**settings)
    root = fixture.args["fixture_root"]
    assert bridge._source_path(uri, root, store, remote_fixture_uri=uri) == uri
    # Even with env opt-in, the default bridge cannot select a remote row.
    with pytest.raises(ValueError, match="unqualified_source_store"):
        bridge._source_path(uri, root, store)
    for wrong in (
        fixture.file.as_uri(),
        "s3://production/synthetic/indicator.tif",
        uri + "?version=other",
        uri.replace("indicator", "../indicator"),
    ):
        with pytest.raises(ValueError, match="remote_fixture_uri_mismatch"):
            bridge._source_path(wrong, root, store, remote_fixture_uri=uri)
    for name, wrong in (
        ("GEO_R17_REMOTE_READY_LIVE_REQUIRED", "0"),
        ("SAHOOL_S3_ACCEPTANCE_DISPOSABLE", "0"),
        ("S3_TEST_PROJECT", "production"),
        ("S3_TEST_IMAGE_ID", "not-a-digest"),
        ("S3_TEST_HOST_PORT", "9000@external.invalid"),
        ("S3_ENDPOINT", "https://external.invalid"),
        ("S3_ALLOW_FILE_FALLBACK", "true"),
    ):
        with monkeypatch.context() as context:
            context.setenv(name, wrong)
            with pytest.raises(ValueError):
                bridge._source_path(uri, root, store, remote_fixture_uri=uri)
    with pytest.raises(ValueError, match="remote_fixture_store_mismatch"):
        bridge._source_path(
            uri,
            root,
            SimpleNamespace(**dict(settings, S3_BUCKET="production")),
            remote_fixture_uri=uri,
        )


def test_owner_row_change_cannot_finalize_bundle(fixture, monkeypatch):
    """Even a successful conversion may not override the row's new version."""
    created = []

    def pretend_materialize(*args, **kwargs):
        root = args[1]
        (root / "partial").write_bytes(b"only staged")
        created.append(root)
        return "digest", {}, ("version",)

    async def moved(_reads):
        raise ConnectionError("raster_publication_changed")

    monkeypatch.setattr(bridge, "_materialize", pretend_materialize)
    fixture.args["db"].confirm_asset_versions = moved
    with pytest.raises(ConnectionError, match="raster_publication_changed"):
        asyncio.run(bridge.qualify_ready_asset(**fixture.args))
    assert created and not created[0].exists() and not fixture.args["output"].exists()

    async def unchanged(_reads):
        return None

    fixture.args["db"].confirm_asset_versions = unchanged
    fixture.args["store"].version = lambda uri: ("different",)
    with pytest.raises(ValueError, match="source_version_changed"):
        asyncio.run(bridge.qualify_ready_asset(**fixture.args))
    assert len(created) == 2 and not created[1].exists() and not fixture.args["output"].exists()


def _manifest_for_fake_zarr(root):
    """Pure integrity tests run even in environments without Dask/Zarr."""
    zarr = root / "data.zarr"
    zarr.mkdir()
    (zarr / "chunk").write_bytes(b"first exact bytes")
    manifest = {
        "schema": "sahool.eo.ready_cog_zarr_qualification/1",
        "chunk_files_sha256": bridge._inventory(zarr),
    }
    (root / "manifest.json").write_text(json.dumps(manifest))
    return hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest()


@pytest.mark.parametrize("mutation", ["changed", "missing", "extra", "manifest", "symlink"])
def test_bundle_rejects_physical_or_manifest_tampering(tmp_path, mutation):
    digest = _manifest_for_fake_zarr(tmp_path)
    assert bridge.verify_bundle(tmp_path, digest)
    chunk = tmp_path / "data.zarr" / "chunk"
    if mutation == "changed":
        chunk.write_bytes(b"altered")
    elif mutation == "missing":
        chunk.unlink()
    elif mutation == "extra":
        (chunk.parent / "extra").write_bytes(b"unexpected")
    elif mutation == "manifest":
        (tmp_path / "manifest.json").write_text("{}")
    else:
        external = tmp_path / "outside"
        external.write_bytes(chunk.read_bytes())
        chunk.unlink()
        chunk.symlink_to(external)
    with pytest.raises(ValueError):
        bridge.verify_bundle(tmp_path, digest)


def _live_requirements():
    for name in ("dask", "xarray", "zarr", "numpy", "rasterio"):
        if os.getenv("GEO_ZARR_LIVE_REQUIRED") == "1":
            __import__(name)  # explicit live CI: missing dependency must fail
        else:
            pytest.importorskip(name)


def _raster_owner_modules(monkeypatch):
    directory = Path(__file__).resolve().parents[3] / "services" / "raster-service"
    monkeypatch.syspath_prepend(str(directory))
    import cog_writer
    import object_store

    # The qualification test must never write a configured cloud store.
    assert not object_store.enabled()
    return cog_writer, object_store


def _write_actual_cog(cog_writer, output):
    import numpy as np
    from rasterio.transform import from_origin

    values = np.arange(70 * 73, dtype="float32").reshape(70, 73) / (70 * 73)
    values[0:2, :] = np.nan
    values[13, 37] = np.nan
    wrote = cog_writer.write_cog(
        values, str(output), from_origin(400000, 1600000, 10, 10), crs="EPSG:32638"
    )
    assert wrote["written"] and wrote["validation"]["valid"] is True
    return int(np.isfinite(values).sum()), int(np.isnan(values).sum())


def test_live_cog_dask_zarr_exact_roundtrip(fixture, monkeypatch):
    _live_requirements()
    cog_writer, object_store = _raster_owner_modules(monkeypatch)
    valid, nodata = _write_actual_cog(cog_writer, fixture.file)
    fixture.args["store"] = object_store
    # All clipped-field pixels are valid; the bounding grid includes pixels
    # outside the field. The canonical catalogue can legitimately report 1.
    fixture.layer["valid_pixel_ratio"] = 1.0
    evidence = asyncio.run(bridge.qualify_ready_asset(**fixture.args))
    assert evidence["valid_pixels"] == valid and evidence["nodata_pixels"] == nodata
    assert evidence["catalogue_valid_pixel_ratio"] == 1.0
    assert evidence["observed_grid_valid_ratio"] == valid / (valid + nodata) < 1.0
    assert evidence["dask_tasks"] > 0
    assert fixture.calls[-2:] == [("confirm", (1, "3"), "2026-01-01"), ("owner", FIELD)]
    result = fixture.args["output"]
    digest = evidence["manifest_sha256"]
    assert bridge.verify_bundle(result, digest)["source_cog_sha256"] == bridge._file_hash(
        fixture.file
    )
    # Mutate a real compressed chunk, not a simulated array: rejection before use.
    chunk = next((result / "data.zarr" / "indicator").glob("[0-9]*"))
    chunk.unlink()
    with pytest.raises(ValueError, match="zarr_chunk_digest_mismatch"):
        bridge.verify_bundle(result, digest)


def test_live_rejects_non_cog_layout(fixture, monkeypatch):
    _live_requirements()
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin

    _, object_store = _raster_owner_modules(monkeypatch)
    with rasterio.open(
        fixture.file,
        "w",
        driver="GTiff",
        height=70,
        width=73,
        count=1,
        crs="EPSG:32638",
        transform=from_origin(400000, 1600000, 10, 10),
        dtype="float32",
    ) as dst:
        dst.write(np.ones((70, 73), dtype="float32"), 1)
    fixture.args["store"] = object_store
    with pytest.raises(ValueError, match="unqualified_cog_layout"):
        asyncio.run(bridge.qualify_ready_asset(**fixture.args))
    assert not fixture.args["output"].exists()


def test_live_rejects_unmasked_nonfinite_pixel(fixture, monkeypatch):
    _live_requirements()
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin

    _, object_store = _raster_owner_modules(monkeypatch)
    with rasterio.open(
        fixture.file,
        "w",
        driver="GTiff",
        height=70,
        width=73,
        count=1,
        crs="EPSG:32638",
        transform=from_origin(400000, 1600000, 10, 10),
        dtype="float32",
    ) as dst:
        unmasked = np.ones((70, 73), dtype="float32")
        unmasked[13, 37] = np.inf
        dst.write(unmasked, 1)
    uri = fixture.file.as_uri()
    with pytest.raises(ValueError, match="unmasked_nonfinite_pixel"):
        bridge._read_window(uri, object_store.version(uri), object_store, 0, 0, 64, 64)


@pytest.mark.integration
def test_live_restricted_postgis_owner_cog_dask_zarr(tmp_path, monkeypatch):
    """Real owner API and PostGIS fixture only. No writes by the bridge itself."""
    _live_requirements()
    dsn = os.getenv("RASTER_TEST_DATABASE_URL")
    if not dsn:
        if os.getenv("GEO_ZARR_LIVE_PG_REQUIRED") == "1":
            pytest.fail("restricted RASTER_TEST_DATABASE_URL required")
        pytest.skip("restricted raster integration database required")
    import asyncpg

    cog_writer, object_store = _raster_owner_modules(monkeypatch)
    import db_persist as db

    monkeypatch.setattr(db, "DATABASE_URL", dsn)
    monkeypatch.setenv("RASTER_READ_POOL_SIZE", "0")
    tenant, alien = str(uuid4()), str(uuid4())
    field = "fld_" + uuid4().hex
    fixture_root = tmp_path / "images"
    fixture_root.mkdir()
    source = fixture_root / "current.tif"
    valid, nodata = _write_actual_cog(cog_writer, source)
    output = tmp_path / "receipt"

    async def run():
        conn = await asyncpg.connect(dsn, statement_cache_size=0)
        try:
            # Refuse accidental superuser/owner-like testing. Existing service
            # qualification setup supplies a restricted role and actual tables.
            assert await conn.fetchval("SELECT row_security_active('raster_assets')")
            assert await conn.fetchval("SELECT row_security_active('fields')")
            assert await conn.fetchval("SELECT PostGIS_version()")
            await conn.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
            await conn.execute(
                "INSERT INTO fields(field_id,tenant_id,name) VALUES($1::text,$2::uuid,$1::text)",
                field,
                tenant,
            )
            await conn.execute(
                """INSERT INTO raster_assets(field_id,tenant_id,scene_id,acquisition_date,
                  index_name,cog_uri,algorithm_version,asset_status,product_identity_key,
                  quality_score,valid_pixel_ratio,coverage_ratio,geometry_revision,field_geometry_hash,
                  footprint)
                VALUES ($1::text,$2::uuid,$3,DATE '2026-01-01','ndmi',$4,'test-v1','ready',$5,95,$6,1,1,
                  $1, ST_MakeEnvelope(44,15,44.1,15.1,4326))""",
                field,
                tenant,
                "scene-" + uuid4().hex,
                source.as_uri(),
                "rip_" + uuid4().hex * 2,
                valid / (valid + nodata),
            )
            args = {
                "db": db,
                "store": object_store,
                "tenant_id": tenant,
                "field_id": field,
                "indicator": "ndmi",
                "date": "2026-01-01",
                "fixture_root": fixture_root,
                "output": output,
            }
            with pytest.raises(ValueError, match="field_owner_mismatch"):
                await bridge.qualify_ready_asset(**dict(args, tenant_id=alien))
            assert not output.exists()
            evidence = await bridge.qualify_ready_asset(**args)
            assert evidence["valid_pixels"] == valid and evidence["nodata_pixels"] == nodata
            assert evidence["identity"]["tenant_id"] == tenant
            assert evidence["dask_tasks"] > 0
            assert bridge.verify_bundle(output, evidence["manifest_sha256"])
            await conn.execute(
                "UPDATE raster_assets SET asset_status='stale' WHERE field_id=$1", field
            )
            with pytest.raises(ValueError, match="ready_asset_required"):
                await bridge.qualify_ready_asset(**dict(args, output=tmp_path / "stale"))
        finally:
            await conn.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
            await conn.execute("DELETE FROM raster_assets WHERE field_id=$1", field)
            await conn.execute("DELETE FROM fields WHERE field_id=$1", field)
            await conn.close()

    asyncio.run(run())
