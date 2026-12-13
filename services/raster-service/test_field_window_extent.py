"""Real GeoTIFF: clipped read and polygon mask must use the same pixel coordinates."""

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from tile_render import read_field_window


@pytest.mark.parametrize("max_dim", [2048, 4])
def test_partial_coverage_uses_actual_window_transform(tmp_path, max_dim):
    path = tmp_path / "partial.tif"
    pixels = np.tile(np.arange(10, dtype=np.float32), (10, 1))
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=10,
        height=10,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_origin(0, 10, 1, 1),
    ) as dst:
        dst.write(pixels, 1)
    polygon = [[2, 0], [4, 0], [4, 10], [2, 10], [2, 0]]
    with rasterio.open(path) as src:
        actual, sx, sy = read_field_window(
            src, (-2, 0, 8, 10), max_dim=max_dim, poly_lonlat=polygon
        )
        expected, ex, ey = read_field_window(
            src, (0, 0, 8, 10), max_dim=max_dim, poly_lonlat=polygon
        )
    np.testing.assert_array_equal(actual, expected)
    assert (sx, sy) == (ex, ey)
    assert np.isfinite(actual).any()
    if max_dim == 2048:
        assert set(actual[np.isfinite(actual)]) == {2.0, 3.0}


def test_disjoint_window_returns_no_data(tmp_path):
    path = tmp_path / "disjoint.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=2,
        height=2,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_origin(0, 2, 1, 1),
    ) as dst:
        dst.write(np.ones((2, 2), dtype=np.float32), 1)
    with rasterio.open(path) as src:
        assert read_field_window(src, (3, 0, 4, 2)) is None
