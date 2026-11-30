"""The analyze response names the satellite from the observation, never a constant.

Measured defect: ``run_analysis`` returned ``"satellite": "Sentinel-2 L2A"`` for every
analysis, so a Landsat or custom/drone NDVI product was reported as Sentinel-2 L2A. The
label now comes from the NDVI provenance (source format, else scene id) or is ``null``.
No network: the harness of ``test_analysis_spatial_sampling`` replaces every I/O.
"""

from __future__ import annotations

import copy

import pytest
import vegetation_runtime as vr
from test_analysis_spatial_sampling import FIELD, S2_10M, TENANT, _install, _observation

pytestmark = pytest.mark.unit


def _ndvi_with(**provenance) -> dict:
    obs = _observation(0.7, S2_10M)
    # The fixture scene id ("S2B_FIXTURE") is not a product name, so it names no satellite.
    obs["indicator_product"]["provenance"].update(provenance)
    return obs


async def _satellite(monkeypatch, ndvi: dict):
    _install(monkeypatch, {"ndvi": copy.deepcopy(ndvi)})
    out = await vr.run_analysis(FIELD, TENANT, "2026-10-01", "2026-11-01")
    return out["satellite"]


@pytest.mark.asyncio
async def test_landsat_observation_is_not_reported_as_sentinel2(monkeypatch):
    sat = await _satellite(monkeypatch, _ndvi_with(source_format="landsat8"))
    assert sat == "Landsat 8/9"


@pytest.mark.asyncio
async def test_unknown_source_is_null_not_sentinel2(monkeypatch):
    assert await _satellite(monkeypatch, _ndvi_with(source_format="drone_orthomosaic")) is None
    assert await _satellite(monkeypatch, _ndvi_with()) is None


@pytest.mark.asyncio
async def test_sentinel2_observation_keeps_its_label(monkeypatch):
    by_format = await _satellite(monkeypatch, _ndvi_with(source_format="sentinel2_l2a"))
    by_scene = await _satellite(
        monkeypatch, _ndvi_with(scene_id="S2B_MSIL2A_20261101T074949_N0511_R135_T38PQA")
    )
    assert by_format == by_scene == "Sentinel-2 L2A"
