"""ST_QA is optional pixel uncertainty, never a confidence interval of field mean LST."""

import copy
import hashlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import landsat_st
import numpy as np
import pytest
import rasterio
import stac_search
from fastapi import HTTPException
from rasterio.transform import from_origin
from test_landsat_field_lst import EXPECTED, GRID, URL, make_case, write_raster


def add_uncertainty(tmp_path, req, feat, samples=None, *, key="qa", transform=GRID):
    """Use the USGS int16/-9999/0.01 K contract and real, same-grid GeoTIFF bytes."""
    path = tmp_path / "st_qa.tif"
    if samples is None:
        samples = np.full((5, 5), 30000, dtype="int16")
        samples[1, 1] = 125
    write_raster(path, samples, -9999, transform=transform)
    asset = {
        "href": URL + path.name,
        "raster:bands": [{"data_type": "int16", "nodata": -9999, "scale": 0.01, "unit": "kelvin"}],
        "file:checksum": "1220" + hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    feat["assets"][key] = asset
    req._landsat_st = stac_search.landsat_unique_payload(feat)["thermal_contract"]
    return asset


def add_second_temperature(tmp_path, req):
    path = tmp_path / "st.tif"
    with rasterio.open(path, "r+") as src:
        samples = src.read(1)
        samples[1, 2] = 44947 if samples.dtype == "uint16" else EXPECTED
        src.write(samples, 1)
    req._landsat_st["checksum"] = "1220" + hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("key", ["qa", "st_qa", "ST_QA"])
@pytest.mark.parametrize("calibrated_temperature", [False, True])
def test_st_qa_mean_uses_only_valid_temperature_pixels(
    tmp_path, monkeypatch, key, calibrated_temperature
):
    ctx, req, feat = make_case(tmp_path, monkeypatch, calibrated_temperature)
    samples = np.full((5, 5), 30000, dtype="int16")
    samples[1, 1], samples[1, 2] = 100, 300
    add_uncertainty(tmp_path, req, feat, samples, key=key)
    add_second_temperature(tmp_path, req)

    stats, *_ = ctx._process_precomputed_pixels(req, "with_uncertainty")

    assert stats["mean"] == pytest.approx(EXPECTED, abs=2e-5)
    assert stats["valid_pixels"] == 2
    thermal = stats["thermal"]
    assert thermal["uncertainty_k"] == pytest.approx(2.0)
    summary = thermal["uncertainty_summary"]
    assert summary["statistic"] == "mean_pixel_uncertainty"
    assert summary["source_band"] == "ST_QA" and summary["asset_key"] == key
    assert summary["valid_pixels"] == summary["temperature_valid_pixels"] == 2
    assert summary["coverage_fraction"] == 1.0 and summary["missing_reason"] is None
    assert summary["asset_integrity"]["verdict"] == "verified"
    assert "field_mean_uncertainty_not_estimated" in thermal["limitations"]
    assert "st_qa_uncertainty_not_read" not in thermal["limitations"]


@pytest.mark.parametrize("stored,expected", [(0, 0.0), (32767, 327.67)])
def test_st_qa_valid_range_includes_zero_and_upper_endpoint(
    tmp_path, monkeypatch, stored, expected
):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    add_uncertainty(tmp_path, req, feat, np.full((5, 5), stored, dtype="int16"))
    stats, *_ = ctx._process_precomputed_pixels(req, "endpoint")
    assert stats["thermal"]["uncertainty_k"] == pytest.approx(expected)
    assert stats["thermal"]["uncertainty_summary"]["missing_reason"] is None


def test_st_qa_geotiff_scale_is_applied_once(tmp_path, monkeypatch):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    asset = add_uncertainty(tmp_path, req, feat)
    with rasterio.open(tmp_path / "st_qa.tif", "r+") as src:
        src.scales, src.offsets = [0.01], [0]
        src.set_band_unit(1, "K")
    asset["file:checksum"] = None
    stats, *_ = ctx._process_precomputed_pixels(req, "scaled")
    assert stats["thermal"]["uncertainty_k"] == pytest.approx(1.25)


@pytest.mark.parametrize("invalid", ["fill", "negative", "internal_mask"])
def test_invalid_st_qa_does_not_remove_a_valid_temperature(tmp_path, monkeypatch, invalid):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    samples = np.full((5, 5), 125, dtype="int16")
    if invalid != "internal_mask":
        samples[1, 1] = -9999 if invalid == "fill" else -1
    asset = add_uncertainty(tmp_path, req, feat, samples)
    if invalid == "internal_mask":
        with rasterio.open(tmp_path / "st_qa.tif", "r+") as src:
            mask = np.full(src.shape, 255, dtype="uint8")
            mask[1, 1] = 0
            src.write_mask(mask)
        asset["file:checksum"] = None
    stats, *_ = ctx._process_precomputed_pixels(req, "no_uncertainty")
    assert stats["mean"] == pytest.approx(EXPECTED, abs=2e-5)
    assert stats["valid_pixels"] == 1
    assert stats["thermal"]["uncertainty_k"] is None
    summary = stats["thermal"]["uncertainty_summary"]
    assert summary["missing_reason"] == "st_qa_no_valid_pixels"
    assert summary["valid_pixels"] == 0 and summary["coverage_fraction"] == 0


def test_partial_uncertainty_reports_coverage_without_changing_temperature(tmp_path, monkeypatch):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    samples = np.full((5, 5), -9999, dtype="int16")
    samples[1, 1] = 125
    add_uncertainty(tmp_path, req, feat, samples)
    add_second_temperature(tmp_path, req)
    stats, *_ = ctx._process_precomputed_pixels(req, "partial")
    assert stats["valid_pixels"] == 2
    thermal = stats["thermal"]
    assert thermal["uncertainty_k"] == pytest.approx(1.25)
    assert thermal["uncertainty_summary"]["coverage_fraction"] == 0.5
    assert thermal["uncertainty_summary"]["valid_pixels"] == 1
    assert "st_qa_partial_coverage" in thermal["limitations"]


def test_st_qa_is_read_even_when_cloud_mask_is_not_requested(tmp_path, monkeypatch):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    samples = np.full((5, 5), 30000, dtype="int16")
    samples[1, 1], samples[3, 3] = 100, 300
    add_uncertainty(tmp_path, req, feat, samples)
    req.apply_cloud_mask = False
    stats, *_ = ctx._process_precomputed_pixels(req, "no_cloud_mask")
    assert stats["valid_pixels"] == 2
    assert stats["thermal"]["uncertainty_k"] == pytest.approx(2.0)
    assert stats["thermal"]["qa_mask_version"] is None


@pytest.mark.parametrize(
    "failure,reason",
    [
        ("missing", "st_qa_asset_missing"),
        ("ambiguous", "st_qa_asset_ambiguous"),
        ("unavailable", "st_qa_unavailable"),
        ("shifted", "st_qa_grid_mismatch"),
        ("shape", "st_qa_grid_mismatch"),
        ("crs", "st_qa_grid_mismatch"),
        ("checksum", "st_qa_integrity_mismatch"),
    ],
)
def test_optional_asset_failure_preserves_temperature(tmp_path, monkeypatch, failure, reason):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    if failure != "missing":
        asset = add_uncertainty(tmp_path, req, feat)
        if failure == "ambiguous":
            feat["assets"]["st_qa"] = copy.deepcopy(asset)
            req._landsat_st = stac_search.landsat_unique_payload(feat)["thermal_contract"]
        elif failure == "unavailable":
            (tmp_path / "st_qa.tif").unlink()
        elif failure == "shifted":
            with rasterio.open(tmp_path / "st_qa.tif", "r+") as src:
                src.transform = from_origin(500001, 1700000, 30, 30)
        elif failure == "shape":
            write_raster(tmp_path / "st_qa.tif", np.ones((4, 5), dtype="int16"), -9999)
        elif failure == "crs":
            with rasterio.open(tmp_path / "st_qa.tif", "r+") as src:
                src.crs = "EPSG:32639"
        elif failure == "checksum":
            asset["file:checksum"] = "1220" + "0" * 64
    stats, *_ = ctx._process_precomputed_pixels(req, "optional_failure")
    assert stats["mean"] == pytest.approx(EXPECTED, abs=2e-5)
    assert stats["valid_pixels"] == 1
    thermal = stats["thermal"]
    assert thermal["uncertainty_k"] is None
    assert thermal["uncertainty_summary"]["missing_reason"] == reason
    if failure == "checksum":
        assert thermal["uncertainty_summary"]["asset_integrity"]["verdict"] == "mismatch"
        assert not any(r["verdict"] == "mismatch" for r in thermal["asset_integrity"])


@pytest.mark.parametrize(
    "field,value",
    [
        ("unit", "celsius"),
        ("scale", 0.1),
        ("scale", None),
        ("offset", 149),
        ("offset", False),
        ("data_type", "uint16"),
        ("nodata", 0),
    ],
)
def test_conflicting_st_qa_metadata_is_not_guessed(tmp_path, monkeypatch, field, value):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    asset = add_uncertainty(tmp_path, req, feat)
    asset["raster:bands"][0][field] = value
    stats, *_ = ctx._process_precomputed_pixels(req, "bad_metadata")
    assert stats["valid_pixels"] == 1
    assert stats["thermal"]["uncertainty_k"] is None
    assert stats["thermal"]["uncertainty_summary"]["missing_reason"] == "st_qa_encoding_conflict"


def test_st_qa_http_404_is_optional_and_real_temperature_is_retained(tmp_path, monkeypatch):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    add_uncertainty(tmp_path, req, feat)
    requests = []

    class MissingAsset(BaseHTTPRequestHandler):
        def do_HEAD(self):
            requests.append((self.command, self.path))
            self.send_error(404)

        do_GET = do_HEAD

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), MissingAsset)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    local_source = ctx._safe_raster_source
    ctx._safe_raster_source = lambda url: (
        f"http://127.0.0.1:{server.server_port}/st_qa.tif"
        if url.endswith("/st_qa.tif")
        else local_source(url)
    )
    try:
        with rasterio.Env(GDAL_HTTP_TIMEOUT="2", GDAL_HTTP_MAX_RETRY="0"):
            stats, *_ = ctx._process_precomputed_pixels(req, "http_missing")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert requests, "the optional asset must actually have been attempted over local HTTP"
    assert stats["mean"] == pytest.approx(EXPECTED, abs=2e-5)
    assert stats["thermal"]["uncertainty_k"] is None
    assert stats["thermal"]["uncertainty_summary"]["missing_reason"] == "st_qa_unavailable"


def test_st_qa_source_rejection_is_not_bypassed(tmp_path, monkeypatch):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    add_uncertainty(tmp_path, req, feat)
    local_source = ctx._safe_raster_source

    def checked_source(url):
        if url.endswith("/st_qa.tif"):
            raise HTTPException(400, "blocked fixture")
        return local_source(url)

    ctx._safe_raster_source = checked_source
    stats, *_ = ctx._process_precomputed_pixels(req, "blocked_optional")
    assert stats["valid_pixels"] == 1
    assert stats["thermal"]["uncertainty_k"] is None
    assert stats["thermal"]["uncertainty_summary"]["missing_reason"] == "st_qa_source_rejected"


def test_st_qa_revision_changes_identity_but_temporary_signature_does_not(tmp_path, monkeypatch):
    _, req, feat = make_case(tmp_path, monkeypatch)

    def identity():
        contract = stac_search.landsat_unique_payload(feat)["thermal_contract"]
        return landsat_st.product_identity(
            req.tenant_id,
            req.field_id,
            req.clip_polygon_geojson,
            req.geometry_revision,
            req.provider,
            req.scene_id,
            contract,
            False,
        ).key()

    without_qa = identity()
    asset = add_uncertainty(tmp_path, req, feat)
    with_qa = identity()
    assert with_qa != without_qa
    asset["href"] += "?signature=temporary#fragment"
    assert identity() == with_qa
    asset["file:checksum"] = "1220" + "0" * 64
    assert identity() != with_qa
    before_metadata_change = identity()
    asset["raster:bands"][0]["scale"] = 0.1
    assert identity() != before_metadata_change


@pytest.mark.parametrize("invalid_href", [True, 123, ["https://fixture.example/st_qa.tif"]])
def test_malformed_optional_href_cannot_abort_product_identity_or_temperature(
    tmp_path, monkeypatch, invalid_href
):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    asset = add_uncertainty(tmp_path, req, feat)
    asset["href"] = invalid_href
    req._landsat_st = stac_search.landsat_unique_payload(feat)["thermal_contract"]
    identity = landsat_st.product_identity(
        req.tenant_id,
        req.field_id,
        req.clip_polygon_geojson,
        req.geometry_revision,
        req.provider,
        req.scene_id,
        req._landsat_st,
        True,
    )
    assert identity.key()
    stats, *_ = ctx._process_precomputed_pixels(req, "malformed_optional")
    assert stats["valid_pixels"] == 1 and stats["thermal"]["uncertainty_k"] is None
    assert stats["thermal"]["uncertainty_summary"]["missing_reason"] == "st_qa_asset_missing"


def test_duplicate_optional_alias_is_ambiguous_even_if_one_href_is_missing(tmp_path, monkeypatch):
    ctx, req, feat = make_case(tmp_path, monkeypatch)
    add_uncertainty(tmp_path, req, feat)
    feat["assets"]["st_qa"] = {"href": None}
    req._landsat_st = stac_search.landsat_unique_payload(feat)["thermal_contract"]
    stats, *_ = ctx._process_precomputed_pixels(req, "ambiguous_optional")
    assert stats["thermal"]["uncertainty_k"] is None
    assert stats["thermal"]["uncertainty_summary"]["missing_reason"] == "st_qa_asset_ambiguous"
