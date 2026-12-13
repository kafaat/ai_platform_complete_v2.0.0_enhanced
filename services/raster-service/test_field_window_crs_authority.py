"""Real GeoTIFF readback: an unverified CRS must never yield field pixels."""

import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.warp import transform_bounds
from tile_render import read_field_window

BBOX = (45.0, 15.0, 45.01, 15.01)


def _write(path, crs, extent):
    left, bottom, right, top = extent
    transform = from_origin(left, top, (right - left) / 20, (top - bottom) / 20)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=20,
        height=20,
        count=1,
        dtype="float32",
        crs=crs,
        transform=transform,
    ) as dst:
        dst.write(np.full((20, 20), 123, dtype=np.float32), 1)


def test_missing_crs_cannot_supply_field_pixels(tmp_path):
    path = tmp_path / "unknown.tif"
    _write(path, None, BBOX)
    with rasterio.open(path) as src:
        assert src.crs is None
        assert read_field_window(src, BBOX) is None


def test_failed_reprojection_never_reuses_lonlat_as_metres(tmp_path, monkeypatch):
    path = tmp_path / "misleading_projected.tif"
    # Deliberately overlapping numerical bounds, but in projected metres.
    _write(path, "EPSG:3857", BBOX)

    def fail(*args, **kwargs):
        raise rasterio.errors.CRSError("synthetic transform failure")

    monkeypatch.setattr("rasterio.warp.transform_bounds", fail)
    with rasterio.open(path) as src:
        assert read_field_window(src, BBOX) is None


def test_geographic_crs_still_reads(tmp_path):
    path = tmp_path / "valid_geographic.tif"
    _write(path, "EPSG:4326", BBOX)
    with rasterio.open(path) as src:
        pixels, _, _ = read_field_window(src, BBOX)
        assert pixels.shape == (20, 20)
        assert np.all(pixels == 123)


def test_projected_crs_still_reads(tmp_path):
    path = tmp_path / "valid_utm.tif"
    extent = transform_bounds("EPSG:4326", "EPSG:32638", *BBOX)
    _write(path, "EPSG:32638", extent)
    with rasterio.open(path) as src:
        pixels, _, _ = read_field_window(src, BBOX)
        assert pixels.shape == (20, 20)
        assert np.all(pixels == 123)
