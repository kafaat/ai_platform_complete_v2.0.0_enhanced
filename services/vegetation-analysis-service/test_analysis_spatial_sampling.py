"""RS-F04: per-index spatial sampling reaches the analyze response; no fixed 10 m.

Measured defect at 435be0f6: an observed moisture/NDMI product declaring B08=10 m,
B11=20 m on a 20x20 m grid produced ``resolution_m=10`` and an NDMI entry without
``spatial_sampling``; the adapter copied mean/quality/provenance only and the response
hard-coded 10 m. The raster bundle carries ``spatial_sampling`` beside each
observation's stats (``layer_lookup.grid_from_cog``). No network: publisher replaced.
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

SERVICE_DIR = Path(__file__).resolve().parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import vegetation_runtime as vr  # noqa: E402

TENANT = "00000000-0000-0000-0000-0000000000a1"
FIELD = "fld_sampling"
S2_10M = {
    "native_band_resolution_m": {"B04": 10, "B08": 10},
    "resampling_method": None,
    "output_pixel_size_m": [10.0, 10.0],
}
S2_NDMI_20M = {
    "native_band_resolution_m": {"B08": 10, "B11": 20},
    "resampling_method": "block_mean_before_index",
    "output_pixel_size_m": [20.0, 20.0],
}


def _observation(mean: float, sampling: dict | None) -> dict:
    out = {
        "stats": {"mean": mean},
        "indicator_product": {
            "source": "raster-service",
            "quality_score": 0.9,
            "valid_pixel_ratio": 0.95,
            "data_available_at": "2026-11-01T08:00:00Z",
            "provenance": {
                "scene_id": "S2B_FIXTURE",
                "acquisition_datetime": "2026-11-01T07:00:00Z",
                "algorithm_version": "ndvi.v3",
                "qa_mask_version": "scl.v2",
            },
        },
    }
    if sampling is not None:
        out["spatial_sampling"] = copy.deepcopy(sampling)
    return out


def _install(monkeypatch, observations: dict) -> None:
    bundle = {
        "source": "raster-service",
        "acquisition_dates": ["2026-11-01"],
        "observations": observations,
    }

    async def _field(field_id, tenant_id):
        return {"id": field_id, "name": "F", "crop": "wheat"}

    async def _canonical(field_id, tenant_id, season_id, names):
        return copy.deepcopy(bundle)

    async def _publish(field_id, tenant_id, indices, source, **kwargs):
        return {"published": False, "reason": "test_capture", "event_id": kwargs["event_id"]}

    monkeypatch.setattr(vr, "load_field", _field)
    monkeypatch.setattr(vr, "_canonical_observation_bundle_from_indicators", _canonical)
    monkeypatch.setattr(vr, "_publish_analysis", _publish)
    monkeypatch.setattr(vr, "VEGETATION_CANONICAL_SHADOW", False)
    monkeypatch.setattr(vr, "VEGETATION_EVIDENCE_PUSH_ENABLED", False)
    monkeypatch.setattr(vr, "VEGETATION_REAL_ONLY", True)


@pytest.mark.asyncio
async def test_mixed_resolution_response_carries_per_index_sampling(monkeypatch):
    _install(
        monkeypatch,
        {"ndvi": _observation(0.7, S2_10M), "moisture": _observation(0.1, S2_NDMI_20M)},
    )

    out = await vr.run_analysis(FIELD, TENANT, "2026-10-01", "2026-11-01")

    assert out["indices"]["ndmi"]["spatial_sampling"] == S2_NDMI_20M
    assert out["indices"]["ndvi"]["spatial_sampling"] == S2_10M
    assert out["resolution_m"] == 20.0, "a 20 m NDMI product was advertised as 10 m"


@pytest.mark.asyncio
async def test_single_resolution_response_positive_control(monkeypatch):
    _install(monkeypatch, {"ndvi": _observation(0.7, S2_10M)})

    out = await vr.run_analysis(FIELD, TENANT, "2026-10-01", "2026-11-01")

    assert out["resolution_m"] == 10.0
    assert out["indices"]["ndvi"]["spatial_sampling"] == S2_10M


@pytest.mark.asyncio
async def test_unreported_sampling_is_unknown_not_ten_metres(monkeypatch):
    # The canonical (indicators-service) contract carries no spatial sampling.
    _install(monkeypatch, {"ndvi": _observation(0.7, None)})

    out = await vr.run_analysis(FIELD, TENANT, "2026-10-01", "2026-11-01")

    assert out["resolution_m"] is None
    assert out["indices"]["ndvi"]["spatial_sampling"] is None


def test_native_band_coarser_than_output_grid_sets_effective_resolution():
    sampling = {"native_band_resolution_m": {"B08": 10, "B11": 20}, "output_pixel_size_m": [10, 10]}
    assert vr._effective_resolution_m(sampling) == 20.0
    assert vr._effective_resolution_m({"native_band_resolution_m": {"B11": 20}}) is None
