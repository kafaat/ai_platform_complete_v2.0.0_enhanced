"""Every statistics path covers the clip polygon, not its bounding box or one feature.

Measured defects at 435be0f6 (raster 1 inside a polygon, 100 outside):
* the generic precomputed path (``precomputed_index=True`` on ``/v1/process``) never
  applied ``clip_polygon_geojson``: mean 86.7 over all 1600 pixels instead of 1;
* a FeatureCollection clip used only ``features[0]``: the second part of the field was
  dropped (optical path, truecolor path and the CDSE request geometry);
* ``tile_render.mask_array_by_polygon`` returned the unmasked array on any exception.
"""

from __future__ import annotations

import numpy as np
import pytest
import raster_processing_runtime
import rasterio
from raster_api_models import BandMapping, ProcessRequest
from rasterio.features import geometry_mask
from rasterio.transform import from_origin
from rasterio.warp import transform_geom
from shapely.geometry import Polygon, mapping

pytestmark = pytest.mark.unit

CRS = "EPSG:32638"
T = from_origin(400000, 1770000, 10, 10)
N = 40


def _w(col, row):
    return T * (col, row)


# Non-rectangular L with a hole, and a disjoint triangle.
L_SHAPE = Polygon(
    [_w(2, 2), _w(20, 2), _w(20, 10), _w(10, 10), _w(10, 20), _w(2, 20)],
    [[_w(4, 4), _w(7, 4), _w(7, 7), _w(4, 7)]],
)
TRIANGLE = Polygon([_w(28, 28), _w(36, 28), _w(32, 36)])


def _to4326(geom):
    return transform_geom(CRS, "EPSG:4326", mapping(geom))


def _inside(geom):
    return geometry_mask([mapping(geom)], (N, N), T, invert=True)


def _write(path, arr):
    """``arr`` is (bands, N, N)."""
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        count=arr.shape[0],
        height=N,
        width=N,
        dtype="float32",
        crs=CRS,
        transform=T,
        nodata=-9999,
    ) as ds:
        ds.write(arr.astype("float32"))
    return path


def _precomputed(tmp_path, clip):
    inside = _inside(L_SHAPE)
    path = _write(tmp_path / "pre.tif", np.where(inside, 1.0, 100.0)[None])
    req = ProcessRequest(
        tenant_id="t",
        raster_url=path.as_uri(),
        indicator="ndvi",
        source_format="custom",
        bands=BandMapping(),
        apply_cloud_mask=False,
        precomputed_index=True,
        clip_polygon_geojson=clip,
    )
    stats, *_ = raster_processing_runtime.process_precomputed_pixels(
        req, "x", upload_dir=str(tmp_path)
    )
    return stats, int(inside.sum())


def test_precomputed_path_applies_the_clip_polygon(tmp_path):
    stats, inside = _precomputed(tmp_path, _to4326(L_SHAPE))
    assert stats["mean"] == pytest.approx(1.0)
    assert abs(stats["valid_pixels"] - inside) <= 2
    # The field, not the raster, is the denominator of coverage.
    assert stats["pixel_qa"]["valid_pixel_ratio"] == pytest.approx(1.0, abs=0.02)


def test_precomputed_path_without_clip_is_unchanged(tmp_path):
    stats, _inside_count = _precomputed(tmp_path, None)
    assert stats["valid_pixels"] == N * N
    assert stats["mean"] > 50


def _ndvi_scene(tmp_path):
    """NDVI 0.5 in the L, 0.9 in the triangle, 0 elsewhere."""
    red = np.full((N, N), 0.1, "float32")
    nir = np.where(
        _inside(L_SHAPE), 0.1 * 1.5 / 0.5, np.where(_inside(TRIANGLE), 0.1 * 1.9 / 0.1, 0.1)
    )
    return _write(tmp_path / "fc.tif", np.stack([red, nir]).astype("float32"))


def _fc(*geoms):
    return {
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "geometry": _to4326(g), "properties": {}} for g in geoms],
    }


def test_feature_collection_clip_is_the_union_of_all_features(tmp_path):
    path = _ndvi_scene(tmp_path)
    req = ProcessRequest(
        tenant_id="t",
        raster_url=path.as_uri(),
        indicator="ndvi",
        source_format="custom",
        bands=BandMapping(red=1, nir=2),
        apply_cloud_mask=False,
        clip_polygon_geojson=_fc(L_SHAPE, TRIANGLE),
    )
    stats, *_ = raster_processing_runtime.process_pixels(req, "x", upload_dir=str(tmp_path))
    n_l, n_t = int(_inside(L_SHAPE).sum()), int(_inside(TRIANGLE).sum())
    assert abs(stats["valid_pixels"] - (n_l + n_t)) <= 3
    assert stats["mean"] == pytest.approx((0.5 * n_l + 0.9 * n_t) / (n_l + n_t), abs=0.01)


def test_single_feature_collection_is_unchanged(tmp_path):
    path = _ndvi_scene(tmp_path)
    req = ProcessRequest(
        tenant_id="t",
        raster_url=path.as_uri(),
        indicator="ndvi",
        source_format="custom",
        bands=BandMapping(red=1, nir=2),
        apply_cloud_mask=False,
        clip_polygon_geojson=_fc(L_SHAPE),
    )
    stats, *_ = raster_processing_runtime.process_pixels(req, "x", upload_dir=str(tmp_path))
    assert stats["mean"] == pytest.approx(0.5, abs=1e-4)


def test_cdse_request_geometry_is_the_union_of_all_features():
    import cdse_client
    from shapely.geometry import shape

    sent = cdse_client._geometry_object(_fc(L_SHAPE, TRIANGLE))
    assert sent["type"] == "MultiPolygon"
    expected = shape(_to4326(L_SHAPE)).union(shape(_to4326(TRIANGLE)))
    assert shape(sent).symmetric_difference(expected).area < 1e-12
    single = cdse_client._geometry_object(_fc(L_SHAPE))
    assert single == _to4326(L_SHAPE)


def test_polygon_mask_failure_is_fail_closed(monkeypatch):
    import rasterio.features
    import tile_render
    from rasterio.crs import CRS as RioCRS
    from rasterio.transform import from_bounds

    def broken(*_a, **_k):
        raise RuntimeError("synthetic geometry_mask failure")

    monkeypatch.setattr(rasterio.features, "geometry_mask", broken)
    arr = np.ones((4, 4), dtype="float32")
    ring = [[44.0, 15.0], [44.01, 15.0], [44.01, 15.01], [44.0, 15.01], [44.0, 15.0]]
    with pytest.raises(ValueError, match="polygon_mask_failed"):
        tile_render.mask_array_by_polygon(
            arr, from_bounds(44.0, 15.0, 44.02, 15.02, 4, 4), RioCRS.from_epsg(4326), ring
        )
