"""RS-F01: the generic Landsat optical QA_PIXEL mask rejects every invalid bit (0-5).

Measured defect at 435be0f6: ``LandsatQAPixelStrategy`` decoded only bits 3-5, so a
``/v1/process`` upload whose QA_PIXEL was all Fill (bit0), all Dilated Cloud (bit1)
or all Cirrus (bit2) kept 256/256 valid pixels with cloud_pct=0 and quality 1.0
under a published ``landsat_qa_pixel/1`` mask identity. USGS Landsat Collection 2
QA_PIXEL: bit0 Fill, bit1 Dilated Cloud, bit2 Cirrus, bit3 Cloud, bit4 Cloud Shadow,
bit5 Snow, bit6 Clear, bit7 Water.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
import raster_api_models
import raster_cloud_mask_strategies
import raster_processing_runtime
import rasterio
from fastapi import HTTPException
from raster_api_models import BandMapping
from raster_cloud_mask_strategies import LandsatQAPixelStrategy
from rasterio.transform import from_origin

pytestmark = pytest.mark.unit

FILL, DILATED, CIRRUS, CLOUD, SHADOW, SNOW, CLEAR, WATER = (1 << b for b in range(8))
INVALID = [FILL, DILATED, CIRRUS, CLOUD, SHADOW, SNOW]


def _apply(qa, valid_mask=None):
    return LandsatQAPixelStrategy().apply(
        np=np,
        band_reader=lambda idx: qa if idx == 10 else None,
        band_mapping=BandMapping(qa_pixel=10),
        target_shape=qa.shape,
        valid_mask=valid_mask,
    )


@pytest.mark.parametrize("flag", INVALID)
def test_every_invalid_qa_bit_is_masked(flag):
    qa = np.array([[CLEAR, flag]], dtype=np.uint16)
    assert _apply(qa).mask.tolist() == [[False, True]]


@pytest.mark.parametrize(
    "flag",
    [
        DILATED | CLEAR,  # a contradictory "clear" bit never rescues a flagged pixel
        CIRRUS | WATER,
        FILL | CLEAR,
        DILATED | CIRRUS | CLOUD,
        SHADOW | SNOW,
        0xFF00 | CIRRUS,  # confidence bits set alongside an invalid flag
    ],
)
def test_mixed_invalid_bit_combinations_are_masked(flag):
    qa = np.array([[flag]], dtype=np.uint16)
    assert _apply(qa).mask.tolist() == [[True]]


@pytest.mark.parametrize("flag", [0, CLEAR, WATER, CLEAR | WATER, CLEAR | 0x5500])
def test_clear_and_water_pixels_stay_valid(flag):
    # Positive control: bits 6-15 alone never invalidate an observation.
    qa = np.array([[flag]], dtype=np.uint16)
    result = _apply(qa)
    assert result.mask.tolist() == [[False]]
    assert result.cloud_pct == 0.0


def test_dilated_cloud_and_cirrus_count_as_cloud_and_fill_leaves_denominator():
    qa = np.array([[CLEAR, DILATED, CIRRUS, FILL]], dtype=np.uint16)
    result = _apply(qa, valid_mask=np.ones((1, 4), dtype=bool))
    # Fill is not an observation: 2 cloudy of 3 observed, not of 4.
    assert result.cloud_pct == pytest.approx(200.0 / 3.0)
    assert result.mask.tolist() == [[False, True, True, True]]


def test_all_fill_has_no_percentage_rather_than_a_fabricated_zero():
    qa = np.full((2, 2), FILL, dtype=np.uint16)
    assert _apply(qa).cloud_pct is None


def test_decoder_is_shared_with_the_catalogue_lst_path():
    import landsat_st

    assert landsat_st.raster_cloud_mask_strategies is raster_cloud_mask_strategies
    assert callable(raster_cloud_mask_strategies.decode_landsat_qa_pixel)


def _process(tmp_path, label, qa_plane):
    path = tmp_path / f"{label}.tif"
    data = np.empty((3, 16, 16), dtype="uint16")
    data[0] = 16000  # 0.24 reflectance under the declared C2 coefficients
    data[1] = 24000  # 0.46 reflectance
    data[2] = qa_plane
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=16,
        height=16,
        count=3,
        dtype="uint16",
        crs="EPSG:32638",
        transform=from_origin(500000, 1700000, 30, 30),
        nodata=0,
    ) as dst:
        dst.write(data)
    ctx = raster_processing_runtime.make_processing_context(upload_dir=str(tmp_path))
    ctx.object_store = SimpleNamespace(upload_cog=lambda p, key: "file://" + str(p))
    ctx._safe_raster_source = lambda url: str(url)
    req = raster_api_models.ProcessRequest(
        tenant_id="00000000-0000-0000-0000-0000000000a1",
        field_id="fld_qa",
        raster_url=str(path),
        indicator="ndvi",
        source_format="landsat8",
        bands={"red": 1, "nir": 2, "qa_pixel": 3},
        reflectance_scale=0.0000275,
        reflectance_offset=-0.2,
        scene_id="LC09_OPTICAL_FIXTURE",
        capture_datetime="2026-11-01T07:00:00Z",
        apply_cloud_mask=True,
    )
    return ctx._process_pixels(req, label)


@pytest.mark.parametrize("label,flag", [("fill", FILL), ("dilated", DILATED), ("cirrus", CIRRUS)])
def test_process_path_rejects_scene_flagged_fill_dilated_or_cirrus(tmp_path, label, flag):
    with pytest.raises(HTTPException) as exc:
        _process(tmp_path, label, flag)
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "raw_raster_no_valid_pixels"


def test_process_path_keeps_clear_pixels_and_reports_cirrus_share(tmp_path):
    qa = np.full((16, 16), CLEAR, dtype="uint16")
    qa[:8] = CIRRUS
    stats, _, _, _ = _process(tmp_path, "half_cirrus", qa)
    assert stats["valid_pixels"] == 128
    assert stats["cloud_pct"] == 50.0
    product = stats["validated_raster_product"]
    assert product["cloud_mask_applied"] is True
    # New mask semantics carry a new identity: never collide with bits3-5-only v1.
    assert product["provenance"]["qa_mask_version"] == "landsat_qa_pixel/2"


def test_process_path_clear_scene_positive_control(tmp_path):
    stats, _, _, _ = _process(tmp_path, "clear", CLEAR)
    assert stats["valid_pixels"] == 256
    assert stats["cloud_pct"] == 0.0
