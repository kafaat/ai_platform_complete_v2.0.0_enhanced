"""Field denominator proof on exact affine cells; bounding boxes are not field geometry."""

from types import SimpleNamespace

import numpy as np
import pytest
import rasterio
from raster_field_coverage import for_published_asset, measure_field_coverage
from rasterio.transform import from_origin

pytestmark = pytest.mark.unit


def polygon(ring, *holes):
    return {"type": "Polygon", "coordinates": [ring, *holes]}


def rectangle(xmin, ymin, xmax, ymax):
    return [(xmin, ymin), (xmax, ymin), (xmax, ymax), (xmin, ymax), (xmin, ymin)]


def raster(path, data, **profile):
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=data.shape[1],
        width=data.shape[2],
        count=data.shape[0],
        dtype=data.dtype,
        crs="EPSG:4326",
        transform=from_origin(0, 4, 1, 1),
        **profile,
    ) as src:
        src.write(data)
    return path


def test_partial_cog_hole_and_valid_zero(tmp_path):
    arr = np.zeros((1, 4, 4), dtype="float32")
    arr[0, 0, 0] = -9999
    arr[0, 2, 3] = np.nan
    path = raster(tmp_path / "coverage.tif", arr, nodata=-9999)
    # The last column belongs to the field but lies beyond the COG.
    geo = polygon(rectangle(0, 0, 5, 4), rectangle(1, 1, 2, 2))
    assert measure_field_coverage(path, geo, 3) == dict(
        denominator="field_pixel_centres",
        geometry_revision=3,
        field_pixels=19,
        valid_pixels=13,
        valid_pixel_ratio=13 / 19,
    )


def test_a_radar_pixel_is_valid_only_where_both_bands_are(tmp_path):
    """The two bands of a radar image were not counted, so none could ever be approved."""
    arr = np.full((2, 4, 4), 0.1, dtype="float32")
    field = polygon(rectangle(0, 0, 4, 4))
    whole = measure_field_coverage(raster(tmp_path / "whole.tif", arr, nodata=-9999), field, 1)
    assert whole["valid_pixel_ratio"] == 1.0
    arr[0, 0, 0], arr[1, 1, 1], arr[1, 0, 0] = -9999, np.nan, np.nan
    gaps = measure_field_coverage(raster(tmp_path / "gaps.tif", arr, nodata=-9999), field, 1)
    assert (gaps["valid_pixels"], gaps["field_pixels"]) == (14, 16)


def test_alpha_and_multipolygon(tmp_path):
    arr = np.full((4, 4, 4), 255, dtype="uint8")
    arr[3, 0, 0] = 0
    path = raster(tmp_path / "rgba.tif", arr)
    geo = {
        "type": "MultiPolygon",
        "coordinates": [
            [rectangle(0, 2, 2, 4)],
            [rectangle(3, 0, 4, 1)],
        ],
    }
    result = measure_field_coverage(path, geo, 1)
    assert (result["valid_pixels"], result["field_pixels"]) == (4, 5)


def test_missing_revision_subpixel_or_oversized_area_returns_unknown(tmp_path, monkeypatch):
    import raster_settings

    path = raster(tmp_path / "ndvi.tif", np.ones((1, 4, 4), dtype="float32"))
    assert measure_field_coverage(path, polygon(rectangle(0, 0, 1, 1)), None) is None
    assert measure_field_coverage(path, polygon(rectangle(0, 0, 0.1, 0.1)), 1) is None
    monkeypatch.setattr(raster_settings, "RASTER_MAX_READ_BAND_PIXELS", 10)
    assert measure_field_coverage(path, polygon(rectangle(0, 0, 4, 4)), 1) is None


@pytest.mark.asyncio
async def test_only_saved_boundary_can_supply_field_denominator(tmp_path, monkeypatch):
    import db_persist

    path = raster(tmp_path / "generic.tif", np.ones((1, 4, 4), dtype="float32"))
    req = SimpleNamespace(
        tenant_id="tenant",
        field_id="field",
        geometry_revision=None,
        clip_polygon_geojson=polygon(rectangle(0, 0, 1, 1)),
    )
    saved = {"geometry": polygon(rectangle(0, 0, 3, 3)), "revision": 2}

    async def snapshot(field, tenant):
        assert (field, tenant) == ("field", "tenant")
        return saved

    monkeypatch.setattr(db_persist, "fetch_field_geometry_with_revision", snapshot)
    stats = {"cog": {"path": path}}
    meta = {"spatial_sampling": {"output_pixel_size_m": [10, 10]}}
    result = await for_published_asset(req, stats, meta)
    assert result["field_pixels"] == 9
    req.geometry_revision = 1
    assert await for_published_asset(req, stats, meta) is None
    saved.clear()
    assert await for_published_asset(req, stats, meta) is None


def test_a_corner_on_a_pixel_centre_counts_as_on_the_image_itself(tmp_path):
    """The field window starts elsewhere than the image, and rounding then moved such cells."""
    from raster_field_coverage import align_scenes_to_field_grid
    from rasterio.features import geometry_mask

    path, west, north, size = tmp_path / "grid.tif", 44.2, 15.4, 1e-4
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=40,
        width=40,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_origin(west, north, size, size),
    ) as src:
        src.write(np.ones((1, 40, 40), dtype="float32"))
    rng, windowed = np.random.default_rng(5), 0
    for _ in range(40):
        corners = [
            (west + (a + 0.5) * size, north - (b + 0.5) * size)
            for a, b in rng.integers(4, 34, (4, 2))
        ]
        field = polygon([*corners, corners[0]])
        with rasterio.open(path) as src:
            own = int(geometry_mask([field], src.shape, src.transform, invert=True).sum())
        if not own:
            continue
        assert measure_field_coverage(path, field, 1)["field_pixels"] == own
        scene = {"datetime": "2026-01-01", "scene_id": "s", "path": path, "geometry_revision": 1}
        aligned = align_scenes_to_field_grid([scene], field, 1)
        assert int(aligned["field_mask"].sum()) == own
        windowed += 1
    assert windowed > 30


@pytest.mark.parametrize("limit", [16777216, 1], ids=["own-grid", "image-over-the-limit"])
def test_a_field_reaching_past_the_upper_left_of_the_image(tmp_path, monkeypatch, limit):
    """The image's own cells land where the image lies in the field's window, not at its corner."""
    import raster_field_coverage as coverage
    from rasterio.features import geometry_mask

    monkeypatch.setattr(coverage, "MAX_NATIVE_PIXELS", limit)
    path, west, north, size = tmp_path / "part.tif", 44.2, 15.4, 1e-4
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=20,
        width=20,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_origin(west, north, size, size),
    ) as src:
        src.write(np.ones((1, 20, 20), dtype="float32"))
    at = [(-7.3, -5.2), (12.4, 3.1), (9.2, 14.6), (-3.1, 11.7)]
    corners = [(west + a * size, north - b * size) for a, b in at]
    field = polygon([*corners, corners[0]])
    with rasterio.open(path) as src:
        on_image = geometry_mask([field], src.shape, src.transform, invert=True)
        assert (coverage._native_cells(src, field) is None) == (limit == 1)
    measured = measure_field_coverage(path, field, 1)
    assert measured["valid_pixels"] == int(on_image.sum()) > 0
    assert measured["field_pixels"] > measured["valid_pixels"]
    scene = {"datetime": "2026-01-01", "scene_id": "s", "path": path, "geometry_revision": 1}
    aligned = coverage.align_scenes_to_field_grid([scene], field, 1)
    assert int(aligned["field_mask"].sum()) == measured["field_pixels"]
