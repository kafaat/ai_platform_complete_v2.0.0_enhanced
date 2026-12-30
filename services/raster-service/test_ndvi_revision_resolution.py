"""A corrected CDSE product supersedes the same historical observation, not an unrelated scene."""

import asyncio
import json
import logging
import os
import socket
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import asyncpg
import db_persist
import pytest
from layer_lookup import resolve_field_layer
from raster_field_runtime import tile_asset_revision, tilejson_asset_version

BASE = "cdse-evalscript-sha256:"
OLD = BASE + "84c00a126afeca98ce81397ace61e2799217065d9f498c2aee2dcc968a83abe2"
NEW = BASE + "a2063d674a84d174a4d52d311989930e4d3a3116e64987722e5a871caf2976e0"
D = "2026-01-03"
MASK = "cdse-native-scl-datamask/2"
DB = os.getenv("RASTER_TEST_DATABASE_URL")


def test_changed_algorithm_changes_advertised_tile_and_disk_bytes_for_same_uri():
    def layer(ver):
        return dict(
            index="ndvi",
            scene_id="cdse:sh:123",
            algorithm_version=ver,
            cog_url="s3://b/x",
            created_at=D,
        )

    for supplied in (None, "client-cache-buster"):
        old, new = layer(OLD), layer(NEW)
        assert tilejson_asset_version(old, D, supplied) != tilejson_asset_version(new, D, supplied)
        assert tile_asset_revision(old, "/vsis3/b/x", D, supplied) != tile_asset_revision(
            new, "/vsis3/b/x", D, supplied
        )


@contextmanager
def refused_postgres_connection(monkeypatch):
    # Reserve the OS-assigned port for the whole check without listening on it.
    # asyncpg calls the real TCP stack; a live PostgreSQL server cannot race onto this port.
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserved,
        monkeypatch.context() as settings,
    ):
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        settings.setattr(db_persist, "DATABASE_URL", f"postgresql://127.0.0.1:{port}/outage")
        yield


@pytest.mark.skipif(not DB, reason="requires RASTER_TEST_DATABASE_URL")
@pytest.mark.parametrize("mask_version", [MASK, "cdse-native-scl-datamask/3"])
def test_revision_selection_real_db_cold_hot_and_failed_reprocessing(monkeypatch, mask_version):
    monkeypatch.setattr(db_persist, "DATABASE_URL", DB)

    async def run():
        tenant, field = str(uuid.uuid4()), "field-revision-test"
        conn = await asyncpg.connect(DB)

        async def insert(
            v,
            scene="cdse:sh:123",
            day=D,
            quality=10,
            status="ready",
            revision=1,
            bad_receipt=False,
            valid=0.5,
            utc_time="T07:00:00+00:00",
            wrong_owner=False,
            mask_override=None,
        ):
            qa_version = mask_override or (MASK if v == OLD else mask_version)
            ident = uuid.uuid4().hex
            uri = f"s3://fixture/{ident}"
            qa = dict(
                scene_id=scene,
                acquisition_datetime=day + utc_time,
                algorithm_version=v,
                qa_mask_version=qa_version,
                native_valid_pixels=20,
                input_checksum="a" * 64,
                request_sha256="b" * 64,
            )
            if bad_receipt:
                qa["scene_id"] = "cdse:sh:999"
            provenance = dict(
                provider="cdse",
                observation_payload={"field_id": "different" if wrong_owner else field},
                current_cog_uri=uri,
                stats=dict(cloud_mask_applied=True, cdse_native_qa=qa),
            )
            await conn.execute(
                """INSERT INTO raster_assets(field_id,tenant_id,scene_id,acquisition_date,index_name,cog_uri,algorithm_version,qa_mask_version,provenance,asset_status,product_identity_key,quality_score,valid_pixel_ratio,geometry_revision,field_geometry_hash,processing_job_id)
              VALUES ($1,$2::uuid,$3,$4::text::date,'ndvi',$5,$6,$7,$8::jsonb,$9,$10,$11,$12,$13,$14,$15)""",
                field,
                tenant,
                scene,
                day,
                uri,
                v,
                qa_version,
                json.dumps(provenance),
                status,
                ident,
                quality,
                valid,
                revision,
                "geom-hash",
                ident,
            )
            return uri

        layers, byfield = {}, {}

        async def selected(date, missing=None):
            resolved = await resolve_field_layer(
                field,
                "ndvi",
                date,
                layers=layers,
                field_layers=byfield,
                tenant_getter=lambda: tenant,
                logger=logging.getLogger(),
                object_store_module=SimpleNamespace(exists_locally=lambda uri: uri != missing),
            )
            return (resolved or {}).get("cog_url")

        async def drop(uri):
            await conn.execute(
                "DELETE FROM raster_assets WHERE tenant_id=$1::uuid AND cog_uri=$2", tenant, uri
            )

        try:
            await conn.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
            old = await insert(OLD, quality=90)
            assert await selected(D) == old
            # A failed, pending, zero coverage or unbound same-scene successor is never served;
            # even a better quality score does not make an invalid receipt authoritative.
            for args in [
                dict(status="failed"),
                dict(status="pending"),
                dict(valid=0),
                dict(bad_receipt=True),
                dict(utc_time="T73:22:11Z"),
                dict(utc_time="T07:00:00+01:00"),
                dict(wrong_owner=True),
                dict(mask_override="cdse-native-scl-datamask/4"),
            ]:
                bad = await insert(NEW, quality=95, **args)
                assert (await db_persist.fetch_latest_asset(field, "ndvi", D, tenant))[
                    "cog_url"
                ] == old
                await drop(bad)
            other = await insert(NEW, revision=2)
            assert await selected(D) == old
            await drop(other)
            diff = await insert(NEW, scene="cdse:sh:456")
            assert await selected(D) == old
            await drop(diff)
            canonical = await insert(NEW, utc_time="T07:00:00+00:00")
            assert await selected(D) == canonical
            await conn.execute(
                "UPDATE raster_assets SET asset_status='failed' WHERE tenant_id=$1::uuid AND cog_uri=$2",
                tenant,
                canonical,
            )
            assert await selected(D) == old
            new = await insert(NEW, utc_time="T07:00:00.120Z")
            assert await selected(D) == new
            # A worker that produced the corrected COG has a separate memory
            # layer, not only the day-keyed DB rehydration slot. A same-day SQL
            # withdrawal must also survive the next PostgreSQL outage there.
            producer_key = "producer-" + uuid.uuid4().hex
            layers[producer_key] = {
                **next(layer for layer in layers.values() if layer["cog_url"] == new),
                "acquisition_date": D + "T07:00:00.120Z",
            }
            byfield[field].append(producer_key)
            await conn.execute(
                "UPDATE raster_assets SET asset_status='failed' WHERE tenant_id=$1::uuid AND cog_uri=$2",
                tenant,
                new,
            )
            assert await selected(D) == old
            with refused_postgres_connection(monkeypatch):
                with pytest.raises(ConnectionError):
                    await selected(D)
                with pytest.raises(ConnectionError):
                    await selected("latest")
            await conn.execute(
                "UPDATE raster_assets SET asset_status='ready' WHERE tenant_id=$1::uuid AND cog_uri=$2",
                tenant,
                new,
            )
            assert await selected(D) == new
            assert await selected(D, missing=new) == old
            assert await selected("latest") == new
            assert (await db_persist.fetch_latest_asset(field, "ndvi", D, tenant))["cog_url"] == new
            assert (await db_persist.list_available_asset_dates(field, tenant))[0][
                "acquisition_datetime"
            ] == D + "T07:00:00.120Z"
            # Independent same-day scene is still ranked by existing quality policy.
            another = await insert("other-version", scene="independent", quality=50)
            assert (await db_persist.fetch_latest_asset(field, "ndvi", D, tenant))[
                "cog_url"
            ] == another
            await drop(another)
            # Rolling-worker old replay cannot retroactively downgrade the same source.
            old_again = await insert(OLD, quality=98)
            assert await selected(D) == new
            later = await insert(OLD, day="2026-01-04", quality=10)
            assert await selected("latest") == later
            assert await selected(D) == new
            assert await db_persist.fetch_latest_asset(field, "ndvi", D, str(uuid.uuid4())) is None
            # A newer product may be withdrawn after another worker cached it.
            # Neither a warm cache nor a prior absence can speak for an unreachable catalogue.
            withdrawn = await insert(NEW, day="2026-01-05")
            assert await selected("latest") == withdrawn
            assert await selected("2026-01-05") == withdrawn

            with refused_postgres_connection(monkeypatch):
                with pytest.raises(ConnectionError):
                    await selected("2026-01-05")
            await conn.execute(
                "UPDATE raster_assets SET asset_status='failed' WHERE tenant_id=$1::uuid AND cog_uri=$2",
                tenant,
                withdrawn,
            )
            assert await selected("latest") == later
            assert await selected("2026-01-05") is None
            with refused_postgres_connection(monkeypatch):
                with pytest.raises(ConnectionError):
                    await selected("2026-01-05")
                with pytest.raises(ConnectionError):
                    await selected("latest")
            await drop(old_again)
        finally:
            await conn.execute("DELETE FROM raster_assets WHERE tenant_id=$1::uuid", tenant)
            await conn.close()

    asyncio.run(run())


def test_on_demand_cache_binds_rendered_script(monkeypatch, tmp_path):
    import cdse_singleflight
    import numpy as np
    import raster_cdse_tile_runtime as runtime
    from test_cdse_empty_raster_not_cached import _run

    monkeypatch.setattr(cdse_singleflight, "cdse_tile_cache", {})
    original = runtime._cdse.build_evalscript

    async def probe():
        a, c1 = await _run(monkeypatch, np.full((32, 32), 0.25))
        b, c2 = await _run(monkeypatch, np.full((32, 32), 0.50))
        monkeypatch.setattr(
            runtime._cdse, "build_evalscript", lambda name: original(name) + "\n// revision"
        )
        c, c3 = await _run(monkeypatch, np.full((32, 32), 0.50))
        try:
            assert c1.calls == c3.calls == 1 and c2.calls == 0
            assert a == b and c != a and c is not None
        finally:
            from pathlib import Path

            for f in {a, b, c} - {None}:
                Path(f).unlink(missing_ok=True)

    asyncio.run(probe())


def test_warm_date_discovery_does_not_hide_another_workers_latest(monkeypatch):
    from routers import fields

    async def allow(*args, **kwargs):
        return None

    async def recorded(*args, **kwargs):
        return ["2025-01-01", "2025-02-01"]

    dates = []

    async def grid(field, index, day, size, *, required):
        assert required
        dates.append(day)
        return {
            "field_id": field,
            "index": index,
            "date": day,
            "real_data": True,
            "stats": {"mean": 0.25},
        }

    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    monkeypatch.setattr(db_persist, "list_asset_dates", recorded)
    monkeypatch.setattr(
        fields, "_layers", {"old": dict(cog_url="a", index="ndvi", acquisition_date="2025-01-01")}
    )
    monkeypatch.setattr(fields, "_field_layers", {"F": ["old"]})
    monkeypatch.setattr(fields, "_real_field_grid", grid)
    got = asyncio.run(fields.field_timeseries("F", index="ndvi", dates="", grid=16, latest=1))
    assert dates == ["2025-02-01"] and got["points"][0]["datetime"] == "2025-02-01"


def test_corrupt_cog_falls_back_but_real_nodata_never_does(monkeypatch, tmp_path):
    from pathlib import Path

    import numpy as np
    import raster_field_runtime as rt
    import rasterio
    from layer_lookup import grid_from_cog
    from rasterio.transform import from_origin

    def tif(name, value):
        path = tmp_path / name
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            width=4,
            height=4,
            count=1,
            dtype="float32",
            nodata=-9999,
            crs="EPSG:32638",
            transform=from_origin(417000, 1551000, 10, 10),
        ) as dst:
            dst.write(np.full((4, 4), value, dtype="float32"), 1)
        return str(path)

    signed = dict(
        cog_url=tif("corrected.tif", -9999),
        index="ndvi",
        acquisition_date=D,
        signed_ndvi_verified=True,
        algorithm_version=NEW,
    )
    prior = dict(
        cog_url=tif("legacy.tif", 0.25), index="ndvi", acquisition_date=D, algorithm_version=OLD
    )
    calls = []

    async def alternate(*args, **kwargs):
        calls.append(kwargs["unreadable_signed_uri"])
        return prior

    monkeypatch.setattr(rt.layer_lookup, "rehydrate_field_layer_from_db", alternate)

    def render(layer, index, date, grid):
        return grid_from_cog(layer, index, date, grid, SimpleNamespace(to_gdal_path=lambda u: u))

    def run():
        return asyncio.run(rt.read_resolved_grid(signed, "field", "ndvi", D, 4, render))

    assert run()[1] is None and not calls
    Path(signed["cog_url"]).write_bytes(b"corrupt")
    actual, grid = run()
    assert actual["cog_url"] == prior["cog_url"] and grid["stats"]["mean"] == 0.25
    assert calls == [signed["cog_url"]]


@pytest.mark.parametrize("index,algorithm", [("ndvi", NEW), ("ndvi", None), ("ndre", None)])
def test_field_metadata_changes_both_cache_versions(index, algorithm):
    base = dict(index=index, algorithm_version=algorithm, created_at=D, cog_url="s3://b/x")

    def keys(asset):
        return (
            tilejson_asset_version(asset, D, "same-client-version")[1],
            tile_asset_revision(asset, "/vsis3/b/x", D, "same-client-version")[1],
        )

    for field in ("geometry_revision", "field_geometry_hash", "qa_mask_version"):
        before = dict(base, **{field: 1})
        after = dict(base, **{field: 2})
        assert keys(before) == keys(before.copy())
        assert all(a != b for a, b in zip(keys(before), keys(after), strict=True))


@pytest.mark.parametrize("index,algorithm", [("ndvi", NEW), ("ndvi", None), ("ndmi", None)])
def test_stale_tile_version_is_never_advertised_as_current(index, algorithm):
    from raster_field_runtime import tile_response_version

    layer = dict(index=index, algorithm_version=algorithm, created_at=D, cog_url="s3://b/x")
    old = tilejson_asset_version(dict(layer, geometry_revision=1), D, None)[1]
    layer["geometry_revision"] = 2
    new = tilejson_asset_version(layer, D, None)[1]
    assert old != new
    assert tile_response_version(layer, index, D, old, "disk", "path") == (new, True)
    assert tile_response_version(layer, index, D, new, "disk", "path") == (new, False)


def test_local_ndvi_grid_reuse_binds_pixels_tenant_and_metadata(monkeypatch, tmp_path):
    import numpy as np
    import raster_field_runtime as rt
    import rasterio
    from rasterio.transform import from_origin

    path = tmp_path / "source.tif"

    def write(value):
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            width=16,
            height=16,
            count=1,
            dtype="float32",
            nodata=-9999,
            crs="EPSG:32638",
            transform=from_origin(417000, 1551000, 10, 10),
        ) as dst:
            dst.write(np.full((16, 16), value, dtype="float32"), 1)

    layer = dict(
        index="ndvi",
        tenant_id="one",
        field_id="f",
        asset_status="ready",
        acquisition_date=D,
        scene_id="obs",
        geometry_revision=1,
        algorithm_version="test",
        cog_url=path.as_uri(),
    )
    original = rasterio.open
    reads = []

    def spy(*args, **kwargs):
        if len(args) == 1:
            reads.append(True)
        return original(*args, **kwargs)

    async def resolve(*args):
        return dict(layer)

    async def get(tenant="one"):
        token = rt._REQ_TENANT.set(tenant)
        try:
            return await rt._real_field_grid("f", "ndvi", D, 16)
        finally:
            rt._REQ_TENANT.reset(token)

    # A layer that no database row stands behind: with one configured it would be asked for.
    monkeypatch.setattr("db_persist.DATABASE_URL", "")
    monkeypatch.setattr(rasterio, "open", spy)
    monkeypatch.setattr(rt, "_resolve_field_layer", resolve)
    write(0.25)
    first = asyncio.run(get())
    first["stats"]["mean"] = 1
    assert asyncio.run(get())["stats"]["mean"] == 0.25
    assert len(reads) == 1
    layer["geometry_revision"] = 2
    assert asyncio.run(get())["grid_identity"]["geometry_revision"] == 2
    layer["tenant_id"] = "two"
    assert asyncio.run(get("two"))["stats"]["mean"] == 0.25
    assert len(reads) == 3
    previous = path.stat()
    write(0.75)
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert asyncio.run(get("two"))["stats"]["mean"] == 0.75
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=False), rasterio.open(path, "r+") as data:
        data.write_mask(np.zeros(data.shape, dtype="uint8"))
    assert asyncio.run(get("two")) is None
    path.unlink()
    assert asyncio.run(get("two")) is None
