"""DN -> reflectance must be resolvable before an optical index is computed.

Measured defect at 435be0f6 (``POST /v1/process`` pixel path): an **untagged uint16**
Landsat C2 raster (Red 15000, NIR 20000) with ``source_format=landsat8`` and no
``reflectance_scale`` published NDVI 0.142857 computed on raw DN; the decoded value is
0.2444 (DN x 2.75e-5 - 0.2). An untagged Sentinel-2 L2A baseline >= 04.00 raster kept
its -1000 offset (0.2444 instead of 0.3793). ``reflectance_normalized=False`` was
recorded but gated nothing. A float raster that already holds reflectance, sent with
``reflectance_scale=2.75e-5``, was decoded a second time.
"""

from __future__ import annotations

import numpy as np
import pytest
import raster_processing_runtime
import rasterio
from fastapi import HTTPException
from raster_api_models import BandMapping, ProcessRequest
from rasterio.transform import from_origin

pytestmark = pytest.mark.unit

DECODED_LANDSAT_NDVI = (20000 * 2.75e-5 - 0.2 - (15000 * 2.75e-5 - 0.2)) / (
    20000 * 2.75e-5 - 0.2 + 15000 * 2.75e-5 - 0.2
)


def _scene(path, red, nir, *, dtype="uint16", scales=None, offsets=None, nodata=0):
    vals = np.zeros((2, 16, 16), dtype=dtype)
    vals[0], vals[1] = red, nir
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        count=2,
        height=16,
        width=16,
        dtype=dtype,
        crs="EPSG:32638",
        transform=from_origin(400000, 1770000, 30, 30),
        nodata=nodata,
    ) as ds:
        ds.write(vals)
        if scales:
            ds.scales, ds.offsets = scales, offsets
    return path


def _ndvi(path, source_format, **kw):
    req = ProcessRequest(
        tenant_id="t",
        raster_url=path.as_uri(),
        indicator="ndvi",
        source_format=source_format,
        bands=BandMapping(red=1, nir=2),
        apply_cloud_mask=False,
        **kw,
    )
    stats, *_ = raster_processing_runtime.process_pixels(req, "p", upload_dir=str(path.parent))
    return stats


def _refusal(path, source_format, **kw):
    with pytest.raises(HTTPException) as exc:
        _ndvi(path, source_format, **kw)
    assert exc.value.status_code == 422
    return exc.value.detail


@pytest.mark.parametrize("source_format", ["landsat8", "sentinel2_l2a", "sentinel2_l1c"])
def test_untagged_integer_optical_raster_is_refused_not_published(tmp_path, source_format):
    detail = _refusal(_scene(tmp_path / "dn.tif", 15000, 20000), source_format)
    assert detail["code"] == "reflectance_scale_unresolved"
    assert detail["dtype"] == "uint16"


def test_gdal_identity_scale_is_not_an_attestation(tmp_path):
    path = _scene(tmp_path / "id.tif", 15000, 20000, scales=(1.0, 1.0), offsets=(0.0, 0.0))
    detail = _refusal(path, "landsat8")
    assert detail["code"] == "reflectance_scale_unresolved"


def test_tagged_landsat_raster_is_decoded_once(tmp_path):
    path = _scene(
        tmp_path / "tag.tif", 15000, 20000, scales=(2.75e-5, 2.75e-5), offsets=(-0.2, -0.2)
    )
    stats = _ndvi(path, "landsat8")
    assert stats["mean"] == pytest.approx(DECODED_LANDSAT_NDVI, abs=1e-4)
    assert stats["validated_raster_product"]["reflectance_normalized"] is True


def test_request_declared_scale_decodes_untagged_integer_raster(tmp_path):
    path = _scene(tmp_path / "req.tif", 15000, 20000)
    stats = _ndvi(path, "landsat8", reflectance_scale=2.75e-5, reflectance_offset=-0.2)
    assert stats["mean"] == pytest.approx(DECODED_LANDSAT_NDVI, abs=1e-4)


def test_sentinel2_baseline_offset_is_applied_when_declared(tmp_path):
    # DN = (reflectance + 0.1) * 10000: red 0.1125, nir 0.25 -> NDVI 0.3793.
    path = _scene(tmp_path / "s2.tif", 2125, 3500)
    stats = _ndvi(path, "sentinel2_l2a", reflectance_scale=1e-4, reflectance_offset=-0.1)
    assert stats["mean"] == pytest.approx((0.25 - 0.1125) / (0.25 + 0.1125), abs=1e-4)


def test_request_scale_on_float_reflectance_raster_is_refused(tmp_path):
    path = _scene(tmp_path / "f.tif", 0.2125, 0.35, dtype="float32", nodata=-9999)
    detail = _refusal(path, "landsat8", reflectance_scale=2.75e-5, reflectance_offset=-0.2)
    assert detail["code"] == "reflectance_scale_on_float_raster"


def test_float_reflectance_raster_without_scale_still_works(tmp_path):
    path = _scene(tmp_path / "f.tif", 0.2125, 0.35, dtype="float32", nodata=-9999)
    stats = _ndvi(path, "landsat8")
    assert stats["mean"] == pytest.approx((0.35 - 0.2125) / (0.35 + 0.2125), abs=1e-5)


def test_float_raw_dn_is_decoded_only_when_declared(tmp_path):
    path = _scene(tmp_path / "fdn.tif", 15000.0, 20000.0, dtype="float32", nodata=-9999)
    stats = _ndvi(
        path,
        "landsat8",
        reflectance_scale=2.75e-5,
        reflectance_offset=-0.2,
        pixel_values="raw_dn",
    )
    assert stats["mean"] == pytest.approx(DECODED_LANDSAT_NDVI, abs=1e-4)
    detail = _refusal(path, "landsat8", pixel_values="raw_dn")
    assert detail["code"] == "reflectance_scale_unresolved"


def test_custom_integer_raster_keeps_processing(tmp_path):
    """Drone/custom uploads carry no provider DN convention; they are not refused."""
    stats = _ndvi(_scene(tmp_path / "drone.tif", 60, 180, dtype="uint8"), "drone_orthomosaic")
    assert stats["mean"] == pytest.approx(0.5)
    assert stats["validated_raster_product"]["reflectance_normalized"] is False
