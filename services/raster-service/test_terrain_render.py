"""Behavioural: terrain_render renders real tiles/contours from a synthetic DEM.

Not collected by the CI unit tier (testpaths = tests_v9); run locally with numpy/rasterio.
Proves the three layers actually produce output and fail closed without a DEM.
"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
import rasterio
import terrain_render as tr
import tile_render
from PIL import Image
from rasterio.transform import from_origin


def _synthetic_dem(tmp_path: Path) -> tuple[str, list[float]]:
    lon0, lat0, n, res = 45.0, 15.5, 60, 0.0003  # ~30 m cells near Yemen
    xx, yy = np.meshgrid(np.arange(n), np.arange(n))
    dem = (1200.0 + yy * 3.0 + xx * 1.0).astype("float32")
    dem[0:3, 0:3] = -32768.0  # nodata sentinel corner
    aff = from_origin(lon0, lat0 + n * res, res, res)
    path = str(tmp_path / "dem.tif")
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=n,
        width=n,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=aff,
        nodata=-32768,
    ) as ds:
        ds.write(dem, 1)
    return path, [lon0, lat0, lon0 + n * res, lat0 + n * res]


def test_hillshade_and_slope_tiles_render_opaque(tmp_path: Path):
    dem, bbox = _synthetic_dem(tmp_path)
    z = 15
    x, y = tile_render._lonlat_to_tile((bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2, z)
    for render in (tr.render_hillshade_tile, tr.render_slope_tile):
        png = render(dem, z, x, y)
        assert png is not None
        alpha = np.array(Image.open(BytesIO(png)).convert("RGBA"))[..., 3]
        assert int((alpha > 0).sum()) > 0


def test_contours_produce_elevation_lines(tmp_path: Path):
    dem, bbox = _synthetic_dem(tmp_path)
    fc = tr.compute_field_contours(dem, bbox, interval_m=10.0)
    assert fc["computed"] is True and fc["source"] == "dem"
    assert len(fc["features"]) > 0
    for ft in fc["features"]:
        assert ft["geometry"]["type"] == "MultiLineString"
        assert isinstance(ft["properties"]["elevation_m"], (int, float))


def test_fail_closed_without_dem():
    assert tr.render_hillshade_tile("/nonexistent.tif", 15, 1, 1) is None
    assert tr.render_slope_tile("/nonexistent.tif", 15, 1, 1) is None
    fc = tr.compute_field_contours(None, [45.0, 15.5, 45.1, 15.6])
    assert fc["computed"] is False and fc["features"] == []
    assert fc["source"] == "dem-not-configured"


TILE = (14, 10194, 7483)


def _over_tile(path, data, *, nodata=None, mask=None, scale=None, flip=(1, 1)):
    """A file of exactly ``TILE``; ``flip`` stores its columns or rows the other way round."""
    down, across = data.shape
    placed = rasterio.transform.from_bounds(*tile_render.tile_bounds_3857(*TILE), across, down)
    x, y = flip
    placed *= rasterio.Affine.translation(across if x < 0 else 0, down if y < 0 else 0)
    placed *= rasterio.Affine.scale(x, y)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=across,
        height=down,
        count=1,
        crs="EPSG:3857",
        transform=placed,
        dtype=data.dtype,
        nodata=nodata,
    ) as ds:
        ds.write(data[::y, ::x], 1)
        ds.set_band_unit(1, "m")
        if mask is not None:
            ds.write_mask(mask[::y, ::x])
        if scale:
            ds.scales, ds.offsets = (scale[0],), (scale[1],)
    return str(path)


def _patch(size, dtype, center, around=100):
    data = np.full((size, size), around, dtype=dtype)
    half = size // 2
    data[half - 8 : half + 8, half - 8 : half + 8] = center
    return data


@pytest.mark.parametrize("size", [256, 512])
@pytest.mark.parametrize(
    ("dtype", "nodata", "center", "valid", "expected"),
    [
        ("float32", None, np.inf, 255, None),
        ("float32", None, np.nan, 255, None),
        ("float32", -9999, -9999, 255, None),  # the file's mask calls "no data" valid
        ("float32", -9999, 500, 0, None),  # a number where the mask says nothing was measured
        ("float32", -9999, 0, 255, 0),  # sea level is a height
        ("uint32", 16777217, 16777217, 255, None),
        ("uint32", 16777217, 16777216, 255, 16777216),  # equal to "no data" only as float32
    ],
)
def test_a_tile_shows_the_measured_cells_and_no_other(
    tmp_path, size, dtype, nodata, center, valid, expected
):
    data = _patch(size, dtype, center)
    mask = _patch(size, "uint8", valid, around=255)
    grid, _ = tr._dem_mercator_tile(
        _over_tile(tmp_path / "dem.tif", data, nodata=nodata, mask=mask), *TILE
    )
    assert not np.isinf(grid).any()
    assert np.isnan(grid[128, 128]) if expected is None else grid[128, 128] == expected
    seen = {100} if expected is None else {100, expected}
    assert (np.nanmin(grid), np.nanmax(grid)) == (min(seen), max(seen))
    assert grid[10, 10] == 100


@pytest.mark.parametrize("flip", [(1, 1), (1, -1), (-1, 1), (-1, -1)])
def test_a_file_stored_the_other_way_round_is_drawn_the_same(tmp_path, flip):
    data = np.add.outer(np.arange(256) * 2.0, np.arange(256) * 1.0).astype("float32")
    grid, _ = tr._dem_mercator_tile(_over_tile(tmp_path / "dem.tif", data, flip=flip), *TILE)
    assert np.allclose(grid, data, atol=1e-6)


# Cells wider than a tile's pixel, and many cells to one pixel.
@pytest.mark.parametrize("size", [100, 1024])
def test_neighbouring_tiles_meet_without_a_seam(tmp_path, size):
    """Each tile reads only its own window: the interpolation at its edge needs cells beyond it."""
    z, x, y = TILE
    west, south, _, north = tile_render.tile_bounds_3857(*TILE)
    _, _, east, _ = tile_render.tile_bounds_3857(z, x + 1, y)
    path = str(tmp_path / "dem.tif")
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=2 * size,
        height=size,
        count=1,
        crs="EPSG:3857",
        transform=rasterio.transform.from_bounds(west, south, east, north, 2 * size, size),
        dtype="float32",
    ) as ds:
        ds.write(np.add.outer(np.arange(size), np.arange(2 * size)).astype("float32"), 1)
        ds.set_band_unit(1, "m")
    left, right = (tr._dem_mercator_tile(path, z, x + k, y)[0] for k in (0, 1))
    row = np.concatenate([left[128], right[128]])[5:-5]
    assert np.ptp(np.diff(row)) < size * 1e-5


def test_a_tile_shows_the_height_of_its_own_place(tmp_path):
    """In another projection, from a tile far wider than the file to one within it."""
    path = str(tmp_path / "utm.tif")
    placed = from_origin(1e5, 2.1e6, 900, 900)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=900,
        height=900,
        count=1,
        crs="EPSG:32638",
        transform=placed,
        dtype="float32",
    ) as ds:
        ds.write(np.add.outer(np.arange(900), np.arange(900)).astype("float32"), 1)
        ds.set_band_unit(1, "m")
    for z in (0, 1, 3, 5, 8):
        tile = (z, *tile_render._lonlat_to_tile(44.5, 15.0, z))
        grid, _ = tr._dem_mercator_tile(path, *tile)
        west, _, east, north = tile_render.tile_bounds_3857(*tile)
        pixel = (east - west) / 256
        rows, cols = np.nonzero(np.isfinite(grid))
        x, y = rasterio.warp.transform(
            "EPSG:3857", "EPSG:32638", west + (cols + 0.5) * pixel, north - (rows + 0.5) * pixel
        )
        across, down = ~placed * (np.array(x), np.array(y))
        # The pixels that lie wholly in the file, to a quarter of a pixel each way.
        half = pixel / 900
        inside = np.all([half < across, across < 900 - half, half < down, down < 900 - half], 0)
        assert inside.any(), z
        off = np.abs(grid[rows, cols] - (across + down - 1))[inside]
        assert off.max() < max(0.5 * half, 0.1), z


def test_a_tile_takes_no_average_that_holds_the_no_data_value(tmp_path, monkeypatch):
    monkeypatch.setattr(tile_render, "MAX_READ_DIM", 128)
    data = _patch(512, "float32", 100)
    data[
        255:258, 255:258
    ] = -9999  # part of a block of the saved copies, whose average is a "height"
    path = _over_tile(tmp_path / "dem.tif", data)
    with rasterio.open(path, "r+") as ds:
        ds.build_overviews([2, 4], rasterio.enums.Resampling.average)
    with rasterio.open(path, "r+") as ds:
        ds.nodata = -9999
    grid, _ = tr._dem_mercator_tile(path, *TILE)
    assert set(grid[np.isfinite(grid)]) == {100}


def test_a_model_read_thinned_keeps_its_place(tmp_path, monkeypatch):
    monkeypatch.setattr(tile_render, "MAX_READ_DIM", 128)
    data = np.add.outer(np.arange(512) * 2.0, np.arange(512) * 1.0).astype("float32")
    shapes = []
    read = tile_render.read_measured
    monkeypatch.setattr(
        tile_render, "read_measured", lambda *a, **k: shapes.append(k["out_shape"]) or read(*a, **k)
    )
    grid, _ = tr._dem_mercator_tile(_over_tile(tmp_path / "dem.tif", data), *TILE)
    assert shapes == [(128, 128)]
    # One of every four cells is read: a height may be off by those cells, not by the place.
    wanted = data[::2, ::2]
    assert np.abs(grid - wanted)[8:-8, 8:-8].max() <= 12


def test_a_cell_without_a_measurement_takes_no_height_from_its_neighbours(tmp_path):
    data = _patch(512, "float32", 100)
    data[256, 256] = np.inf  # one of the four cells of a pixel
    grid, _ = tr._dem_mercator_tile(_over_tile(tmp_path / "dem.tif", data), *TILE)
    assert (grid == 100).all()


def test_a_file_at_an_angle_is_read_from_all_its_corners(tmp_path):
    west, south, east, north = tile_render.tile_bounds_3857(*TILE)
    path = str(tmp_path / "dem.tif")
    cell = (east - west) / 256
    turned = rasterio.Affine.translation((west + east) / 2, (south + north) / 2)
    turned *= rasterio.Affine.rotation(30) * rasterio.Affine.scale(cell, -cell)
    turned *= rasterio.Affine.translation(-256, -256)  # turned about the middle of the tile
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=512,
        height=512,
        count=1,
        crs="EPSG:3857",
        transform=turned,
        dtype="float32",
    ) as ds:
        ds.write(np.full((512, 512), 300, dtype="float32"), 1)
        ds.set_band_unit(1, "m")
    grid, _ = tr._dem_mercator_tile(path, *TILE)
    assert (grid == 300).all()


def _whole(path, z, x, y):
    """The tile as GDAL draws it from the whole file at once."""
    west, south, east, north = tile_render.tile_bounds_3857(z, x, y)
    drawn = np.full((256, 256), np.nan, dtype="float32")
    with rasterio.open(path) as ds:
        rasterio.warp.reproject(
            rasterio.band(ds, 1),
            drawn,
            dst_transform=rasterio.transform.from_bounds(west, south, east, north, 256, 256),
            dst_crs="EPSG:3857",
            resampling=rasterio.enums.Resampling.bilinear,
            dst_nodata=np.nan,
        )
    return drawn


@pytest.mark.parametrize(
    "crs, cell, corner, lon, lat",
    [
        # Ain el Abd in Yemen: PROJ and the warp may choose two datum shifts, some 60 m apart.
        ("EPSG:20438", 2, 1000, 44.2, 15.35),
        ("EPSG:20438", 10, 5000, 44.2, 15.35),
        ("EPSG:4204", 1e-4, 0.05, 44.2, 15.35),
        ("EPSG:32638", 10, 5000, 44.2, 15.35),
        ("EPSG:4326", 1e-3, 0.5, -160.0, 5.0),  # stored from 199.5 to 200.5 degrees
    ],
)
@pytest.mark.parametrize("zoom", [14, 16, 18])
def test_a_tile_within_the_model_is_whole(tmp_path, crs, cell, corner, lon, lat, zoom):
    path = str(tmp_path / "dem.tif")
    (u,), (v,) = rasterio.warp.transform("EPSG:4326", crs, [lon], [lat])
    if lon < 0:
        u += 360
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=1000,
        height=1000,
        count=1,
        crs=crs,
        transform=from_origin(u - corner, v + corner, cell, cell),
        dtype="float32",
    ) as ds:
        ds.write(np.add.outer(np.arange(1000), np.arange(1000)).astype("float32"), 1)
        ds.set_band_unit(1, "m")
    tile = (zoom, *tile_render._lonlat_to_tile(lon, lat, zoom))
    grid, whole = tr._dem_mercator_tile(path, *tile)[0], _whole(path, *tile)
    assert np.isfinite(whole).mean() > 0.4
    assert np.array_equal(np.isfinite(grid), np.isfinite(whole))
    assert np.nanmax(np.abs(grid - whole)) < 0.3


@pytest.mark.parametrize(
    "west, tile",
    [
        (0.0, (1, 0, 0)),  # the whole globe from 0 to 360: the tile that ends at Greenwich
        (44.2, (8, *tile_render._lonlat_to_tile(44.2, 15.35, 8))),  # a tile over the west edge
    ],
)
def test_a_tile_at_the_west_edge_of_a_model_is_drawn(tmp_path, west, tile):
    path = str(tmp_path / "dem.tif")
    cell = 1.0 if west == 0 else 0.01
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=360,
        height=170,
        count=1,
        crs="EPSG:4326",
        transform=from_origin(west, 85 if west == 0 else 16.0, cell, cell),
        dtype="float32",
    ) as ds:
        ds.write(np.add.outer(np.arange(170), np.arange(360)).astype("float32"), 1)
        ds.set_band_unit(1, "m")
    grid, whole = tr._dem_mercator_tile(path, *tile)[0], _whole(path, *tile)
    assert np.isfinite(whole).mean() > 0.2
    assert np.array_equal(np.isfinite(grid), np.isfinite(whole))


def test_a_long_strip_read_thinned_keeps_its_place(tmp_path, monkeypatch):
    """Columns and rows are thinned each by its own share."""
    monkeypatch.setattr(tile_render, "MAX_READ_DIM", 64)
    west, south, east, north = tile_render.tile_bounds_3857(*TILE)
    path = str(tmp_path / "strip.tif")
    placed = rasterio.transform.from_bounds(west, south, east, (south + north) / 2, 512, 64)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=512,
        height=64,
        count=1,
        crs="EPSG:3857",
        transform=placed,
        dtype="float32",
    ) as ds:
        ds.write(np.add.outer(np.zeros(64), np.arange(512)).astype("float32"), 1)
        ds.set_band_unit(1, "m")
    grid, _ = tr._dem_mercator_tile(path, *TILE)
    assert np.isnan(grid[:120]).all() and np.isfinite(grid[136:, 8:-8]).all()
    assert np.abs(grid[190, 8:-8] - (np.arange(8, 248) * 2 + 0.5)).max() < 1
