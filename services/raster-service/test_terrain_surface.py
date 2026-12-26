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

CORNER = {"EPSG:32638": (400_000.0, 1_700_000.0), "EPSG:2225": (6_500_000.0, 2_000_000.0)}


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
        "rows_m": [[0, 1, 2, 3], [4, 5, 6, 7], [8, 9, 10, 11]],
    }


def test_preview_is_bounded_and_its_step_grows_with_the_blocks():
    z = np.repeat(np.repeat(np.arange(50.0).reshape(1, 50), 2, 1), 97, 0)
    got = ta._preview_surface(z, 10, 20)
    assert (got["dx_m"], got["dy_m"]) == (30, 60)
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


@pytest.mark.parametrize(
    "over",
    [{"crs": "EPSG:2225"}, {"unit": "ft"}, {"unit": "metre"}],
    ids=["feet across", "feet up", "metres"],
)
def test_a_model_whose_metres_are_not_sure_gives_no_surface(tmp_path, slope, over):
    result = ask(*model(tmp_path / "d.tif", slope, **over))
    assert ("surface" in result) is (over == {"unit": "metre"})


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
