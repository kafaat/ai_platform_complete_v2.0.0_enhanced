"""Registry and tile readiness must agree even without FIELD_DEM_PATH."""

import asyncio
import json

import numpy as np
import pytest
from routers import terrain_tiles as tiles


@pytest.mark.parametrize("case", ["global", "regional", "broken", "inactive", "legacy", "absent"])
def test_tile_source(tmp_path, monkeypatch, case):
    rasterio = pytest.importorskip("rasterio")
    path = tmp_path / "dem.tif"
    if case == "broken":
        path.write_bytes(b"not a raster")
    elif case != "absent":
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            width=32,
            height=32,
            count=1,
            dtype="float32",
            crs="EPSG:4326",
            transform=rasterio.transform.from_origin(44, 15, 0.001, 0.001),
        ) as ds:
            ds.write(np.arange(1024, dtype="float32").reshape(32, 32), 1)
    cfg = tmp_path / "sources.json"
    src = dict(
        id="copernicus-glo30",
        status="inactive" if case == "inactive" else "active",
        uri=str(path),
        native_resolution_m=30,
        provisioned=True,
        coverage_type="selected_areas" if case == "regional" else "global",
        coverage_bbox=[44, 14.97, 44.03, 15],
    )
    cfg.write_text(json.dumps({"sources": [] if case == "legacy" else [src]}))
    monkeypatch.setenv("TERRAIN_SOURCES_CONFIG", str(cfg))
    monkeypatch.delenv("FIELD_DEM_PATH", raising=False)
    if case == "legacy":
        monkeypatch.setenv("FIELD_DEM_PATH", str(path))
    expected = case in ("global", "legacy", "regional")
    assert asyncio.run(tiles.terrain_status())["dem_configured"] is expected
    for layer in ("hillshade", "slope"):
        assert asyncio.run(tiles.terrain_tilejson(layer))["available"] is expected
    if case == "regional":
        assert tiles._dem_for([44, 14.98, 44.01, 15]) == str(path)
        assert tiles._dem_for([43, 14.98, 44.01, 15]) is None
    import tile_render

    x, y = tile_render._lonlat_to_tile(44.016, 14.984, 15)
    token = tiles.REQ_TENANT.set("test-tenant")
    try:
        for route in (tiles.hillshade_tile, tiles.slope_tile):
            response = asyncio.run(route(15, x, y))
            assert response.body.startswith(b"\x89PNG")
            assert (response.body != tiles.TRANSPARENT_PNG) is expected
            if not expected:
                assert response.headers["cache-control"] == "no-store"
    finally:
        tiles.REQ_TENANT.reset(token)


def test_surface_explicit_bounded_and_masked(tmp_path):
    import terrain_analysis as ta
    from test_terrain_render import _synthetic_dem

    path, bbox = _synthetic_dem(tmp_path)
    x, y, east, north = bbox
    poly = [[x, y], [east, y], [east, north], [x, north], [x, y]]
    summary = ta.compute_field_terrain(path, bbox, poly=poly)
    assert "surface" not in summary
    assert "surface" not in ta.compute_field_terrain(path, bbox, include_surface=True)
    full = ta.compute_field_terrain(path, bbox, poly=poly, include_surface=True)
    grid = full.pop("surface")
    assert full == summary and full["computed"]
    assert 0 < grid["dx_m"] < grid["dy_m"]
    rows = grid["rows_m"]
    assert len(rows) == len(rows[0]) == 30
    assert rows[0][0] is None
    assert rows[10][10] == pytest.approx(1282)
    json.dumps(grid, allow_nan=False)


def test_no_bridge_over_masked_cells():
    import terrain_analysis as ta

    data = np.ones((96, 96))
    data[48, 48] = np.nan
    rows = ta._preview_surface(data, 10, 10)["rows_m"]
    assert rows[24][24] is None
    assert rows[23][24] == 1
    assert ta._preview_surface(data, 0, 1) is None
    data[:, ::2] = np.nan
    assert ta._preview_surface(data, 10, 10) is None


def _box_ring(bbox):
    x, y, east, north = bbox
    return [[x, y], [east, y], [east, north], [x, north], [x, y]]


@pytest.mark.parametrize("start_col,start_row", [(3.2, 4.1), (-3.5, -2.0)])
def test_preview_centres_match_full_dem(tmp_path, start_col, start_row):
    import rasterio
    import terrain_analysis as ta
    from test_terrain_render import _synthetic_dem

    path, (west, _, _, north) = _synthetic_dem(tmp_path)
    with rasterio.open(path, "r+") as src:
        src.set_band_unit(1, "m")
    step = 0.0003
    bbox = [west + start_col * step, north - 41.9 * step, west + 56.9 * step, north - start_row * step]
    summary = ta.compute_field_terrain(path, bbox, poly=_box_ring(bbox))
    result = ta.compute_field_terrain(path, bbox, poly=_box_ring(bbox), include_surface=True)
    surface = result.pop("surface")
    assert result == summary
    geo = surface["grid_wgs84"]
    # Two native columns per block and one row. The last partial block is omitted.
    x0, y0 = max(0, int(start_col)), max(0, int(start_row))
    assert geo == pytest.approx(
        dict(lon0=west + (x0 + 1) * step, lat0=north - (y0 + 0.5) * step, dlon=2 * step, dlat=step),
        abs=1e-10,
    )
    with rasterio.open(path) as src:
        native = src.read(1, masked=True)
        for r, line in enumerate(surface["rows_m"]):
            for c, value in enumerate(line):
                y, x = y0 + r, x0 + c * 2
                assert (geo["lon0"] + c * geo["dlon"], geo["lat0"] - r * geo["dlat"]) == pytest.approx(
                    (west + (x + 1) * step, north - (y + 0.5) * step), abs=1e-10
                )
                block = native[y, x:x + 2]
                if block.mask.any():
                    assert value is None
                else:
                    assert value == pytest.approx(float(block.mean()), abs=0.0005)


def test_projected_grid_not_labelled_as_degrees(tmp_path):
    import terrain_analysis as ta
    from test_raster_crs_window import _LL_BBOX, _make_projected_raster

    path = str(tmp_path / "utm.tif")
    _make_projected_raster(path, np.arange(400).reshape(20, 20))
    grid = ta.compute_field_terrain(path, _LL_BBOX, poly=_box_ring(_LL_BBOX), include_surface=True)["surface"]
    assert "grid_wgs84" not in grid and grid["rows_m"]


def test_capped_read_has_no_device_grid(tmp_path, monkeypatch):
    import terrain_analysis as ta
    import tile_render
    from test_terrain_render import _synthetic_dem

    read = tile_render.read_field_window
    monkeypatch.setattr(tile_render, "read_field_window", lambda *a, **kw: read(*a, max_dim=24, **kw))
    path, bbox = _synthetic_dem(tmp_path)
    grid = ta.compute_field_terrain(path, bbox, poly=_box_ring(bbox), include_surface=True)["surface"]
    assert "grid_wgs84" not in grid and len(grid["rows_m"]) == 24


def test_scaled_elevations_apply_to_summary_and_preview(tmp_path):
    import rasterio
    import terrain_analysis as ta
    from test_terrain_render import _synthetic_dem

    path, bbox = _synthetic_dem(tmp_path)
    with rasterio.open(path, "r+") as src:
        src.scales = (0.1,)
        src.offsets = (500.0,)
    result = ta.compute_field_terrain(path, bbox, poly=_box_ring(bbox), include_surface=True)
    assert result["surface"]["rows_m"][0][0] is None
    assert result["surface"]["rows_m"][10][10] == pytest.approx(628.2)
    assert result["elevation_m"]["max"] == pytest.approx(643.6)


@pytest.mark.parametrize("source", ["header", "band", "dataset"])
def test_explicit_metre_unit_enables_device_grid(tmp_path, source):
    import rasterio
    import terrain_analysis as ta
    from test_terrain_render import _synthetic_dem

    path, bbox = _synthetic_dem(tmp_path)
    with rasterio.open(path, "r+") as src:
        if source == "header":
            src.set_band_unit(1, "m")
        elif source == "band":
            src.update_tags(1, Units=" METRES ")
        else:
            src.update_tags(vertical_unit="meter")
    result = ta.compute_field_terrain(path, bbox, poly=_box_ring(bbox), include_surface=True)
    assert result["vertical_unit"] == result["surface"]["vertical_unit"] == "m"
    assert "grid_wgs84" in result["surface"]


def test_horizontal_units_do_not_confirm_height(tmp_path):
    import rasterio
    import terrain_analysis as ta
    from test_terrain_render import _synthetic_dem

    path, bbox = _synthetic_dem(tmp_path)
    with rasterio.open(path, "r+") as src:
        src.update_tags(horizontal_units="m")
    result = ta.compute_field_terrain(path, bbox, poly=_box_ring(bbox), include_surface=True)
    assert result["computed"] and result["vertical_unit"] is None
    assert result["surface"]["vertical_unit"] is None
    assert "grid_wgs84" not in result["surface"]


@pytest.mark.parametrize("source", ["header", "band", "dataset", "conflict", "unknown"])
def test_unsupported_vertical_unit_never_yields_metric_summary(tmp_path, source):
    import rasterio
    import terrain_analysis as ta
    from test_terrain_render import _synthetic_dem

    path, bbox = _synthetic_dem(tmp_path)
    with rasterio.open(path, "r+") as src:
        if source == "header":
            src.set_band_unit(1, "ft")
        elif source == "band":
            src.update_tags(1, UNITTYPE="US survey feet")
        elif source == "dataset":
            src.update_tags(vertical_units="cm")
        elif source == "conflict":
            src.set_band_unit(1, "m")
            src.update_tags(1, unit="foot")
        else:
            src.update_tags(1, units="unknown")
    for result in (
        ta.compute_field_terrain(path, bbox, poly=_box_ring(bbox), include_surface=True),
        ta.compute_slope_aspect(path),
    ):
        assert result["computed"] is False
        assert result["source"] == "dem-vertical-unit-unsupported"
        assert not {"surface", "slope_deg", "elevation_m"}.intersection(result)


def test_full_dem_slope_honours_metric_scale(tmp_path):
    import rasterio
    import terrain_analysis as ta
    from test_terrain_render import _synthetic_dem

    path, _ = _synthetic_dem(tmp_path)
    raw = ta.compute_slope_aspect(path)
    with rasterio.open(path, "r+") as src:
        src.set_band_unit(1, "m")
        src.scales = (0.25,)
        src.offsets = (100.0,)
    calibrated = ta.compute_slope_aspect(path)
    assert calibrated["slope_deg"]["mean"] < raw["slope_deg"]["mean"]
    assert calibrated["vertical_unit"] == "m"


def _write_calibrated_source(tmp_path, monkeypatch, *, unit="m", scale=0.25, offset=900.0):
    rasterio = pytest.importorskip("rasterio")
    path = tmp_path / "calibrated.tif"
    with rasterio.open(
        path, "w", driver="GTiff", width=32, height=32, count=1, dtype="int16",
        crs="EPSG:4326", transform=rasterio.transform.from_origin(44, 15, 0.001, 0.001)
    ) as ds:
        ds.write(np.arange(1024, dtype="int16").reshape(32, 32), 1)
        ds.set_band_unit(1, unit)
        ds.scales = (scale,)
        ds.offsets = (offset,)
    cfg = tmp_path / "sources.json"
    cfg.write_text(json.dumps({"sources": []}))
    monkeypatch.setenv("TERRAIN_SOURCES_CONFIG", str(cfg))
    monkeypatch.setenv("FIELD_DEM_PATH", str(path))
    return str(path)


@pytest.mark.parametrize("metadata", [{"unit": "ft"}, {"scale": 0.0}])
def test_unusable_vertical_calibration_rejected_everywhere(tmp_path, monkeypatch, metadata):
    import terrain_render
    import tile_render

    path = _write_calibrated_source(tmp_path, monkeypatch, **metadata)
    assert not asyncio.run(tiles.terrain_status())["dem_configured"]
    assert not asyncio.run(tiles.terrain_tilejson())["available"]
    x, y = tile_render._lonlat_to_tile(44.016, 14.984, 15)
    assert terrain_render._dem_mercator_tile(path, 15, x, y) is None
    contours = terrain_render.compute_field_contours(path, [44, 14.968, 44.032, 15], 10)
    assert not contours["computed"] and contours["features"] == []


def test_xyz_elevations_apply_gain_and_offset(tmp_path, monkeypatch):
    import terrain_render
    import tile_render

    path = _write_calibrated_source(tmp_path, monkeypatch)
    x, y = tile_render._lonlat_to_tile(44.016, 14.984, 15)
    grid, _ = terrain_render._dem_mercator_tile(path, 15, x, y)
    assert 900 <= np.nanmin(grid) < np.nanmax(grid) <= 1155.75


def test_contours_use_the_same_calibration_as_the_mesh(tmp_path, monkeypatch):
    import terrain_render

    path = _write_calibrated_source(tmp_path, monkeypatch)
    contours = terrain_render.compute_field_contours(path, [44, 14.968, 44.032, 15], 10)
    levels = {f["properties"]["elevation_m"] for f in contours["features"]}
    assert 900 <= min(levels) < 920 and 1140 <= max(levels) <= 1155.75


def test_tile_resolution_uses_one_registry_snapshot(monkeypatch):
    # A global source becoming readable after the first lookup must not be
    # unpacked as a regional source during fallback for that same tile.
    from unittest.mock import Mock

    import terrain_source_registry as tsr

    read = Mock(side_effect=[[], [{"coverage_type": "global", "uri": "global.tif"}]])
    monkeypatch.setattr(tsr, "servable_sources", read)
    assert tiles._tile_dem(12, 2500, 1800) is None
    read.assert_called_once_with()
