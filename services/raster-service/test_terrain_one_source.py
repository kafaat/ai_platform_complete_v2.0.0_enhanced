"""Every terrain answer rests on the same source: the registry's, not ``FIELD_DEM_PATH`` alone.

With a source switched on in the registry only, ``/v1/terrain/status`` said "configured" while the
TileJSON, the tiles and the contours looked at ``FIELD_DEM_PATH`` and stayed empty.
"""

from __future__ import annotations

import asyncio
import os
import zipfile
from io import BytesIO

import main
import numpy as np
import pytest
import rasterio
import routers.fields as fields
import routers.terrain_tiles as tt
import terrain_source_registry as tsr
import tile_render
import yaml
from PIL import Image
from rasterio.transform import from_origin

AREA = [45.0, 15.5, 45.018, 15.518]
CENTRE = (45.009, 15.509)
WORLD = [-180.0, -85.0, 180.0, 85.0]


def dem(path, box=AREA, step=3.0, unit=None):
    n = 60
    res = (box[2] - box[0]) / n
    rows, cols = np.mgrid[0:n, 0:n]
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=n,
        width=n,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_origin(box[0], box[3], res, res),
    ) as ds:
        ds.write((1200 + rows * step + cols).astype("float32"), 1)
        ds.units = (unit,)
    return str(path)


@pytest.fixture
def registry(monkeypatch, tmp_path):
    async def allowed(*_args, **_kwargs):
        return None

    monkeypatch.setattr(tt, "require_field_tenant", allowed)
    monkeypatch.setattr(fields, "_require_field_tenant", allowed)
    monkeypatch.delenv("FIELD_DEM_PATH", raising=False)
    token = main._REQ_TENANT.set("t-terrain")
    config = tmp_path / "terrain_sources.yml"
    monkeypatch.setenv("TERRAIN_SOURCES_CONFIG", str(config))

    def write(*sources):
        config.write_text(yaml.safe_dump({"sources": list(sources)}), encoding="utf-8")

    write(glo30(None, provisioned=False))
    yield write
    main._REQ_TENANT.reset(token)


def glo30(uri, **over):
    return {
        "id": "copernicus-glo30",
        "native_resolution_m": 30,
        "coverage_type": "global",
        "priority": 100,
        "status": "active",
        "provisioned": True,
        "uri": uri,
    } | over


def fine(uri, box=AREA, **over):
    return glo30(uri) | {
        "id": "supplied-5m",
        "native_resolution_m": 5,
        "coverage_type": "selected_areas",
        "coverage_bbox": box,
        "priority": 300,
        "status": "validated",
        **over,
    }


def opaque(response):
    alpha = np.array(Image.open(BytesIO(response.body)).convert("RGBA"))[..., 3]
    return int((alpha > 0).sum())


def answers(zoom=15, at=CENTRE):
    """What each route says of the same place."""
    x, y = tile_render._lonlat_to_tile(*at, zoom)
    box = ",".join(str(v) for v in AREA)
    return {
        "status": asyncio.run(tt.terrain_status())["dem_configured"],
        "tilejson": asyncio.run(tt.terrain_tilejson())["available"],
        "hillshade": opaque(asyncio.run(tt.hillshade_tile(zoom, x, y))) > 0,
        "slope": opaque(asyncio.run(tt.slope_tile(zoom, x, y))) > 0,
        "contours": asyncio.run(tt.field_contours("f", bbox=box))["computed"],
        "field": asyncio.run(fields.field_terrain("f", bbox=box))["computed"],
    }


def all_are(value):
    return dict.fromkeys(("status", "tilejson", "hillshade", "slope", "contours", "field"), value)


def test_no_source_is_said_everywhere(registry):
    assert answers() == all_are(False)
    assert asyncio.run(tt.terrain_status())["reason"] == "no_provisioned_terrain_source"


def test_a_source_of_the_registry_alone_serves_every_layer(registry, tmp_path):
    registry(glo30(dem(tmp_path / "a.tif")))
    assert answers() == all_are(True)
    assert asyncio.run(tt.terrain_tilejson())["bounds"] == WORLD


def test_the_environment_file_still_serves_every_layer(registry, tmp_path, monkeypatch):
    monkeypatch.setenv("FIELD_DEM_PATH", dem(tmp_path / "a.tif"))
    assert answers() == all_are(True)


@pytest.mark.parametrize(
    "broken",
    [
        {"uri": "/nowhere/a.tif"},
        {"status": "supported_not_provisioned"},
        # The shipped form of a finer source: it does not say yet which area it holds.
        {"coverage_type": "selected_areas", "coverage_bbox": None},
        {"coverage_type": "selected_areas", "coverage_bbox": [45.0, 15.5]},
        {"coverage_type": "selected_areas", "coverage_bbox": [46.0, 15.5, 45.0, 15.6]},
        {"coverage_type": "selected_areas", "coverage_bbox": ["west", 15.5, 46.0, 15.6]},
    ],
)
def test_a_source_that_cannot_be_opened_is_not_called_configured(registry, tmp_path, broken):
    registry(glo30(dem(tmp_path / "a.tif")) | broken)
    assert answers() == all_are(False)
    assert asyncio.run(tt.terrain_status())["reason"] == "terrain_source_not_servable"


def test_a_file_that_is_no_elevation_image_is_not_called_configured(registry, tmp_path):
    broken = tmp_path / "a.tif"
    broken.write_bytes(b"not an image")
    registry(glo30(str(broken)))
    assert answers() == all_are(False)
    # Supplied again under the same name, it is asked about anew.
    dem(broken)
    assert answers() == all_are(True)


def test_an_image_that_says_no_place_is_not_called_configured(registry, tmp_path):
    nowhere = tmp_path / "a.tif"
    with rasterio.open(
        nowhere, "w", driver="GTiff", height=8, width=8, count=1, dtype="float32"
    ) as ds:
        ds.write(np.ones((8, 8), "float32"), 1)
    registry(glo30(str(nowhere)))
    assert answers() == all_are(False)


def test_a_model_not_in_metres_is_not_called_configured(registry, tmp_path):
    """Every layer refuses it, so neither status nor TileJSON may promise one."""
    registry(glo30(dem(tmp_path / "a.tif", unit="ft")))
    assert answers() == all_are(False)
    status, box = asyncio.run(tt.terrain_status()), ",".join(str(v) for v in AREA)
    assert status["reason"] == "terrain_source_not_servable"
    told = (
        status,
        asyncio.run(tt.terrain_tilejson()),
        asyncio.run(tt.field_contours("f", bbox=box)),
        asyncio.run(fields.field_terrain("f", bbox=box)),
    )
    assert all("ليست المتر" in answer["user_message"] for answer in told), told
    assert {a["source"] for a in told[2:]} == {"dem-vertical-unit-unsupported"}
    registry(glo30(dem(tmp_path / "b.tif", unit="m")), fine(dem(tmp_path / "c.tif", unit="ft")))
    assert answers() == all_are(True)
    # Nobody is told of the refused one where another serves, nor of one that is not supplied.
    assert asyncio.run(tt.terrain_status())["user_message"] is None
    elsewhere = ",".join(str(v + 1) for v in AREA)
    registry(fine(dem(tmp_path / "b.tif", unit="m")), glo30(dem(tmp_path / "c.tif", unit="ft")))
    beside = asyncio.run(tt.field_contours("f", bbox=elsewhere))
    assert beside["source"] == "field-outside-dem"
    registry(glo30(dem(tmp_path / "c.tif", unit="ft"), provisioned=False))
    assert "ليست المتر" not in asyncio.run(tt.terrain_status())["user_message"]


def test_a_unit_corrected_in_the_side_file_is_read_at_once(registry, tmp_path):
    path = dem(tmp_path / "a.tif", unit="ft")
    registry(glo30(path))
    assert answers() == all_are(False)
    with open(f"{path}.aux.xml", "w", encoding="utf-8") as side:
        side.write(
            '<PAMDataset><PAMRasterBand band="1"><UnitType>m</UnitType></PAMRasterBand></PAMDataset>'
        )
    assert answers() == all_are(True)


def test_a_moment_without_file_handles_does_not_end_terrain(registry, tmp_path, monkeypatch):
    registry(glo30(dem(tmp_path / "a.tif")))
    opened = rasterio.open

    def refused(*_args, **_kwargs):
        raise rasterio.errors.RasterioIOError("Too many open files")

    monkeypatch.setattr(rasterio, "open", refused)
    assert answers() == all_are(False)
    monkeypatch.setattr(rasterio, "open", opened)
    assert answers() == all_are(True)


def test_a_file_changed_in_place_is_asked_about_again(registry, tmp_path):
    path = tmp_path / "a.tif"
    registry(glo30(dem(path)))
    assert answers() == all_are(True)
    size, stamp = path.stat().st_size, path.stat().st_mtime_ns
    path.write_bytes(b"\0" * size)
    os.utime(path, ns=(stamp + 10**9, stamp + 10**9))
    assert answers() == all_are(False)


def test_an_image_whose_state_cannot_be_read_is_refused(registry, tmp_path):
    """GDAL opens it, but nothing would say when it has changed or gone."""
    path = dem(tmp_path / "a.tif")
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as box:
        box.write(path, "a.tif")
    inside = f"/vsizip/{tmp_path}/a.zip/a.tif"
    with rasterio.open(inside) as ds:
        assert ds.count == 1
    registry(glo30(inside))
    assert answers() == all_are(False)
    registry(glo30(path))
    assert answers() == all_are(True)
    os.remove(path)
    assert answers() == all_are(False)


def test_a_tile_asks_for_the_sources_once(registry, tmp_path, monkeypatch):
    registry(glo30(dem(tmp_path / "a.tif")))
    asked, servable = [], tsr.servable_sources
    monkeypatch.setattr(tsr, "servable_sources", lambda *a: asked.append(a) or servable(*a))
    x, y = tile_render._lonlat_to_tile(*CENTRE, 15)
    assert tt._tile_dem(15, x, y) is not None
    assert len(asked) == 1
    # Nor again where no source holds the whole tile.
    asked.clear()
    registry(fine(dem(tmp_path / "b.tif")))
    x, y = tile_render._lonlat_to_tile(*CENTRE, 12)
    assert tt._tile_dem(12, x, y) is not None
    assert len(asked) == 1


def test_a_missing_registry_is_named_as_such(registry, tmp_path, monkeypatch):
    monkeypatch.setenv("TERRAIN_SOURCES_CONFIG", str(tmp_path / "absent.yml"))
    assert asyncio.run(tt.terrain_status())["reason"] == "terrain_source_registry_missing"


def test_an_empty_tile_is_not_kept(registry, tmp_path):
    x, y = tile_render._lonlat_to_tile(*CENTRE, 15)
    for route in (tt.hillshade_tile, tt.slope_tile):
        registry(glo30(None, provisioned=False))
        assert asyncio.run(route(15, x, y)).headers["cache-control"] == "no-store"
        registry(glo30(dem(tmp_path / "a.tif")))
        kept = asyncio.run(route(15, x, y)).headers["cache-control"]
        assert kept == "private, max-age=3600"  # an hour: a refused source is not drawn for a day
        nobody = main._REQ_TENANT.set(None)
        assert asyncio.run(route(15, x, y)).headers["cache-control"] == "no-store"
        main._REQ_TENANT.reset(nobody)


def test_a_missing_fine_file_leaves_the_baseline_in_service(registry, tmp_path):
    registry(glo30(dem(tmp_path / "a.tif")), fine("/nowhere/5m.tif"))
    assert answers() == all_are(True)


def test_the_finer_source_is_used_where_it_covers(registry, tmp_path):
    coarse, sharp = dem(tmp_path / "a.tif"), dem(tmp_path / "b.tif", step=30.0)
    registry(glo30(coarse), fine(sharp))
    x, y = tile_render._lonlat_to_tile(*CENTRE, 17)
    assert tt._tile_dem(17, x, y) == sharp
    # A tile the fine source holds only in part is drawn from the one that holds all of it.
    x, y = tile_render._lonlat_to_tile(*CENTRE, 9)
    assert tt._tile_dem(9, x, y) == coarse
    assert tt._dem_for([44.0, 15.0, 44.1, 15.1]) == coarse
    # The contours of a field come from the same one: its rows rise ten times as fast.
    heights = {
        f["properties"]["elevation_m"]
        for f in asyncio.run(tt.field_contours("f", bbox=",".join(map(str, AREA))))["features"]
    }
    assert max(heights) > 2000


def test_an_area_written_as_text_is_drawn_like_one_in_numbers(registry, tmp_path):
    registry(fine(dem(tmp_path / "b.tif"), coverage_bbox=[str(edge) for edge in AREA]))
    assert answers() == answers(zoom=12) == all_are(True)


def test_of_two_that_hold_a_part_the_preferred_one_is_drawn(registry, tmp_path):
    plain, sharp, first = (dem(tmp_path / f"{n}.tif") for n in "abc")
    x, y = tile_render._lonlat_to_tile(*CENTRE, 12)
    ten = fine(plain, id="ten", native_resolution_m=10)
    registry(ten, fine(sharp))
    assert tt._tile_dem(12, x, y) == sharp  # equal priority: the finer
    registry(ten, fine(sharp), fine(first, id="first", native_resolution_m=20, priority=400))
    assert tt._tile_dem(12, x, y) == first


@pytest.mark.parametrize("away", [3.0, -3.0], ids=["north", "south"])
def test_a_preferred_model_of_the_same_longitudes_elsewhere_is_not_read(registry, tmp_path, away):
    west, south, east, north = AREA
    far = [west, south + away, east, north + away]
    here = dem(tmp_path / "here.tif")
    registry(
        fine(dem(tmp_path / "far.tif", far), far, id="far", priority=400),
        fine(here, id="here"),
    )
    assert tt._tile_dem(12, *tile_render._lonlat_to_tile(*CENTRE, 12)) == here
    assert answers() == answers(zoom=12) == all_are(True)


def test_a_source_of_one_area_alone_states_its_extent(registry, tmp_path):
    registry(fine(dem(tmp_path / "b.tif")))
    assert asyncio.run(tt.terrain_tilejson())["bounds"] == AREA
    # Zoomed out no tile lies inside the area: the part that is known is drawn.
    assert answers(zoom=12) == all_are(True)
    elsewhere = answers(at=(44.0, 15.0))
    outside = asyncio.run(tt.field_contours("f", bbox="44.0,15.0,44.1,15.1"))
    assert (outside["computed"], outside["reason"]) == (False, "field-outside-dem-coverage")
    # The statistics of that field say the same, and neither says that no source was supplied.
    stats = asyncio.run(fields.field_terrain("f", bbox="44.0,15.0,44.1,15.1"))
    assert (stats["computed"], stats["reason"]) == (False, "field-outside-dem-coverage")
    assert outside["source"] == stats["source"] == "field-outside-dem"
    # A field whose place is not known is not said to be outside.
    for unknown in (None, "44.0,15.0"):
        nowhere = asyncio.run(tt.field_contours("f", bbox=unknown))
        assert nowhere["computed"] is False
        assert nowhere.get("reason") != "field-outside-dem-coverage"
    # With nothing served at all, no field is outside of it.
    registry(glo30(None, provisioned=False))
    none = asyncio.run(fields.field_terrain("f", bbox="44.0,15.0,44.1,15.1"))
    assert (none["computed"], none["source"]) == (False, "dem-not-configured")
    # Beside another area, each tile is drawn from the source that reaches it.
    away = [47.0, 16.0, 47.018, 16.018]
    other = dem(tmp_path / "c.tif", box=away)
    registry(
        fine(dem(tmp_path / "b.tif")), fine(other, box=away, id="supplied-other", priority=200)
    )
    assert tt._tile_dem(12, *tile_render._lonlat_to_tile(47.009, 16.009, 12)) == other
    assert (elsewhere["hillshade"], elsewhere["slope"]) == (False, False)
