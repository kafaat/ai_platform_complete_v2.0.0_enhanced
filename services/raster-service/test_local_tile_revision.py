"""The browser URL and the server's PNG cache must follow the same local raster."""

import asyncio
import os

import numpy as np
import pytest
import raster_field_runtime as rt
import rasterio
import tile_render
from rasterio.transform import from_origin
from rasterio.warp import transform

DAY = "2026-01-03"


def _versions(layer, path, client_version=None):
    day, advertised = rt.tilejson_asset_version(layer, DAY, client_version)
    resolved, disk, cacheable = rt.tile_asset_revision(layer, str(path), DAY, client_version)
    assert day == resolved == DAY
    header, revalidate = rt.tile_response_version(
        layer, "ndvi", DAY, client_version, disk, "cached.png" if cacheable else None
    )
    assert header == advertised
    assert revalidate == (not cacheable or client_version != advertised)
    return advertised, disk, cacheable


@pytest.mark.parametrize("as_uri", [True, False])
def test_local_png_versions_follow_actual_pixels_and_mask(tmp_path, as_uri):
    path = tmp_path / "field.tif"
    layer = dict(
        index="ndvi",
        algorithm_version="test",
        created_at=DAY,
        cog_url=path.as_uri() if as_uri else str(path),
    )
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=16,
        height=16,
        count=1,
        dtype="float32",
        crs="EPSG:32638",
        transform=from_origin(417000, 1551000, 10, 10),
    ) as dst:
        dst.write(np.full(dst.shape, 0.25, dtype="float32"), 1)
    lon, lat = transform("EPSG:32638", "EPSG:4326", [417080], [1550920])
    x, y = tile_render._lonlat_to_tile(lon[0], lat[0], 16)

    def render():
        return tile_render.render_tile_png(str(path), 16, x, y, "ndvi")

    before = _versions(layer, path)
    assert before[2]
    assert _versions(layer, path, before[0]) == before
    first = render()
    assert first
    original = path.stat()
    with rasterio.open(path, "r+") as data:
        data.write(np.full(data.shape, 0.75, dtype="float32"), 1)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    second = render()
    assert second and first != second
    after = _versions(layer, path, before[0])
    assert after[0] != before[0] and after[1] != before[1]
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=False), rasterio.open(path, "r+") as data:
        data.write_mask(np.zeros(data.shape, dtype="uint8"))
    assert (tmp_path / "field.tif.msk").is_file()
    assert render() is None
    masked = _versions(layer, path, after[0])
    assert masked[0] != after[0] and masked[1] != after[1]
    path.unlink()
    missing = _versions(layer, path, masked[0])
    assert not missing[2] and missing[0] != masked[0]


@pytest.mark.parametrize("suffix", [".ovr", ".msk", ".aux.xml"])
def test_in_place_sidecar_replacement_does_not_reuse_stale_tile(tmp_path, suffix):
    path = tmp_path / "field.tif"
    layer = dict(index="ndvi", cog_url=path.as_uri())
    path.write_bytes(b"fixed")
    sidecar = tmp_path / ("field.tif" + suffix)
    sidecar.write_bytes(b"old")
    before = _versions(layer, path)
    meta = sidecar.stat()
    sidecar.write_bytes(b"new")
    os.utime(sidecar, ns=(meta.st_atime_ns, meta.st_mtime_ns))
    after = _versions(layer, path, before[0])
    assert after[0] != before[0] and after[1] != before[1]


def test_routes_do_not_replay_tiles_after_local_mask_change_or_deletion(monkeypatch, tmp_path):
    from routers import fields

    path = tmp_path / "field.tif"
    path.write_bytes(b"first")
    mask = tmp_path / "field.tif.msk"
    layer = dict(index="ndvi", cog_url=path.as_uri(), bounds_4326=[44, 14, 45, 15])

    async def allow(*args, **kwargs):
        return None

    async def resolve(*args):
        return layer

    def render(*args):
        if not path.exists():
            return None
        return mask.read_bytes() if mask.exists() else path.read_bytes()

    monkeypatch.setattr(rt, "_upload_dir", lambda: str(tmp_path))
    monkeypatch.setenv("TILE_CACHE_ENABLED", "true")
    monkeypatch.setattr(fields, "_require_field_tenant", allow)
    monkeypatch.setattr(fields, "_resolve_field_layer", resolve)
    monkeypatch.setattr(tile_render, "render_tile_png", render)

    async def run():
        async def tile(version):
            return await fields.field_tile("F", 10, 640, 470, "ndvi", DAY, version)

        before = await fields.field_tilejson("F", "ndvi", DAY, None)
        old = before["cache_version"]
        assert before["available"] and old in before["tiles"][0]
        assert (await tile(old)).body == b"first"
        assert (await tile(old)).headers["X-Sahool-Tile-Cache"] == "hit"
        mask.write_bytes(b"masked")
        stale = await tile(old)
        assert stale.body == b"masked" and "no-cache" in stale.headers["Cache-Control"]
        current = await fields.field_tilejson("F", "ndvi", DAY, old)
        assert current["cache_version"] != old
        assert stale.headers["X-Sahool-Tile-Version"] == current["cache_version"]
        path.unlink()
        missing = await tile(current["cache_version"])
        assert missing.headers["X-Sahool-Tile-Cache"] == "transparent"
        assert "no-store" in missing.headers["Cache-Control"]
        assert not (await fields.field_tilejson("F", "ndvi", DAY, old))["available"]

    asyncio.run(run())
