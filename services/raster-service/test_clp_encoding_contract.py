"""CLP units are source metadata, never a guess from the current image values."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
import raster_processing_runtime
import raster_provenance
import raster_stage_receipt
import rasterio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from raster_api_models import BandMapping, ProcessRequest
from raster_cloud_mask_strategies import Sentinel2SCLStrategy
from rasterio.transform import from_origin
from rasterio.warp import transform_geom
from routers import processing

pytestmark = pytest.mark.unit


def _mask(values, encoding, *, clm=None, scl=None, valid_mask=None):
    values = np.ma.asarray(values, dtype="float64").reshape(1, -1)
    arrays = {1: values}
    mapping = {"clp": 1, "clp_encoding": encoding}
    for name, samples, index in (("clm", clm, 2), ("scl", scl, 3)):
        if samples is not None:
            arrays[index] = np.asarray([samples])
            mapping[name] = index
    return Sentinel2SCLStrategy().apply(
        np=np,
        band_reader=arrays.get,
        band_mapping=BandMapping(**mapping),
        target_shape=values.shape,
        valid_mask=valid_mask,
    )


def test_one_percent_does_not_change_when_another_pixel_is_cloudy():
    alone = _mask([1], "percent")
    beside_cloud = _mask([1, 60], "percent")
    assert alone.mask.tolist() == [[False]]
    assert beside_cloud.mask.tolist() == [[False, True]]
    assert alone.cloud_pct == 0.0
    assert beside_cloud.cloud_pct == 50.0


@pytest.mark.parametrize(
    "encoding,values",
    [
        ("unit_interval", [0, 0.2, 0.4, 1]),
        ("percent", [0, 20, 40, 100]),
        ("uint8_255", [0, 51, 102, 255]),
    ],
)
def test_equivalent_probabilities_have_the_same_inclusive_cloud_threshold(encoding, values):
    result = _mask(values, encoding)
    assert result.mask.tolist() == [[False, False, True, True]]
    assert result.cloud_pct == 50.0


@pytest.mark.parametrize(
    "encoding,below,at",
    [("unit_interval", 0.399, 0.40), ("percent", 39, 40), ("uint8_255", 101, 102)],
)
def test_just_below_the_threshold_is_clear_and_the_threshold_is_cloudy(encoding, below, at):
    result = _mask([below, at], encoding)
    assert result.mask.tolist() == [[False, True]]
    assert result.cloud_pct == 50.0


@pytest.mark.parametrize(
    "encoding,values",
    [
        ("unit_interval", [0, 0.4, np.nan, np.inf, -0.01, 1.01]),
        ("percent", [0, 40, np.nan, np.inf, -1, 101]),
        ("uint8_255", [0, 102, np.nan, np.inf, -1, 256]),
    ],
)
def test_invalid_probability_is_nodata_not_clear_or_cloudy(encoding, values):
    result = _mask(values, encoding)
    assert result.mask.tolist() == [[False, True, True, True, True, True]]
    assert result.cloud_pct == 50.0  # one cloud / two actual observations


def test_raster_mask_preserves_a_valid_zero_but_excludes_masked_zero():
    samples = np.ma.array([0, 40, 0], mask=[False, False, True])
    result = _mask(samples, "percent")
    assert result.mask.tolist() == [[False, True, True]]
    assert result.cloud_pct == 50.0


def test_native_clm_nodata_does_not_turn_clp_zero_into_a_clear_observation():
    result = _mask([0, 102, 0], "uint8_255", clm=[0, 0, 255])
    assert result.mask.tolist() == [[False, True, True]]
    assert result.cloud_pct == 50.0


def test_clm_nodata_without_clp_is_invalid_not_cloud():
    values = np.ma.asarray([[0.5, 0.5, 0.5, 0.5]])
    arrays = {2: np.array([[0, 1, 255, 0]], dtype=np.uint8), 3: np.array([[4, 4, 4, 4]])}
    result = Sentinel2SCLStrategy().apply(
        np=np,
        band_reader=arrays.get,
        band_mapping=BandMapping(clm=2, scl=3),
        target_shape=values.shape,
        valid_mask=np.ones(values.shape, dtype=bool),
    )
    # CLM=255 is NoData: masked from the product, excluded from the cloud denominator.
    assert result.mask.tolist() == [[False, True, True, False]]
    assert result.cloud_pct == pytest.approx(100 / 3)


def test_clm_nodata_without_clp_or_field_mask_leaves_the_denominator():
    arrays = {2: np.array([[0, 1, 255, 0]], dtype=np.uint8)}
    result = Sentinel2SCLStrategy().apply(
        np=np, band_reader=arrays.get, band_mapping=BandMapping(clm=2), target_shape=(1, 4)
    )
    assert result.mask.tolist() == [[False, True, True, False]]
    assert result.cloud_pct == pytest.approx(100 / 3)


def test_all_missing_clp_cannot_publish_clear_pixels():
    result = _mask([np.nan, np.nan], "percent")
    assert result.mask.tolist() == [[True, True]]
    assert result.cloud_pct is None
    assert result.cloud_mask_applied is False


def test_clp_keeps_scl_shadow_snow_and_invalid_samples_masked():
    result = _mask([0, 0, 0, 0, 0, 0], "percent", scl=[4, 8, 3, 11, 0, 1])
    assert result.mask.tolist() == [[False, True, True, True, True, True]]
    assert result.cloud_pct == 25.0
    assert result.shadow_pct == 25.0
    assert result.snow_pct == 25.0


def test_clp_nodata_invalidates_a_pixel_even_when_scl_is_valid():
    # Documented in CLP_ENCODING.md: fail-closed, no fallback to the SCL class.
    result = _mask([0, np.nan, 101], "percent", scl=[4, 4, 4])
    assert result.mask.tolist() == [[False, True, True]]
    assert result.cloud_pct == 0.0


def test_out_of_field_samples_do_not_change_clp_cloud_percentage():
    result = _mask([0, 60, 100], "percent", valid_mask=np.array([[True, True, False]]))
    assert result.cloud_pct == 50.0


@pytest.mark.parametrize("encoding", [None, "auto", "percent_typo"])
def test_process_route_rejects_clp_without_a_known_encoding(encoding):
    app = FastAPI()
    app.include_router(processing.router)
    bands = {"red": 1, "nir": 2, "clp": 3}
    if encoding is not None:
        bands["clp_encoding"] = encoding
    response = TestClient(app).post(
        "/v1/process",
        json={
            "tenant_id": "test-tenant",
            "raster_url": "file:///not-opened.tif",
            "indicator": "ndvi",
            "source_format": "sentinel2_l2a",
            "bands": bands,
        },
    )
    assert response.status_code == 422
    assert "clp_encoding" in response.text


@pytest.mark.parametrize("encoding", [None, "auto"])
def test_internal_strategy_cannot_bypass_the_encoding_contract(encoding):
    with pytest.raises(ValueError, match="clp_encoding"):
        Sentinel2SCLStrategy().apply(
            np=np,
            band_reader=lambda _: np.array([[1.0]]),
            band_mapping=SimpleNamespace(clp=1, clp_encoding=encoding),
            target_shape=(1, 1),
        )


def _scene(path, values, *, nodata=None):
    clp = np.tile(np.repeat(values, 4), (16, 1)).astype("float32")
    pixels = np.stack([np.full_like(clp, 0.2), np.full_like(clp, 0.6), clp])
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        count=3,
        height=16,
        width=16,
        dtype="float32",
        crs="EPSG:32638",
        transform=from_origin(400000, 1770000, 10, 10),
        nodata=nodata,
    ) as dst:
        dst.write(pixels)
    return path


def _request(path, encoding):
    return ProcessRequest.model_validate(
        {
            "tenant_id": "test-tenant",
            "raster_url": path.as_uri(),
            "indicator": "ndvi",
            "source_format": "sentinel2_l2a",
            "bands": {"red": 1, "nir": 2, "clp": 3, "clp_encoding": encoding},
        }
    )


@pytest.mark.parametrize(
    "encoding,values",
    [
        ("unit_interval", [0, 0.2, 0.4, 1]),
        ("percent", [0, 20, 40, 100]),
        ("uint8_255", [0, 51, 102, 255]),
    ],
)
def test_process_request_encoding_reaches_real_pixels_and_product_metadata(
    tmp_path, encoding, values
):
    path = _scene(tmp_path / "scene.tif", values)
    req = _request(path, encoding)
    stats, *_ = raster_processing_runtime.process_pixels(req, "clp", upload_dir=str(tmp_path))
    assert stats["valid_pixels"] == 128
    assert stats["nodata_pixels"] == 128
    assert stats["cloud_pct"] == 50.0
    assert stats["mean"] == pytest.approx(0.5)
    product = stats["validated_raster_product"]
    assert product["bands"]["clp_encoding"] == encoding
    assert product["provenance"]["qa_mask_version"] == "sentinel2_scl/2"
    with rasterio.open(stats["cog"]["path"]) as cog:
        samples = cog.read(1, masked=True)
        assert samples.count() == 128
        assert not samples.mask[:, :8].any()
        assert samples.mask[:, 8:].all()


@pytest.mark.parametrize(
    "clip,clear_pct,masked_pct", [(False, 50.0, 100 * 2 / 3), (True, 100 / 3, 50.0)]
)
def test_clp_raster_nodata_is_not_confused_with_valid_zero_probability(
    tmp_path, clip, clear_pct, masked_pct
):
    clear_zero = _request(_scene(tmp_path / "clear.tif", [0, 10, 40, 100]), "percent")
    masked_zero = _request(_scene(tmp_path / "nodata.tif", [0, 10, 40, 100], nodata=0), "percent")
    if clip:
        # Keep the first three quarters of the real raster, including its
        # zero-probability/NoData quarter, and exclude the 100%-cloud quarter.
        polygon = {
            "type": "Polygon",
            "coordinates": [
                [
                    [400000, 1770000],
                    [400120, 1770000],
                    [400120, 1769840],
                    [400000, 1769840],
                    [400000, 1770000],
                ]
            ],
        }
        geometry = transform_geom("EPSG:32638", "EPSG:4326", polygon)
        clear_zero.clip_polygon_geojson = geometry
        masked_zero.clip_polygon_geojson = geometry
    clear, *_ = raster_processing_runtime.process_pixels(
        clear_zero, "clear", upload_dir=str(tmp_path)
    )
    masked, *_ = raster_processing_runtime.process_pixels(
        masked_zero, "masked", upload_dir=str(tmp_path)
    )
    assert clear["valid_pixels"] == 128
    assert clear["cloud_pct"] == pytest.approx(clear_pct)
    assert masked["valid_pixels"] == 64
    assert masked["cloud_pct"] == pytest.approx(masked_pct)


def test_clp_encoding_is_part_of_processing_and_provenance_identity(tmp_path):
    path = tmp_path / "same-source.tif"
    requests = [_request(path, encoding) for encoding in ("unit_interval", "percent")]
    receipts = [
        raster_stage_receipt.begin_stage(
            stage_id="raster.process",
            stage_version="v1",
            run_id="same-run",
            config=req.model_dump(mode="json"),
            input_refs=[req.raster_url],
        )
        for req in requests
    ]
    provenance = [
        raster_provenance.build_provenance("ndvi", band_mapping=req.bands.model_dump())
        for req in requests
    ]
    assert receipts[0]["config_digest"] != receipts[1]["config_digest"]
    assert provenance[0]["provenance_hash"] != provenance[1]["provenance_hash"]


def test_scl_only_product_keeps_its_existing_mask_identity(tmp_path):
    path = _scene(tmp_path / "scl.tif", [4, 4, 4, 4])
    req = ProcessRequest(
        tenant_id="test-tenant",
        raster_url=path.as_uri(),
        indicator="ndvi",
        source_format="sentinel2_l2a",
        bands=BandMapping(red=1, nir=2, scl=3),
    )
    stats, *_ = raster_processing_runtime.process_pixels(req, "scl", upload_dir=str(tmp_path))
    assert stats["valid_pixels"] == 256
    assert stats["cloud_pct"] == 0.0
    assert stats["validated_raster_product"]["provenance"]["qa_mask_version"] == "sentinel2_scl/1"
    # An absent optional CLP contract must not change existing SCL config hashes.
    assert "clp_encoding" not in req.model_dump(mode="json")["bands"]
