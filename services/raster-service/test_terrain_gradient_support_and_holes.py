"""Terrain truth: no invented flat slope, holes are not field area, bad rings are refused.

- S-03: a DEM window without gradient support (an axis under 2 cells, or no finite
  slope cell) must return ``computed: False`` with ``dem-insufficient-gradient-support``,
  never ``computed: True`` with slope 0.0. A measured zero slope on flat ground stays valid.
- S-12: interior rings (holes) are kept by ``field_terrain_extent`` and excluded by
  ``tile_render.mask_array_by_polygon``; malformed rings are refused, not silently dropped.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
rasterio = pytest.importorskip("rasterio")

import terrain_analysis as ta  # noqa: E402
from rasterio.crs import CRS  # noqa: E402
from rasterio.transform import from_bounds, from_origin  # noqa: E402
from tile_render import mask_array_by_polygon  # noqa: E402

pytestmark = pytest.mark.unit

_REFUSAL = "dem-insufficient-gradient-support"


def _write_dem(path: Path, data, bbox) -> str:
    h, w = data.shape
    with rasterio.open(
        str(path),
        "w",
        driver="GTiff",
        height=h,
        width=w,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_bounds(*bbox, w, h),
        nodata=-32768.0,
    ) as dst:
        dst.write(np.asarray(data, dtype="float32"), 1)
    return str(path)


# ── S-03: gradient support ──


def test_single_row_dem_window_is_refused_not_flat(tmp_path):
    bbox = [44.0, 15.0, 44.01, 15.0001]
    dem = _write_dem(tmp_path / "row.tif", np.array([[100.0, 110.0, 120.0, 130.0]]), bbox)
    r = ta.compute_field_terrain(dem, bbox)
    assert r["computed"] is False, r
    assert r["source"] == _REFUSAL
    assert r["reason"]
    assert "slope_deg" not in r


def test_isolated_valid_pixels_without_neighbours_are_refused(tmp_path):
    bbox = [44.0, 15.0, 44.004, 15.004]
    data = np.full((4, 4), -32768.0)
    data[0, 0] = 100.0
    data[2, 2] = 120.0  # finite elevations, but no valid neighbour on either axis
    dem = _write_dem(tmp_path / "iso.tif", data, bbox)
    r = ta.compute_field_terrain(dem, bbox)
    assert r["computed"] is False, r
    assert r["source"] == _REFUSAL


def test_flat_ground_measured_zero_slope_stays_computed(tmp_path):
    bbox = [44.0, 15.0, 44.004, 15.004]
    dem = _write_dem(tmp_path / "flat.tif", np.full((4, 4), 250.0), bbox)
    r = ta.compute_field_terrain(dem, bbox)
    assert r["computed"] is True, r
    assert r["slope_deg"] == {"min": 0.0, "max": 0.0, "mean": 0.0}
    assert r["flat_pct"] == 100.0


def test_legacy_slope_aspect_refuses_single_row_and_all_nodata(tmp_path):
    bbox = [44.0, 15.0, 44.01, 15.0001]
    row = _write_dem(tmp_path / "row.tif", np.array([[1.0, 2.0, 3.0]]), bbox)
    r = ta.compute_slope_aspect(row)
    assert r["computed"] is False and r["source"] == _REFUSAL
    blank = _write_dem(tmp_path / "blank.tif", np.full((3, 3), -32768.0), [44, 15, 44.1, 15.1])
    r2 = ta.compute_slope_aspect(blank)
    assert r2["computed"] is False and r2["source"] == _REFUSAL
    flat = _write_dem(tmp_path / "flat.tif", np.full((3, 3), 5.0), [44, 15, 44.1, 15.1])
    r3 = ta.compute_slope_aspect(flat)
    assert r3["computed"] is True and r3["slope_deg"]["max"] == 0.0


# ── S-12: holes and invalid rings ──

_OUTER = [[44.00, 15.00], [44.01, 15.00], [44.01, 15.01], [44.00, 15.01], [44.00, 15.00]]
_HOLE = [[44.003, 15.003], [44.007, 15.003], [44.007, 15.007], [44.003, 15.007], [44.003, 15.003]]
_PART_B = [[44.02, 15.00], [44.03, 15.00], [44.03, 15.01], [44.02, 15.01], [44.02, 15.00]]


def _grid():
    # 10 rows x 30 cols of 0.001 deg covering lon 44.00..44.03, lat 15.00..15.01
    return np.ones((10, 30), dtype="float32"), from_origin(44.00, 15.01, 0.001, 0.001)


def test_polygon_hole_is_kept_and_masked_out():
    bbox, boundary = ta.field_terrain_extent({"type": "Polygon", "coordinates": [_OUTER, _HOLE]})
    assert bbox == [44.00, 15.00, 44.01, 15.01]
    assert boundary == [[_OUTER, _HOLE]]
    arr, transform = _grid()
    out = mask_array_by_polygon(arr, transform, CRS.from_epsg(4326), boundary)
    assert np.isnan(out[5, 5]), "hole centre must not count as field area"
    assert np.isfinite(out[1, 1]) and np.isfinite(out[8, 8]), "field ring stays valid"
    assert np.isnan(out[5, 25]), "outside the field stays masked"
    # The hole removes 4x4 cells from the 10x10 field.
    assert int(np.isfinite(out).sum()) == 100 - 16


def test_multipolygon_with_holed_part_masks_hole_and_keeps_other_part():
    geom = {"type": "MultiPolygon", "coordinates": [[_OUTER, _HOLE], [_PART_B]]}
    bbox, boundary = ta.field_terrain_extent(geom)
    assert bbox == [44.00, 15.00, 44.03, 15.01]
    arr, transform = _grid()
    out = mask_array_by_polygon(arr, transform, CRS.from_epsg(4326), boundary)
    assert np.isnan(out[5, 5])
    assert np.isfinite(out[1, 1])
    assert np.isfinite(out[5, 25]), "second part is field area"
    assert np.isnan(out[5, 15]), "gap between parts is masked"
    assert int(np.isfinite(out).sum()) == (100 - 16) + 100


def test_terrain_on_holed_field_excludes_hole_elevations(tmp_path):
    # Hole region carries a 900 m spike; it must not enter the field's elevation stats.
    bbox = [44.00, 15.00, 44.01, 15.01]
    data = np.full((10, 10), 100.0)
    data[3:7, 3:7] = 900.0
    dem = _write_dem(tmp_path / "holed.tif", data, bbox)
    _bbox, boundary = ta.field_terrain_extent({"type": "Polygon", "coordinates": [_OUTER, _HOLE]})
    r = ta.compute_field_terrain(dem, bbox, poly=boundary)
    assert r["computed"] is True, r
    assert r["elevation_m"]["max"] == 100.0


@pytest.mark.parametrize(
    "coords",
    [
        [[[44.0, 15.0], [44.1, 15.0], [44.0, 15.0]]],  # ring under 4 coordinates
        [_OUTER, [[44.003, 15.003], [44.004, 15.003], [44.003, 15.003]]],  # short hole
        [[[44.0, 15.0], [44.1, float("nan")], [44.1, 15.1], [44.0, 15.0]]],  # NaN
        [[[44.0, 15.0], [44.1, math.inf], [44.1, 15.1], [44.0, 15.0]]],  # Inf
        [[[44.0, 15.0], [44.1], [44.1, 15.1], [44.0, 15.1], [44.0, 15.0]]],  # short point
    ],
)
def test_invalid_rings_are_refused_not_reduced(coords):
    assert ta.field_terrain_extent({"type": "Polygon", "coordinates": coords}) == (None, None)


def test_compute_field_terrain_refuses_invalid_boundary(tmp_path):
    bbox = [44.00, 15.00, 44.01, 15.01]
    dem = _write_dem(tmp_path / "d.tif", np.full((10, 10), 100.0), bbox)
    bad = [[44.0, 15.0], [44.01, 15.0], [44.0, 15.0]]
    r = ta.compute_field_terrain(dem, bbox, poly=bad)
    assert r["computed"] is False
    assert r["source"] == "field-geometry-invalid"


def test_single_ring_boundary_still_works():
    bbox, ring = ta.field_terrain_extent({"type": "Polygon", "coordinates": [_OUTER]})
    assert ring == _OUTER
    arr, transform = _grid()
    out = mask_array_by_polygon(arr, transform, CRS.from_epsg(4326), ring)
    assert int(np.isfinite(out).sum()) == 100


@pytest.mark.parametrize(
    "data",
    [
        [[-32768, 110, -32768], [100, -32768, 120], [-32768, 130, -32768]],
        [[-32768, 100, -32768], [100, -32768, 100], [-32768, 100, -32768]],
    ],
)
@pytest.mark.parametrize("field_window", [False, True])
def test_missing_center_cannot_supply_slope(tmp_path, data, field_window):
    # Central differences can be finite at a missing center when both neighbors
    # are valid. The center is still not an observed DEM cell.
    bbox = [44, 15, 44.003, 15.003]
    dem = _write_dem(tmp_path / "cross.tif", np.array(data), bbox)
    r = ta.compute_field_terrain(dem, bbox) if field_window else ta.compute_slope_aspect(dem)
    assert r["computed"] is False, r
    assert r["source"] == _REFUSAL
    assert "slope_deg" not in r


def test_legacy_measured_plane_remains_valid(tmp_path):
    bbox = [44, 15, 44.003, 15.003]
    dem = _write_dem(tmp_path / "plane.tif", np.tile([100, 130, 160], (3, 1)), bbox)
    r = ta.compute_slope_aspect(dem)
    assert r["computed"] is True
    # 30 m per 0.001 degree of longitude at 15 N, not 30 m per an assumed 30 m pixel (45 degrees)
    assert r["slope_deg"]["mean"] == pytest.approx(15.6, abs=0.1)


# The slope of a whole DEM uses the pixel size of the file, never an assumed one.

_RISE = np.tile(np.arange(8) * 3.0, (8, 1))  # 3 m per column


def _dem_on(path, crs, step, data=_RISE):
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=data.shape[0],
        width=data.shape[1],
        count=1,
        dtype="float32",
        crs=crs,
        transform=from_origin(*((400000, 1.7e6) if step > 0.1 else (44, 15)), step, step),
    ) as dst:
        dst.write(data.astype("float32"), 1)
    return str(path)


@pytest.mark.parametrize(
    "crs,step,slope",
    [
        ("EPSG:32638", 10, 16.70),
        ("EPSG:32638", 30, 5.71),
        ("EPSG:2225", 10, 44.55),  # a grid in US survey feet
        ("EPSG:4326", 1 / 3600, 5.74),
    ],
)
def test_the_slope_uses_the_pixel_size_of_the_file(tmp_path, crs, step, slope):
    r = ta.compute_slope_aspect(_dem_on(tmp_path / "d.tif", crs, step))
    assert r["computed"] is True, r
    assert r["slope_deg"]["mean"] == pytest.approx(slope, abs=0.02)


def test_each_axis_has_its_own_pixel_size(tmp_path):
    dem = _dem_on(tmp_path / "d.tif", "EPSG:4326", 1 / 3600, _RISE.T)
    r = ta.compute_slope_aspect(dem)
    size = r["pixel_size_m"]
    assert size["x"] == pytest.approx(29.83, abs=0.05) and size["y"] == pytest.approx(
        30.73, abs=0.05
    )
    assert r["slope_deg"]["mean"] == pytest.approx(5.575, abs=0.01)


def test_a_dem_without_a_coordinate_system_has_no_slope(tmp_path):
    dem = _dem_on(tmp_path / "d.tif", None, 10)
    for declared in (None, 10.0):
        r = ta.compute_slope_aspect(dem, declared)
        assert r["computed"] is False and r["source"] == "dem-resolution-unavailable"
        assert "slope_deg" not in r


@pytest.mark.parametrize("declared", [30.0, 11.1, 8.9, 0.0, -10.0, float("nan"), float("inf")])
def test_a_declared_pixel_size_the_file_contradicts_is_refused(tmp_path, declared):
    r = ta.compute_slope_aspect(_dem_on(tmp_path / "d.tif", "EPSG:32638", 10), declared)
    assert r["computed"] is False and r["source"] == "dem-pixel-size-mismatch"
    assert r["pixel_size_m"] == {"x": 10.0, "y": 10.0}
    assert "slope_deg" not in r


def test_a_declared_pixel_size_never_replaces_the_one_of_the_file(tmp_path):
    """A nominal 30 m is accepted for one arc second; the slope is still the file's."""
    dem = _dem_on(tmp_path / "d.tif", "EPSG:4326", 1 / 3600)
    told, measured = ta.compute_slope_aspect(dem, 30.0), ta.compute_slope_aspect(dem)
    assert told["computed"] is True and told == measured


@pytest.mark.parametrize("nominal", [9.1, 10.9])
def test_a_nominal_size_near_the_one_of_the_file_is_accepted(tmp_path, nominal):
    dem = _dem_on(tmp_path / "d.tif", "EPSG:32638", 10)
    told = ta.compute_slope_aspect(dem, nominal)
    assert told["computed"] is True and told == ta.compute_slope_aspect(dem)


def test_the_slope_route_recommends_from_the_measured_slope(tmp_path, monkeypatch):
    import asyncio

    from raster_api_models import TerrainRequest
    from routers import analysis

    monkeypatch.setattr(analysis, "require_service_token", lambda *_: None)
    monkeypatch.setattr(analysis, "safe_raster_source", lambda path, *_: path)
    dem = _dem_on(tmp_path / "d.tif", "EPSG:32638", 10)

    def ask(**body):
        return asyncio.run(analysis.terrain_slope(TerrainRequest(dem_url=dem, **body), "t"))

    got = ask()
    assert got["water_harvesting"]["slope_deg_mean"] == 16.7
    assert "حجريّة" in got["water_harvesting"]["recommended_technique"]
    assert "water_harvesting" not in ask(pixel_size_m=30)
