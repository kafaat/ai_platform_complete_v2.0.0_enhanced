"""R15. Failed processing cannot leave a product awaiting publication."""

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("mode", ["best_effort", "required"])
@pytest.mark.parametrize("broken_reader", [False, True])
def test_failed_raster_has_no_publishable_product(tmp_path, monkeypatch, mode, broken_reader):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services/raster-service")
    )
    import raster_pixel_processing
    import rasterio
    from raster_api_models import BatchProcessRequest, JobStatus, ProcessRequest
    from raster_job_orchestration import run_batch_processing, run_processing

    monkeypatch.setenv("RASTER_PERSISTENCE_MODE", mode)
    path = tmp_path / "source.tif"
    if broken_reader:
        path.write_bytes(b"invalid raster")
    else:
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            height=8,
            width=8,
            count=2,
            dtype="uint8",
            transform=rasterio.transform.from_origin(44, 15, 0.001, 0.001),
        ):
            pass

    pixels = Mock(side_effect=ValueError("pixel processing failed"))
    monkeypatch.setattr(raster_pixel_processing, "process_pixels", pixels)
    jobs = {}
    ctx = SimpleNamespace(
        JobStatus=JobStatus,
        ProcessRequest=ProcessRequest,
        logger=logging.getLogger(__name__),
        _jobs=SimpleNamespace(get=jobs.get, set=jobs.__setitem__),
        _safe_raster_source=lambda _: str(path),
        _persist_raster_asset=Mock(),
        UPLOAD_DIR=str(tmp_path / "uploads"),
        _layers={},
        _field_layers={},
        UPLOAD_DIR=str(tmp_path / "uploads"),  # read once drone uploads are known (#2124)
    )
    ctx._run_processing = lambda key, single: run_processing(ctx, key, single)
    batch = BatchProcessRequest(
        tenant_id="00000000-0000-0000-0000-000000000001",
        field_id="fld_r15",
        raster_url=path.as_uri(),
        indicators=["ndvi"],
        source_format="sentinel2_l2a",
        bands={"red": 1, "nir": 2},
        scene_id="r15",
        capture_datetime="2026-09-01",
    )
    run_batch_processing(ctx, "r15", batch)

    parent = jobs["r15"]
    assert parent["status"] == JobStatus.failed
    assert not parent.get("publication_eligible")
    assert not parent.get("batch_results")
    if broken_reader:
        pixels.assert_not_called()
        assert parent["error_message"] == "batch_shared_reader_open_failed"
        assert "r15_ndvi" not in jobs
    else:
        pixels.assert_called_once()
        child = jobs["r15_ndvi"]
        assert child["status"] == JobStatus.failed
        assert child["error_message"] == "raster_processing_failed"
        assert not child.get("publication_eligible")
        assert not child.get("result")
        assert parent["batch_failed"] == {"ndvi": "raster_processing_failed"}
        assert parent["error_code"] == "batch_no_products_completed"
    ctx._persist_raster_asset.assert_not_called()
    assert not ctx._layers and not ctx._field_layers
