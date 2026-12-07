"""COG admission must distinguish real TIFF tiles from strips of equal width."""

import cog_writer
import numpy as np
import pytest
import rasterio
from rasterio.enums import Resampling
from rasterio.shutil import copy as rio_copy
from rasterio.transform import from_origin
from test_cog_writer_cog_layout import _read_ifds

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("height", [256, 512, 768])
@pytest.mark.parametrize("bigtiff", ["YES", "NO"])
@pytest.mark.parametrize("tiled", [True, False])
def test_full_width_tiles_and_strips_are_distinct(tmp_path, height, bigtiff, tiled):
    path = str(tmp_path / "final.tif")
    src = str(tmp_path / "source.tif")
    options = dict(tiled=tiled, blockysize=512 if tiled else 32, BIGTIFF=bigtiff)
    if tiled:
        options["blockxsize"] = 512
    data = np.arange(height * 512, dtype="float32").reshape(height, 512)
    with rasterio.open(
        src,
        "w",
        driver="GTiff",
        width=512,
        height=height,
        count=1,
        dtype="float32",
        crs="EPSG:32638",
        transform=from_origin(417000, 1551000, 10, 10),
        **options,
    ) as ds:
        ds.write(data, 1)
        ds.build_overviews([2, 4], Resampling.nearest)
    rio_copy(src, path, driver="GTiff", copy_src_overviews=True, **options)
    # Independent byte-level witness: first IFD has TileOffsets only in the tiled cases.
    _, ifds = _read_ifds(path)
    assert bool(ifds[0]["tile_offsets"]) is tiled
    result = cog_writer.validate_cog(path)
    assert result["tiled"] is tiled
    assert result["valid"] is tiled, result
