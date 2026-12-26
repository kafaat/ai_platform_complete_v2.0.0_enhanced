"""Every terrain answer rests on the same source: the registry's, not ``FIELD_DEM_PATH`` alone.

With a source switched on in the registry only, ``/v1/terrain/status`` said "configured" while the
TileJSON, the tiles and the contours looked at ``FIELD_DEM_PATH`` and stayed empty.
"""

from __future__ import annotations

import asyncio
from io import BytesIO

import main
import numpy as np
import pytest
import rasterio
import routers.fields as fields
import routers.terrain_tiles as tt
import tile_render
import yaml
from PIL import Image
from rasterio.transform import from_origin

AREA = [45.0, 15.5, 45.018, 15.518]
CENTRE = (45.009, 15.509)
WORLD = [-180.0, -85.0, 180.0, 85.0]


def dem(path, box=AREA, step=3.0):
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
    "broken", [{"uri": "/nowhere/a.tif"}, {"status": "supported_not_provisioned"}]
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


def test_an_empty_tile_is_not_kept(registry, tmp_path):
    x, y = tile_render._lonlat_to_tile(*CENTRE, 15)
    for route in (tt.hillshade_tile, tt.slope_tile):
        registry(glo30(None, provisioned=False))
        assert asyncio.run(route(15, x, y)).headers["cache-control"] == "no-store"
        registry(glo30(dem(tmp_path / "a.tif")))
        kept = asyncio.run(route(15, x, y)).headers["cache-control"]
        assert kept.startswith("private") and "max-age" in kept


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


def test_a_source_of_one_area_alone_states_its_extent(registry, tmp_path):
    registry(fine(dem(tmp_path / "b.tif")))
    assert asyncio.run(tt.terrain_tilejson())["bounds"] == AREA
    # Zoomed out no tile lies inside the area: the part that is known is drawn.
    assert answers(zoom=12) == all_are(True)
    elsewhere = answers(at=(44.0, 15.0))
    # Beside another area, each tile is drawn from the source that reaches it.
    away = [47.0, 16.0, 47.018, 16.018]
    other = dem(tmp_path / "c.tif", box=away)
    registry(
        fine(dem(tmp_path / "b.tif")), fine(other, box=away, id="supplied-other", priority=200)
    )
    assert tt._tile_dem(12, *tile_render._lonlat_to_tile(47.009, 16.009, 12)) == other
    assert (elsewhere["hillshade"], elsewhere["slope"]) == (False, False)
