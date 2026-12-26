"""The surface shown in 3D is the elevation model itself: same cells, same holes, same metres."""

from __future__ import annotations

import asyncio

import db_persist
import numpy as np
import pytest
import rasterio
import routers.fields as fields
import terrain_analysis as ta
from rasterio.warp import transform
from test_terrain_one_source import AREA, dem, glo30, registry  # noqa: F401

CORNER = {
    "EPSG:3857": (4_900_000.0, 1_680_000.0),
    "EPSG:32638": (400_000.0, 1_700_000.0),
    "EPSG:2225": (6_500_000.0, 2_000_000.0),
}


def model(path, z, crs="EPSG:32638", affine=None, unit=None, east=1.0):
    """A model of 10-unit cells, and the ring (longitude, latitude) of its ``east`` part."""
    x, y = CORNER[crs]
    h, w = z.shape
    affine = affine or rasterio.Affine(10, 0, x, 0, -10, y + 10 * h)
    with rasterio.open(
        path, "w", driver="GTiff", height=h, width=w, count=1, dtype="float32", crs=crs,
        transform=affine,
    ) as ds:  # fmt: skip
        ds.write(z.astype("float32"), 1)
        if unit:
            ds.units = (unit,)
    corners = [affine * at for at in ((0, h), (w * east, h), (w * east, 0), (0, 0), (0, h))]
    lons, lats = transform(crs, "EPSG:4326", *zip(*corners, strict=True))
    return str(path), [list(at) for at in zip(lons, lats, strict=True)]


def ask(path, ring, poly="ring", **over):
    lons, lats = zip(*ring, strict=True)
    box = [min(lons), min(lats), max(lons), max(lats)]
    asked = {"poly": ring if poly == "ring" else poly, "include_surface": True, **over}
    result = ta.compute_field_terrain(path, box, **asked)
    assert result["computed"] is True, result
    return result


def test_preview_keeps_every_cell_when_the_field_is_small():
    z = np.arange(12.0).reshape(3, 4)
    assert ta._preview_surface(z, 10, 20) == {
        "dx_m": 10,
        "dy_m": 20,
        "block": [1, 1],
        "left_out": [0, 0],
        "rows_m": [[0, 1, 2, 3], [4, 5, 6, 7], [8, 9, 10, 11]],
    }


def test_preview_is_bounded_and_its_step_grows_with_the_blocks():
    z = np.repeat(np.repeat(np.arange(50.0).reshape(1, 50), 2, 1), 97, 0)
    got = ta._preview_surface(z, 10, 20)
    assert (got["dx_m"], got["dy_m"]) == (30, 60)
    assert (got["block"], got["left_out"]) == ([3, 3], [1, 1])
    assert (len(got["rows_m"]), len(got["rows_m"][0])) == (32, 33)
    assert got["rows_m"][0][:2] == [pytest.approx(0.333), pytest.approx(1.667)]


def test_a_block_touching_an_unmeasured_cell_stays_a_hole():
    z = np.full((100, 100), 7.0)
    z[0, 0] = np.nan
    rows = ta._preview_surface(z, 10, 10)["rows_m"]
    assert rows[0][0] is None
    assert rows[0][1] == rows[1][0] == 7


@pytest.mark.parametrize("dx", [0, -1, float("nan"), float("inf")])
def test_no_surface_without_a_real_step(dx):
    assert ta._preview_surface(np.ones((4, 4)), dx, 10) is None


def test_no_surface_when_no_four_neighbours_are_measured():
    z = np.where(np.indices((6, 6)).sum(0) % 2, 1.0, np.nan)
    assert ta._preview_surface(z, 10, 10) is None
    assert ta._preview_surface(np.ones((1, 6)), 10, 10) is None


@pytest.fixture
def slope():
    rows, cols = np.mgrid[0:100, 0:100]
    return 100 + rows * 2.0 + cols


def test_surface_only_when_asked_and_only_inside_a_stored_boundary(tmp_path, slope):
    path, ring = model(tmp_path / "d.tif", slope)
    assert "surface" not in ask(path, ring, include_surface=False)
    assert "surface" not in ask(path, ring, poly=None)
    assert ask(path, ring)["surface"]["dx_m"] == 30


def test_surface_holds_nothing_outside_the_boundary(tmp_path, slope):
    path, ring = model(tmp_path / "d.tif", slope, east=0.5)
    lons, lats = zip(*ring, strict=True)
    wide = [min(lons), min(lats), 2 * max(lons) - min(lons), max(lats)]
    got = ta.compute_field_terrain(path, wide, poly=ring, include_surface=True)
    rows = got["surface"]["rows_m"]
    assert len(rows[0]) > 30, "the window reaches past the field"
    assert {type(v) for row in rows for v in row[18:]} == {type(None)}
    assert sum(v is not None for row in rows for v in row[:16]) > 300


def test_first_row_is_the_north_and_first_column_the_west(tmp_path, slope):
    rows = ask(*model(tmp_path / "d.tif", slope))["surface"]["rows_m"]
    middle = len(rows) // 2
    assert rows[middle - 5][middle] < rows[middle + 5][middle]
    assert rows[middle][middle - 5] < rows[middle][middle + 5]
    assert rows[middle + 1][middle] - rows[middle][middle] == pytest.approx(6, abs=0.01)
    assert rows[middle][middle + 1] - rows[middle][middle] == pytest.approx(3, abs=0.01)


def test_feet_across_are_measured_as_metres_and_give_no_surface(tmp_path, slope):
    path, ring = model(tmp_path / "d.tif", slope, crs="EPSG:2225")
    result = ask(path, ring)
    assert "surface" not in result
    # Ten feet across and 1 or 2 metres up: 36 degrees, not the 13 of ten metres.
    assert result["slope_deg"]["mean"] == pytest.approx(36.3, abs=0.3)


@pytest.mark.parametrize("unit", ["metre", None])
def test_the_surface_says_whether_the_model_declares_metres(tmp_path, slope, unit):
    surface = ask(*model(tmp_path / "d.tif", slope, unit=unit))["surface"]
    assert surface["vertical_unit"] == ("m" if unit else None)


def test_web_mercator_is_measured_on_the_ground(tmp_path, slope):
    path, ring = model(tmp_path / "d.tif", slope, crs="EPSG:3857")
    # At 14.9 degrees north a stretched metre is 0.966 of a real one; blocks are 3 cells.
    assert ask(path, ring)["surface"]["dx_m"] == pytest.approx(30 * 0.9664, rel=2e-3)


@pytest.mark.parametrize("which", ["compute_field_terrain", "compute_slope_aspect"])
@pytest.mark.parametrize("where", ["unit", "band", "file"])
def test_heights_declared_in_feet_are_refused(tmp_path, slope, which, where):
    path, ring = model(tmp_path / "d.tif", slope, unit="ft" if where == "unit" else "metre")
    if where != "unit":
        with rasterio.open(path, "r+") as ds:
            ds.update_tags(*([1] if where == "band" else []), Vertical_Unit="US survey foot")
    lons, lats = zip(*ring, strict=True)
    asked = {
        "compute_field_terrain": lambda: ta.compute_field_terrain(
            path, [min(lons), min(lats), max(lons), max(lats)], poly=ring
        ),
        "compute_slope_aspect": lambda: ta.compute_slope_aspect(path),
    }
    result = asked[which]()
    assert (result["computed"], result["source"]) == (False, "dem-vertical-unit-unsupported")
    assert result["reason"]


def test_the_bands_scale_and_offset_are_applied(tmp_path, slope):
    path, ring = model(tmp_path / "d.tif", slope, unit="metre")
    plain, whole = ask(path, ring), ta.compute_slope_aspect(path)
    with rasterio.open(path, "r+") as ds:
        ds.scales, ds.offsets = (0.1,), (1000.0,)
    result = ask(path, ring)
    for key in ("min", "max", "mean"):
        want = plain["elevation_m"][key] * 0.1 + 1000
        assert result["elevation_m"][key] == pytest.approx(want, abs=1e-3)
    assert result["surface"]["rows_m"][10][10] > 1000
    assert ta.compute_slope_aspect(path)["slope_deg"]["mean"] < whole["slope_deg"]["mean"] / 5


def test_a_meaningless_scale_is_refused(tmp_path, slope):
    path, ring = model(tmp_path / "d.tif", slope)
    with rasterio.open(path, "r+") as ds:
        ds.offsets = (float("inf"),)
    result = ta.compute_slope_aspect(path)
    assert (result["computed"], result["source"]) == (False, "dem-calibration-invalid")


GEO = {"west": 44.0, "north": 15.02, "x": 2e-4, "y": 1e-4}


def geographic(path, z, crs="EPSG:4326", flip=(1, 1)):
    a = rasterio.Affine(GEO["x"], 0, GEO["west"], 0, -GEO["y"], GEO["north"])
    if flip != (1, 1):  # The same ground, stored from the opposite edge.
        a *= rasterio.Affine.translation(50, 50) * rasterio.Affine.scale(*flip)
        a *= rasterio.Affine.translation(-50, -50)
    with rasterio.open(
        path, "w", driver="GTiff", height=100, width=100, count=1, dtype="float32", crs=crs,
        transform=a,
    ) as ds:  # fmt: skip
        ds.write(z.astype("float32"), 1)
    w, n = GEO["west"], GEO["north"]
    e, s = w + 100 * GEO["x"], n - 100 * GEO["y"]
    return str(path), [[w, s], [e, s], [e, n], [w, n], [w, s]]


def test_east_and_north_steps_are_not_exchanged(tmp_path, slope):
    surface = ask(*geographic(tmp_path / "d.tif", slope))["surface"]
    assert surface["dx_m"] == pytest.approx(3 * 21.5, rel=0.01)
    assert surface["dy_m"] == pytest.approx(3 * 11.1, rel=0.01)


def test_another_degree_reference_gives_no_surface(tmp_path, slope):
    assert "surface" not in ask(*geographic(tmp_path / "d.tif", slope, crs="EPSG:4267"))


@pytest.mark.parametrize("flip", [(1, -1), (-1, 1)], ids=["south up", "east first"])
def test_a_model_stored_from_the_other_edge_gives_no_surface(tmp_path, slope, flip):
    path, ring = geographic(tmp_path / "d.tif", slope, flip=flip)
    box = [ring[0][0], ring[0][1], ring[2][0], ring[2][1]]
    result = ta.compute_field_terrain(path, box, poly=ring, include_surface=True)
    assert "surface" not in result


@pytest.mark.parametrize("shift", [0.3, 0.5, 0.75])
@pytest.mark.parametrize("cells", [4, 5.5, 7.25])
def test_an_even_slope_has_no_false_step(tmp_path, shift, cells):
    rows, cols = np.mgrid[0:40, 0:40]
    path, _ = model(tmp_path / "d.tif", 100 + 3.0 * cols)
    with rasterio.open(path) as src:
        corners = [
            src.transform * (10 + shift + i * cells, 10 + shift + j * cells)
            for i, j in ((0, 1), (1, 1), (1, 0), (0, 0), (0, 1))
        ]
        lons, lats = transform(src.crs, "EPSG:4326", *zip(*corners, strict=True))
    line = ask(path, [list(at) for at in zip(lons, lats, strict=True)])["surface"]["rows_m"][2]
    line = [v for v in line if v is not None]
    assert len(line) >= 3
    assert np.diff(line) == pytest.approx([3.0] * (len(line) - 1), abs=1e-3)


def test_a_turned_model_gives_no_surface(tmp_path, slope):
    x, y = CORNER["EPSG:32638"]
    turned = rasterio.Affine.translation(x, y) * rasterio.Affine.rotation(5) * rasterio.Affine.scale(10, -10)  # fmt: skip
    path, ring = model(tmp_path / "d.tif", slope, affine=turned)
    assert "surface" not in ask(path, ring)


@pytest.mark.parametrize("asked", [True, False])
def test_the_route_passes_the_question_and_the_source(registry, tmp_path, monkeypatch, asked):  # noqa: F811
    west, south, east, north = AREA
    ring = [[west, south], [east, south], [east, north], [west, north], [west, south]]

    async def geometry(*_):
        return {"type": "Polygon", "coordinates": [ring]}

    monkeypatch.setattr(db_persist, "fetch_field_geometry", geometry)
    registry(glo30(dem(tmp_path / "glo.tif"), vertical_datum="EGM2008"))
    result = asyncio.run(fields.field_terrain("f1", bbox=None, include_surface=asked))
    assert result["computed"] is True
    assert ("surface" in result) is asked
    if asked:
        assert result["terrain_source"]["vertical_datum"] == "EGM2008"
        assert 60 < result["surface"]["dx_m"] < 80
