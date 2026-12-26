"""Cache eligibility, race and I/O budgets for actual local field products."""

import threading
from collections import OrderedDict
from contextlib import contextmanager
from unittest.mock import Mock

import indicator_grid
import layer_lookup
import ndvi_batch
import numpy as np
import object_store
import pytest
import raster_field_runtime as runtime
import rasterio
from raster_security_context import REQ_TENANT
from rasterio.transform import from_origin

pytestmark = pytest.mark.unit
DAY = "2026-01-03"


def _write(path, value):
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=32,
        height=32,
        count=1,
        dtype="float32",
        tiled=True,
        blockxsize=16,
        blockysize=16,
        crs="EPSG:32638",
        transform=from_origin(417000, 1551000, 10, 10),
    ) as dst:
        dst.write(np.full(dst.shape, value, dtype="float32"), 1)


@pytest.fixture
def layer(tmp_path, monkeypatch):
    monkeypatch.setattr(layer_lookup, "_local_grids", OrderedDict())
    monkeypatch.setattr(ndvi_batch, "_summaries", OrderedDict())
    path = tmp_path / "field.tif"
    _write(path, 0.25)
    return dict(
        index="ndvi",
        tenant_id="owner",
        field_id="f",
        asset_status="ready",
        acquisition_date=DAY,
        scene_id="obs",
        geometry_revision=1,
        algorithm_version="test",
        cog_url=path.as_uri(),
        bounds_4326=[44, 14, 45, 15],
    )


def _grid(layer, size=16, tenant="owner"):
    return layer_lookup.grid_from_cog(layer, "ndvi", DAY, size, object_store, cache_tenant=tenant)


@pytest.fixture(params=["grid", "summary"])
def reader(request, layer):
    if request.param == "grid":

        def grid(layer, tenant="owner"):
            result = _grid(layer, tenant=tenant)
            return result["stats"] if result else None

        return grid, layer_lookup._local_grids

    def summary(layer, tenant="owner"):
        token = REQ_TENANT.set(tenant)
        try:
            return ndvi_batch._source_summary(layer, "ndvi", DAY, 16)
        finally:
            REQ_TENANT.reset(token)

    return summary, ndvi_batch._summaries


def test_grid_dimensions_follow_each_request_on_same_asset(layer):
    for size in (4, 16, 8, 4):
        response = _grid(layer, size)
        assert len(response["grid"]) == size
        assert all(len(row) == size for row in response["grid"])
        assert response["stats"]["mean"] == 0.25


def test_mismatched_caller_cannot_populate_or_hit_owner_cache(layer, reader, monkeypatch):
    # These are low-level readers. Authorization is enforced upstream. A mismatched
    # context must not share entries even if given the very same layer descriptor.
    read, cache = reader
    counter = Mock(wraps=rasterio.open)
    monkeypatch.setattr(rasterio, "open", counter)
    read(layer, tenant="other")
    assert not cache
    assert read(layer)["mean"] == 0.25
    before = counter.call_count
    assert read(layer)["mean"] == 0.25
    assert counter.call_count == before
    read(layer, tenant="other")
    assert counter.call_count > before


def test_replacement_during_read_is_never_cached(layer, reader, monkeypatch, tmp_path):
    read, cache = reader
    replacement = tmp_path / "replacement.tif"
    _write(replacement, 0.75)
    original = indicator_grid.source_pixel_stats

    def swap_after_read(*args, **kwargs):
        result = original(*args, **kwargs)
        if replacement.exists():
            replacement.replace(tmp_path / "field.tif")
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(indicator_grid, "source_pixel_stats", swap_after_read)
        read(layer)
    assert not replacement.exists()
    assert "0.25" not in str(cache)  # The batch reader has read the new file already.
    assert read(layer)["mean"] == 0.75
    assert len(cache) == 1


def test_external_mask_inhibits_cache_even_before_it_changes(layer, reader, tmp_path):
    read, cache = reader
    path = tmp_path / "field.tif"
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=False), rasterio.open(path, "r+") as src:
        mask = np.full(src.shape, 255, dtype="uint8")
        mask[:5] = 0
        src.write_mask(mask)
    assert path.with_suffix(".tif.msk").is_file()
    assert read(layer)["mean"] == 0.25
    assert not cache


def test_capacity_evicts_oldest_unused_not_recently_hit(layer, reader):
    read, cache = reader
    assert read(layer)["mean"] == 0.25
    # Fill remaining slots with distinct keys, without 255 GDAL opens.
    active, payload = next(iter(cache.items()))
    for i in range(255):
        cache[i.to_bytes(32, "big")] = payload
    assert read(layer)["mean"] == 0.25
    assert read({**layer, "scene_id": "next"})["mean"] == 0.25
    assert len(cache) == 256
    assert active in cache and bytes(32) not in cache


def test_oversized_grid_payload_is_returned_but_not_retained(layer):
    sampling = {"notes": "x" * 32768}
    assert _grid({**layer, "spatial_sampling": sampling})["spatial_sampling"] == sampling
    assert not layer_lookup._local_grids


def test_batch_reads_small_multiblock_tiff_once_at_native_resolution(layer, monkeypatch):
    original = rasterio.open
    reads = []

    @contextmanager
    def traced(*args, **kwargs):
        with original(*args, **kwargs) as src:
            assert len(list(src.block_windows(1))) == 4
            proxy = Mock(
                wraps=src,
                crs=src.crs,
                colorinterp=src.colorinterp,
                driver=src.driver,
                files=src.files,
                nodata=src.nodata,
                width=src.width,
                height=src.height,
            )
            yield proxy
            reads.extend(proxy.read.call_args_list)

    monkeypatch.setattr(rasterio, "open", traced)
    token = REQ_TENANT.set("owner")
    try:
        result = ndvi_batch._source_summary(layer, "ndvi", DAY, 16)
    finally:
        REQ_TENANT.reset(token)
    assert result["mean"] == 0.25
    assert len(reads) == 1
    assert "out_shape" not in reads[0].kwargs and reads[0].kwargs.get("masked") is True


@pytest.mark.asyncio
async def test_cached_png_and_tilejson_stat_off_loop_outside_raster_queue(layer, monkeypatch):
    from routers import fields

    loop_thread = threading.get_ident()
    stamps = []
    original = runtime._local_tile_stamp

    def stamp(path):
        stamps.append(threading.get_ident())
        return original(path)

    async def allow(*args, **kwargs):
        return None

    async def resolve(*args):
        return layer

    def reject_raster_queue():
        pytest.fail("A cached tile or its metadata must not queue behind raster decoding")

    monkeypatch.setattr(runtime, "_local_tile_stamp", stamp)
    monkeypatch.setattr(runtime, "_raster_io_limiter", reject_raster_queue)
    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    monkeypatch.setattr(fields, "_resolve_field_layer", resolve)
    monkeypatch.setattr(fields, "_read_tile_cache", lambda path: b"cached")
    info = await fields.field_tilejson("f", "ndvi", DAY, None)
    assert info["available"] and stamps and loop_thread not in stamps
    stamps.clear()
    png = await fields.field_tile("f", 10, 640, 470, "ndvi", DAY, info["cache_version"])
    assert png.body == b"cached" and stamps and loop_thread not in stamps
    assert png.headers["X-Sahool-Tile-Version"] == info["cache_version"]
