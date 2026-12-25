"""GDAL can return a grid that needs no second spatial reduction."""

import numpy as np
import pytest
from indicator_grid import _block_mean_downsample


@pytest.mark.parametrize("dtype", ["float32", "float64", "int32"])
def test_single_sample_blocks_preserve_values_and_do_not_mutate_source(dtype):
    a = np.array([[0, -1, 1], [1, 2, 3]], dtype=dtype)
    if a.dtype.kind == "f":
        a[1] = [np.nan, np.inf, -np.inf]
    original = a.copy()
    expected = np.where(np.isfinite(a), a, np.nan).astype("float64")
    result, rows, cols = _block_mean_downsample(a, 16)
    assert (rows, cols) == (2, 3) and result.dtype == np.float64
    np.testing.assert_equal(result, expected)
    assert not np.shares_memory(result, a)
    np.testing.assert_equal(a, original)


def test_single_axis_still_requires_downsampling():
    a = np.array([[0.1, 0.3, np.nan, 0.5]])
    result, rows, cols = _block_mean_downsample(a, 2)
    assert (rows, cols) == (1, 2)
    np.testing.assert_allclose(result, [[0.2, 0.5]])
