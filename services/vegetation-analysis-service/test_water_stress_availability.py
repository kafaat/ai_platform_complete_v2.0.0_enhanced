"""RS-F02: missing NDMI/MSI makes water_stress unavailable — not a 0.5 that acts.

Measured defect at 435be0f6: with only NDVI=0.86 observed (real-only mode),
``run_analysis`` returned water_stress=0.5 with ``provenance.inputs=[]`` and the NDVI
quality 0.9, downgraded health from excellent to fair/55, emitted an Arabic advisory
"moderate water stress derived from observed NDMI/MSI", and published
``water_stress=0.5`` in the satellite event. No network: the publisher is replaced.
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
FIELD = "fld_water_stress"


def _observation(mean: float, quality: float) -> dict:
    return {
        "stats": {"mean": mean},
        "indicator_product": {
            "source": "raster-service",
            "quality_score": quality,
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


def _install(monkeypatch, observations: dict) -> list[dict]:
    published: list[dict] = []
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
        published.append(dict(indices))
        return {"published": False, "reason": "test_capture", "event_id": kwargs["event_id"]}

    monkeypatch.setattr(vr, "load_field", _field)
    monkeypatch.setattr(vr, "_canonical_observation_bundle_from_indicators", _canonical)
    monkeypatch.setattr(vr, "_publish_analysis", _publish)
    monkeypatch.setattr(vr, "VEGETATION_CANONICAL_SHADOW", False)
    monkeypatch.setattr(vr, "VEGETATION_EVIDENCE_PUSH_ENABLED", False)
    monkeypatch.setattr(vr, "VEGETATION_REAL_ONLY", True)
    return published


@pytest.mark.asyncio
async def test_ndvi_only_analysis_reports_water_stress_unavailable(monkeypatch):
    published = _install(monkeypatch, {"ndvi": _observation(0.86, 0.9)})

    out = await vr.run_analysis(FIELD, TENANT, "2026-10-01", "2026-11-01")

    ws = out["indices"]["water_stress"]
    assert ws["value"] is None and ws["available"] is False
    assert ws["quality_score"] is None, "quality was borrowed from NDVI"
    assert ws["provenance"]["inputs"] == []
    # A missing value does not change health: NDVI 0.86 alone is excellent.
    assert out["health"]["status"] == "excellent"
    assert out["health"].get("basis") == "ndvi_only"
    assert not any("NDMI/MSI" in r for r in out["recommendations_ar"])
    assert "water_stress" not in out["quality_gate"]["derived_indices"]
    # ...and never enters the event payload.
    assert published and "water_stress" not in published[0]


@pytest.mark.asyncio
async def test_observed_ndmi_still_yields_water_stress_with_its_own_quality(monkeypatch):
    # Positive control: an observed moisture product (raster name "moisture" -> ndmi).
    published = _install(
        monkeypatch,
        {"ndvi": _observation(0.86, 0.9), "moisture": _observation(-0.2, 0.7)},
    )

    out = await vr.run_analysis(FIELD, TENANT, "2026-10-01", "2026-11-01")

    ws = out["indices"]["water_stress"]
    assert ws["value"] == 0.75  # (0.4 - (-0.2)) / 0.8
    assert ws["quality_score"] == 0.7, "quality must come from NDMI, not NDVI"
    assert ws["provenance"]["inputs"] == ["ndmi"]
    assert "available" not in ws
    assert out["health"]["status"] != "excellent"
    assert any("NDMI/MSI" in r for r in out["recommendations_ar"])
    assert published[0]["water_stress"] == 0.75


def test_recommendations_without_water_stress_emit_no_stress_hypothesis():
    recs = vr._recommendations_ar({"ndvi": 0.86}, {}, "wheat")
    assert not any("إجهاد مائي" in r for r in recs)
