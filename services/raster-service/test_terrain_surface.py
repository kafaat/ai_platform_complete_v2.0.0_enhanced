"""The surface shown in 3D is the elevation model itself: same cells, same holes, same metres."""

from __future__ import annotations

import asyncio

import db_persist
import numpy as np
import pytest
import rasterio
import routers.fields as fields
import terrain_analysis as ta
import terrain_render
import tile_render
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


def test_blocks_and_left_out_name_the_rows_first():
    got = ta._preview_surface(np.ones((50, 100)), 10, 10)
    assert (got["block"], got["left_out"]) == ([2, 3], [0, 1])
    assert (len(got["rows_m"]), len(got["rows_m"][0])) == (25, 33)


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
    path, ring = model(tmp_path / "d.tif", slope)
    south_west, _south_east, north_east, north_west, _ = ring
    rows = ask(path, [south_west, north_east, north_west, south_west])["surface"]["rows_m"]
    n = len(rows)
    assert (n, len(rows[0])) == (33, 33)
    for r, row in enumerate(rows):
        assert {type(v) for v in row[n - r + 1 :]} <= {type(None)}, "south-east of the boundary"
        assert None not in row[: max(0, n - r - 2)], "north-west of it"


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


@pytest.mark.parametrize(
    ("unit", "said"),
    [
        (u, "m")
        for u in (
            "m",
            "Meters",
            "m.",
            "m a.s.l.",
            "m amsl",
            "metres above mean sea level",
            "m (EGM2008)",
        )
    ]
    + [("m above EGM96 geoid", "m"), ("m above the WGS84 ellipsoid", "m"), ("m, EGM2008", "m")]
    + [("m (orthometric)", "m"), ("metres above ellipsoid (WGS 84)", "m")]
    + [("m above mean sea level (EGM96)", "m")]
    + [(u, None) for u in ("unknown", "None", "undefined", "N/A")],
)
def test_a_metre_is_read_with_its_datum_and_no_unit_is_not_a_wrong_one(tmp_path, slope, unit, said):
    assert ask(*model(tmp_path / "d.tif", slope, unit=unit))["surface"]["vertical_unit"] == said


@pytest.mark.parametrize(
    "unit",
    ["ft", "dm", "mm", "m/s", "metric feet", "m*10", "DN"]
    + [
        "m (feet)",
        "m (US survey foot)",
        "m (dm)",
        "m (x0.1)",
        "m above datum, value in ft",
        "m2",
        "m²",
        "m 0.1",
    ],
)
def test_what_only_starts_like_a_metre_is_refused(tmp_path, slope, unit):
    path, _ = model(tmp_path / "d.tif", slope, unit=unit)
    assert ta.compute_slope_aspect(path)["source"] == "dem-vertical-unit-unsupported"


def test_the_ground_step_is_taken_at_the_field_not_at_the_models_centre(tmp_path, slope):
    # 100 cells of 10 km: a stretched metre is 0.97 of a real one at the south edge, 0.89 north.
    affine = rasterio.Affine(10_000, 0, 4.9e6, 0, -10_000, 2.68e6)
    path, _ = model(tmp_path / "d.tif", slope, crs="EPSG:3857", affine=affine)
    corners = [affine * at for at in ((10, 95), (15, 95), (15, 90), (10, 90), (10, 95))]
    lons, lats = transform("EPSG:3857", "EPSG:4326", *zip(*corners, strict=True))
    field = [list(at) for at in zip(lons, lats, strict=True)]
    real = np.cos(np.radians((min(lats) + max(lats)) / 2))
    assert ask(path, field)["surface"]["dx_m"] == pytest.approx(10_000 * real, rel=2e-3)


def test_a_thinned_read_gives_numbers_but_no_surface(tmp_path):
    cols = np.arange(2100.0)[None].repeat(60, 0)
    result = ask(*model(tmp_path / "d.tif", 100 + cols))
    assert "surface" not in result
    assert result["slope_deg"]["mean"] == pytest.approx(5.71, abs=0.1)


def place(path, col, row, cells):
    """A square field of ``cells`` model cells whose north-west corner is at ``col``, ``row``."""
    with rasterio.open(path) as src:
        corners = [
            src.transform * (col + i * cells, row + j * cells)
            for i, j in ((0, 1), (1, 1), (1, 0), (0, 0), (0, 1))
        ]
        lons, lats = transform(src.crs, "EPSG:4326", *zip(*corners, strict=True))
    return [list(at) for at in zip(lons, lats, strict=True)]


SPOTS = [(c / 10, r / 10) for c in range(100, 110, 3) for r in range(100, 110, 3)]


@pytest.mark.parametrize("cells", [2.3, 3.4])
def test_a_field_of_two_or_three_cells_keeps_its_slope(tmp_path, cells):
    path, _ = model(tmp_path / "d.tif", 100 + 3.0 * np.arange(40)[None].repeat(40, 0))
    for col, row in SPOTS:
        slope_deg = ask(path, place(path, col, row, cells))["slope_deg"]
        assert slope_deg["mean"] == pytest.approx(16.7, abs=0.01), (col, row)


def test_edge_cells_whose_centre_is_outside_are_left_out_on_every_side(tmp_path):
    z = np.arange(400.0).reshape(20, 20)
    path, _ = model(tmp_path / "d.tif", z)
    with rasterio.open(path) as src:
        # From 0.6 of a cell past the lines 4, 5 to 0.4 past the lines 12, 14: no centre is held.
        corners = [
            src.transform * at for at in ((4.6, 5.6), (12.4, 5.6), (12.4, 14.4), (4.6, 14.4))
        ]
        lons, lats = transform(src.crs, "EPSG:4326", *zip(*corners, strict=True))
    ring = [list(at) for at in zip(lons, lats, strict=True)]
    rows = ask(path, ring + ring[:1])["surface"]["rows_m"]
    assert np.array_equal(rows, z[6:14, 5:12])


@pytest.mark.parametrize(
    "off,gap",
    [((10, 0), np.s_[:, 10:]), ((-10, 0), np.s_[:, :10]), ((0, 5), np.s_[15:]), ((0, -5), np.s_[:5])],
    ids=["east", "west", "south", "north"],
)  # fmt: skip
def test_the_part_of_a_field_beyond_the_model_is_a_gap(tmp_path, off, gap):
    path, _ = model(tmp_path / "d.tif", np.arange(400.0).reshape(20, 20))
    result = ask(path, place(path, *off, 20))
    rows = np.array(result["surface"]["rows_m"], dtype=float)
    beyond = np.zeros((20, 20), bool)
    beyond[gap] = True
    assert np.array_equal(np.isnan(rows), beyond)
    assert result["elevation_m"]["max"] == np.nanmax(rows)


def test_a_window_wider_than_the_read_limit_is_not_filled_up(tmp_path):
    path, _ = model(tmp_path / "d.tif", np.arange(400.0).reshape(20, 20))
    with rasterio.open(path) as src:
        box = rasterio.warp.transform_bounds(src.crs, "EPSG:4326", *src.bounds)
        ring = place(path, -20, -20, 60)
        lons, lats = zip(*ring, strict=True)
        wide = [min(lons), min(lats), max(lons), max(lats)]
        shape = {
            limit: tile_render.read_field_window(
                src, wide, max_dim=limit, poly_lonlat=ring, cells=True
            )[0].shape
            for limit in (100, 30)
        }
    assert box[0] > wide[0] and shape == {100: (60, 60), 30: (20, 20)}


@pytest.mark.parametrize("lost", ["east half", "north row", "west column", "south-east"])
def test_unmeasured_ground_at_the_edge_stays_a_gap(tmp_path, lost):
    z = np.arange(400.0).reshape(20, 20)
    at = {
        "east half": np.s_[:, 10:],
        "north row": np.s_[0],
        "west column": np.s_[:, 0],
        "south-east": np.s_[15:, 15:],
    }
    z[at[lost]] = np.nan
    rows = ask(*model(tmp_path / "d.tif", z))["surface"]["rows_m"]
    assert (len(rows), len(rows[0])) == (20, 20)
    assert np.array_equal([[v is None for v in row] for row in rows], np.isnan(z))


def test_the_window_is_the_models_own_cells(tmp_path):
    """Every cell the field touches, once: none repeated, skipped, or missing at an edge."""
    z = np.arange(1600.0).reshape(40, 40)
    path, _ = model(tmp_path / "d.tif", z)
    for cells in (2.3, 5, 6.5):
        for col, row in SPOTS:
            ring = place(path, col, row, cells)
            lons, lats = zip(*ring, strict=True)
            box = [min(lons), min(lats), max(lons), max(lats)]
            with rasterio.open(path) as src:
                got, *_ = tile_render.read_field_window(src, box, cells=True)
            top, left = divmod(int(got[0, 0]), 40)
            h, w = got.shape
            assert np.array_equal(got, z[top : top + h, left : left + w])
            assert left <= col and left + w >= col + cells - 1e-3
            assert top <= row and top + h >= row + cells - 1e-3


def test_a_field_smaller_than_a_soil_cell_keeps_its_value(tmp_path):
    path, _ = model(tmp_path / "d.tif", np.arange(1600.0).reshape(40, 40))
    for col, row in SPOTS:
        ring = place(path, col, row, 0.8)
        lons, lats = zip(*ring, strict=True)
        with rasterio.open(path) as src:
            got, *_ = tile_render.read_field_window(
                src, [min(lons), min(lats), max(lons), max(lats)], poly_lonlat=ring
            )
        assert np.isfinite(got).any(), (col, row)


def levels(path, ring, **over):
    lons, lats = zip(*ring, strict=True)
    box = [min(lons), min(lats), max(lons), max(lats)]
    return terrain_render.compute_field_contours(path, box, **{"interval_m": 10.0, **over})


def test_contours_and_tiles_follow_the_bands_calibration(tmp_path, slope):
    path, ring = model(tmp_path / "d.tif", slope, unit="metre")
    x, y = tile_render._lonlat_to_tile(ring[0][0] + 0.004, ring[0][1] + 0.004, 15)
    raw, _ = terrain_render._dem_mercator_tile(path, 15, x, y)
    with rasterio.open(path, "r+") as ds:
        ds.scales, ds.offsets = (0.1,), (1000.0,)
    heights = [f["properties"]["elevation_m"] for f in levels(path, ring)["features"]]
    assert heights == [1020.0, 1030.0]
    tile, _ = terrain_render._dem_mercator_tile(path, 15, x, y)
    assert np.nanmax(tile) == pytest.approx(np.nanmax(raw) * 0.1 + 1000, abs=0.01)
    with rasterio.open(path, "r+") as ds:
        ds.units = ("ft",)
    refused = levels(path, ring)
    assert (refused["computed"], refused["features"]) == (False, [])
    assert refused["source"] == "dem-vertical-unit-unsupported"
    assert terrain_render._dem_mercator_tile(path, 15, x, y) is None


@pytest.mark.parametrize("col", [10.0, 10.4, 10.7, -3.6])
def test_a_contour_lies_where_its_height_is(tmp_path, col):
    """Height 100 + column: the 115 m line is at the centre of cell 15, wherever the field starts."""
    path, _ = model(tmp_path / "d.tif", 100.0 + np.arange(40)[None].repeat(40, 0))
    lines = levels(path, place(path, col, 10.3, 20), interval_m=5.0)["features"]
    (line,) = (f["geometry"]["coordinates"] for f in lines if f["properties"]["elevation_m"] == 115)
    lons, lats = zip(*(at for part in line for at in part), strict=True)
    with rasterio.open(path) as src:
        xs, ys = transform("EPSG:4326", src.crs, lons, lats)
        cols = [(~src.transform * at)[0] for at in zip(xs, ys, strict=True)]
    assert cols == pytest.approx([15.5] * len(cols), abs=0.01)


def test_contours_do_not_call_a_covered_field_outside(tmp_path, slope):
    """A model stored from its south edge is not read, but the field does lie on it."""
    assert (
        levels(*geographic(tmp_path / "d.tif", slope, flip=(1, -1)))["source"] == "dem-read-failed"
    )


def test_contours_of_a_field_beside_the_model_say_so(tmp_path, slope):
    path, _ = model(tmp_path / "d.tif", slope)
    assert levels(path, place(path, 200, 200, 10))["source"] == "field-outside-dem"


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


@pytest.mark.parametrize("scale", [0.1, 1.0])  # 1.0: an offset alone moves the heights too
def test_the_bands_scale_and_offset_are_applied(tmp_path, slope, scale):
    path, ring = model(tmp_path / "d.tif", slope, unit="metre")
    plain, whole = ask(path, ring), ta.compute_slope_aspect(path)
    with rasterio.open(path, "r+") as ds:
        ds.scales, ds.offsets = (scale,), (1000.0,)
    result = ask(path, ring)
    for key in ("min", "max", "mean"):
        want = plain["elevation_m"][key] * scale + 1000
        assert result["elevation_m"][key] == pytest.approx(want, abs=1e-3)
    assert result["surface"]["rows_m"][10][10] > 1000
    moved = ta.compute_slope_aspect(path)["slope_deg"]["mean"]
    if scale == 1.0:
        assert moved == pytest.approx(whole["slope_deg"]["mean"], abs=1e-3)
    else:
        assert moved < whole["slope_deg"]["mean"] / 5


@pytest.mark.parametrize(
    ("what", "value"),
    [("offsets", float("inf")), ("scales", 0.0), ("scales", float("nan"))],
)
def test_a_meaningless_scale_is_refused(tmp_path, slope, what, value):
    path, ring = model(tmp_path / "d.tif", slope)
    with rasterio.open(path, "r+") as ds:
        setattr(ds, what, (value,))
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
    line = ask(path, place(path, 10 + shift, 10 + shift, cells))["surface"]["rows_m"][2]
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


def drawn_at(surface, lon, lat):
    """Column and row of a place on the drawn points, from what the surface says of itself."""
    at = surface["lonlat"]
    steps = np.array([at["east"], at["south"]]).T
    return np.linalg.solve(steps, np.array([lon, lat]) - at["first"])


@pytest.mark.parametrize("crs", ["EPSG:32638", "EPSG:3857", "EPSG:4326"])
@pytest.mark.parametrize("cell", [(0, 0), (31, 47), (99, 99), (12, 80)])
def test_a_place_in_the_field_is_found_on_the_drawn_points(tmp_path, slope, crs, cell):
    """Projected or in degrees: three model cells go into one drawn point, whose middle is 1.5."""
    make = geographic if crs == "EPSG:4326" else model
    path, ring = make(tmp_path / "d.tif", slope, crs=crs)
    surface = ask(path, ring)["surface"]
    assert surface["block"] == [3, 3]
    row, col = cell
    with rasterio.open(path) as src:
        x, y = src.transform * (col + 0.5, row + 0.5)
        (lon,), (lat,) = transform(src.crs, "EPSG:4326", [x], [y])
    expected = [(col + 0.5) / 3 - 0.5, (row + 0.5) / 3 - 0.5]
    assert drawn_at(surface, lon, lat) == pytest.approx(expected, abs=0.02)


def test_the_place_follows_the_fields_own_window(tmp_path, slope):
    """A field in one corner of the model: its first point is there, not at the model's corner."""
    path, _ = model(tmp_path / "d.tif", slope)
    ring = place(path, 60, 40, 20)
    surface = ask(path, ring)["surface"]
    assert surface["rows_m"][0][0] == 100 + 40 * 2 + 60
    with rasterio.open(path) as src:
        x, y = src.transform * (60.5, 40.5)
        (lon,), (lat,) = transform(src.crs, "EPSG:4326", [x], [y])
    assert surface["lonlat"]["first"] == pytest.approx([lon, lat], abs=1e-9)


def test_a_model_too_curved_for_straight_steps_gives_no_places():
    """A Mercator model over tens of degrees: straight steps would misplace a device."""
    surface = {"block": [1, 1], "rows_m": [[0.0] * 10 for _ in range(10)]}
    wide = rasterio.Affine(500_000, 0, 0, 0, -500_000, 8_000_000)
    assert ta._lonlat_grid(wide, rasterio.crs.CRS.from_epsg(3857), surface) == {}
    near = rasterio.Affine(30, 0, 4_900_000, 0, -30, 1_680_000)
    assert ta._lonlat_grid(near, rasterio.crs.CRS.from_epsg(3857), surface)["lonlat"]


@pytest.mark.parametrize("shape,block", [((40, 160), [1, 4]), ((160, 40), [4, 1])])
def test_a_place_in_a_long_field_is_found_where_the_two_steps_differ(tmp_path, shape, block):
    path, ring = model(tmp_path / "d.tif", 100 + 2.0 * np.indices(shape)[0])
    surface = ask(path, ring)["surface"]
    assert surface["block"] == block
    row, col = shape[0] - 9, shape[1] - 7
    with rasterio.open(path) as src:
        x, y = src.transform * (col + 0.5, row + 0.5)
        (lon,), (lat,) = transform(src.crs, "EPSG:4326", [x], [y])
    expected = [(col + 0.5) / block[1] - 0.5, (row + 0.5) / block[0] - 0.5]
    assert drawn_at(surface, lon, lat) == pytest.approx(expected, abs=0.02)


@pytest.mark.parametrize("thinned", [False, True])
def test_a_mask_of_the_files_own_makes_no_height_of_the_no_data_value(
    tmp_path, slope, monkeypatch, thinned
):
    """The file declares -9999 as "no data" and, by a mask inside it, calls such a cell valid."""
    heights = slope[:30, :30].copy()
    row, col = 15, 19  # one of the cells a thinned read keeps
    heights[row, col] = -9999.0
    heights[row, col + 1] = np.inf
    path, ring = model(tmp_path / "d.tif", heights, unit="metre")
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True), rasterio.open(path, "r+") as ds:
        ds.nodata = -9999.0
        ds.write_mask(np.full(heights.shape, 255, dtype="uint8"))
    with rasterio.open(path) as ds:
        assert ds.read_masks(1)[row, col] == 255 and ds.read(1)[row, col] == -9999.0
    if thinned:
        read = tile_render.read_field_window
        monkeypatch.setattr(
            tile_render, "read_field_window", lambda *a, **k: read(*a, **{**k, "max_dim": 7})
        )
    result = ask(path, ring)
    assert result["elevation_m"]["min"] >= 100.0
    if not thinned:
        assert result["surface"]["rows_m"][row][col : col + 2] == [None, None]
    assert ta.compute_slope_aspect(path)["slope_deg"]["max"] < 20
    levels_seen = [f["properties"]["elevation_m"] for f in levels(path, ring)["features"]]
    assert levels_seen and min(levels_seen) >= 100.0
    lon, lat = np.mean(ring, axis=0)
    x, y = tile_render._lonlat_to_tile(lon, lat, 15)
    tile, _ = terrain_render._dem_mercator_tile(path, 15, x, y)
    assert np.nanmin(tile) >= 100.0


def test_a_thinned_read_takes_no_average_that_holds_the_no_data_value(tmp_path, monkeypatch):
    path, ring = model(tmp_path / "d.tif", np.full((60, 60), 100.0), unit="metre")
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True), rasterio.open(path, "r+") as ds:
        ds.nodata = -9999.0
        heights = ds.read(1)
        heights[30, 30] = -9999.0
        ds.write(heights, 1)
        ds.write_mask(np.full(heights.shape, 255, dtype="uint8"))
    with rasterio.open(path, "r+") as ds:
        ds.build_overviews([2], rasterio.enums.Resampling.average)
    with rasterio.open(path) as ds:
        assert ds.read(1, out_shape=(30, 30)).min() < -2000
    read = tile_render.read_field_window
    monkeypatch.setattr(
        tile_render, "read_field_window", lambda *a, **k: read(*a, **{**k, "max_dim": 30})
    )
    assert ask(path, ring)["elevation_m"]["min"] == 100


def test_the_no_data_value_is_compared_before_the_heights_are_rounded(tmp_path):
    path, _ = model(tmp_path / "d.tif", np.zeros((4, 4)))
    declared = 2**24 + 1  # float32 holds no such number: it becomes the height beside it
    with rasterio.open(path) as ds:
        profile = {**ds.profile, "dtype": "uint32", "nodata": declared}
    heights = np.full((4, 4), declared - 1, dtype="uint32")
    heights[1, 1] = declared
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True), rasterio.open(path, "w", **profile) as ds:
        ds.write(heights, 1)
        ds.write_mask(np.full((4, 4), 255, dtype="uint8"))
    with rasterio.open(path) as ds:
        read = tile_render.read_measured(ds)
    assert np.isnan(read[1, 1]) and np.isfinite(read).sum() == 15


def test_the_sea_is_a_height_and_a_cell_the_mask_leaves_out_is_none(tmp_path):
    heights = np.zeros((30, 30))
    heights[:, 15:] = 5.0
    heights[10, 10] = 9000.0
    path, ring = model(tmp_path / "d.tif", heights, unit="metre")
    valid = np.where(heights == 9000.0, 0, 255).astype("uint8")
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True), rasterio.open(path, "r+") as ds:
        ds.write_mask(valid)
    seen = ask(path, ring)["elevation_m"]
    assert (seen["min"], seen["max"]) == (0.0, 5.0)


def test_a_map_of_the_soil_is_read_as_before(tmp_path):
    """The rule for heights does not change what a soil map shows."""
    path, _ = model(tmp_path / "s.tif", np.full((60, 60), 100.0))
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True), rasterio.open(path, "r+") as ds:
        ds.nodata = -9999.0
        values = ds.read(1)
        values[31, 31] = -9999.0
        ds.write(values, 1)
        ds.write_mask(np.full(values.shape, 255, dtype="uint8"))
    with rasterio.open(path) as ds:
        box = rasterio.warp.transform_bounds(ds.crs, "EPSG:4326", *ds.bounds)
        soil = tile_render.read_field_window(ds, box)[0]
        height = tile_render.read_field_window(ds, box, cells=True)[0]
    assert np.nanmin(soil) == -9999.0  # the file's own mask answers for a soil map
    assert np.nanmin(height) == 100.0
