"""RS-F03: NDVI-only classes are canopy greenness, not an agronomic health verdict.

Measured defect at 435be0f6: GET /v1/ndvi/current returned ``critical``/"حرج"/score 10
for NDVI 0.1 identically for establishment, vegetative and harvested fields, and
/v1/all_fields used the same classifier. No crop stage, season or expected-harvest
context reaches vegetation-analysis-service, so it must abstain from a health verdict
and say the class is greenness only — keeping the legacy keys consumers read.
"""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import main  # noqa: E402
from routers import analysis  # noqa: E402

pytestmark = pytest.mark.unit

LEGACY_KEYS = {"status", "label_ar", "color", "score", "basis"}


def _wire(monkeypatch, field: dict, value: float):
    async def load_field(field_id, tenant_id, user_bearer=None):
        return dict(field, id=field_id)

    async def observed(field_id, tenant_id):
        return {"value": value, "observed_at": "2026-11-01", "scene_id": "S2B_FIXTURE"}, None

    async def catalog(tenant_id):
        return [dict(field, id="f1")]

    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": "t1"})
    monkeypatch.setattr(main, "_tenant_from_claims", lambda claims: "t1")
    monkeypatch.setattr(main, "load_field", load_field)
    monkeypatch.setattr(main, "_current_ndvi_from_raster", observed)
    monkeypatch.setattr(main, "list_fields_from_platform", catalog)


def _assert_greenness_only(cls: dict):
    assert LEGACY_KEYS <= set(cls), "legacy consumer keys must stay"
    assert cls["semantics"] == "canopy_greenness"
    assert cls["agronomic_health"] is None
    assert cls["agronomic_health_assessed"] is False
    assert cls["phenology_context"] == "unavailable"
    assert cls["label_ar"] != "حرج", "an NDVI-only band must not read as a health verdict"


@pytest.mark.parametrize("stage", ["establishment", "vegetative", "harvested"])
def test_current_ndvi_low_value_abstains_from_health_verdict(monkeypatch, stage):
    _wire(monkeypatch, {"name": "F", "crop": "wheat", "growth_stage": stage}, 0.1)

    body = asyncio.run(analysis.current_ndvi("f1", token=None))

    _assert_greenness_only(body["classification"])
    assert body["classification"]["status"] == "critical"  # greenness band, kept for consumers


def test_all_fields_health_is_greenness_only(monkeypatch):
    _wire(monkeypatch, {"name": "F", "crop": "wheat"}, 0.1)

    body = asyncio.run(analysis.all_fields(token=None))

    row = body["fields"][0]
    _assert_greenness_only(row["health"])
    assert row["status"] == row["health"]["status"]


def test_dense_canopy_band_unchanged_positive_control(monkeypatch):
    _wire(monkeypatch, {"name": "F", "crop": "wheat"}, 0.86)

    cls = asyncio.run(analysis.current_ndvi("f1", token=None))["classification"]

    assert cls["status"] == "excellent" and cls["score"] == 95
    _assert_greenness_only(cls)


def test_analyze_class_with_moisture_index_is_not_a_health_verdict():
    cls = main._health_classification(0.86, 0.1)
    assert cls["status"] == "excellent"
    assert cls["agronomic_health"] is None and cls["agronomic_health_assessed"] is False
