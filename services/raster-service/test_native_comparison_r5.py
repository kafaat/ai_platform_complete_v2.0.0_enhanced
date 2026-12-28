"""Regression cases for native intersection, on real GeoTIFFs that GDAL holds."""

import numpy as np
import pytest
import rasterio as rio

pytestmark = pytest.mark.unit


def _compare(a, b, shape=(8, 8)):
    from raster_field_coverage import common_pixel_grids

    with rio.io.MemoryFile() as x, rio.io.MemoryFile() as y:
        for mem, data in ((x, a), (y, b)):
            h, w = data.shape
            with mem.open(
                driver="GTiff",
                width=w,
                height=h,
                count=1,
                dtype="float32",
                nodata=-9999,
                transform=rio.transform.from_bounds(0, 0, 1, 1, w, h),
            ) as ds:
                ds.write(data.astype("float32"), 1)
        return common_pixel_grids(x.name, y.name, *shape, bounds=(-1, 1))


@pytest.mark.parametrize("width", [1024, 2048])
@pytest.mark.parametrize("pair", [(0.8, 0.2), (0.2, 0.8), (0.6, 0.6), (-9999, 0.5), (0.5, -9999)])
def test_sampling_phase_has_no_effect(width, pair):
    a = np.full((64, width), 0.5)
    b = np.tile(pair, (64, width // 2))
    x, y = _compare(a, b)
    assert x == [[0.5] * 8] * 8
    assert y == [[0.6 if pair[0] == 0.6 else 0.5] * 8] * 8


@pytest.mark.parametrize("width", [960, 5120])
def test_below_half_is_rejected(width):
    a = np.full((64, width), 0.5)
    b = a.copy()
    a[:, np.isin(np.arange(width) % 10, [0, 1, 3])] = -9999
    b[:, np.isin(np.arange(width) % 10, [4, 5, 6])] = -9999
    assert _compare(a, b) == ([[None] * 8] * 8,) * 2


def test_partial_boundary_pixel_and_unequal_grids():
    a = np.array([[0, 1, 0]])
    b = np.array([[0.5, 0.6]])
    assert _compare(a, b, (1, 2)) == ([[0.3333, 0.3333]], [[0.5, 0.6]])


def test_a_pixel_the_files_own_mask_hides_is_no_measurement(tmp_path):
    from raster_field_coverage import common_pixel_grids

    paths = [str(tmp_path / name) for name in ("a.tif", "b.tif")]
    shape = {"driver": "GTiff", "width": 4, "height": 1, "count": 1, "dtype": "float32"}
    for path, row in zip(paths, ([0.9, 0.5, 0.5, 0.5], [0.4] * 4), strict=True):
        with rio.Env(GDAL_TIFF_INTERNAL_MASK=True), rio.open(path, "w", **shape) as out:
            out.write(np.array([row], dtype="float32"), 1)
            if row[0] == 0.9:
                out.write_mask(np.array([[0, 255, 255, 255]], dtype="uint8"))
    assert common_pixel_grids(*paths, 1, 1) == ([[0.5]], [[0.4]])


def test_half_of_a_cell_is_half_also_where_its_area_is_rounded(monkeypatch):
    """Two images of about 12 000 pixels a side and of unlike sizes: areas above 2**53."""
    import raster_field_coverage as cover

    huge = 2.0**54
    monkeypatch.setattr(
        cover,
        "_axis_tiles",
        lambda first, second, cells: iter(
            [(np.array([0, 1]), np.array([0, 1]), np.array([0, 0]), np.array([1.0, 1 + 1e-13]))]
            if first == 2
            else [(np.array([0]), np.array([0]), np.array([0]), np.array([huge]))]
        ),
    )
    hidden = np.array([[0.5, -9999.0]])
    assert _compare(hidden, np.array([[0.5, 0.5]]), (1, 1)) == ([[0.5]], [[0.5]])
