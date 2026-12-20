"""Reported comparison quality is distinct from pixel classification and attribution."""

import pytest
from change_detection import detect_change
from pydantic import ValidationError
from raster_api_models import ChangeDetectRequest

pytestmark = pytest.mark.unit

PAIR = {
    "evidence_id": "pair1",
    "sensor_before": "S2",
    "sensor_after": "S2",
    "baseline_before": "05",
    "baseline_after": "05",
    "processing_level_before": "L2A",
    "processing_level_after": "L2A",
    "registration_rmse_px": 0.2,
    "phenology_comparable": True,
}


def _request(**overrides):
    return ChangeDetectRequest(
        field_id="f",
        date_before="2026-03-10",
        date_after="2026-03-20",
        grid_before=[[0.8, 0.8]],
        grid_after=[[0.8, 0.2]],
        comparison_evidence={**PAIR, **overrides},
    )


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"evidence_id": "unavailable"}, "comparison_reference_missing"),
        ({"registration_rmse_px": 0.5}, "registration_unconfirmed"),
        ({"sensor_after": "S1"}, "sensor_not_comparable"),
        ({"baseline_after": "04"}, "baseline_not_comparable"),
        ({"processing_level_after": "L1C"}, "processing_level_not_comparable"),
        ({"phenology_comparable": False}, "phenology_not_comparable"),
        ({"sensor_before": "unknown", "sensor_after": "unknown"}, "sensor_not_comparable"),
    ],
)
def test_preserve_observation_and_withhold_agronomic_claim(overrides, reason):
    req = _request(**overrides)
    out = detect_change(
        req.grid_before, req.grid_after, comparison_evidence=req.comparison_evidence.model_dump()
    )
    assert out["delta_grid"] == [[0.0, -0.6]]
    assert out["comparison"]["status"] == "observation_only"
    assert reason in out["comparison"]["reason_codes"]
    assert out["comparison"]["cause_established"] is False
    assert "غير مؤكدة" in out["interpretation_ar"]


@pytest.mark.parametrize(
    "change",
    [
        {"registration_rmse_px": float("nan")},
        {"registration_rmse_px": -1},
        {"registration_rmse_px": True},
        {"phenology_comparable": "yes"},
        {"sensor_after": "  "},
        {"cause_established": True},
    ],
)
def test_bad_evidence_is_rejected(change):
    with pytest.raises(ValidationError):
        _request(**change)


def test_no_claim_when_coverage_or_direction_is_missing():
    for index, value in [("lst", 0.2), ("ndvi", None)]:
        out = detect_change([[0.8]], [[value]], index=index, comparison_evidence=PAIR)
        assert out["comparison"]["status"] == "observation_only"
        assert out["areas"] is None


def test_true_pixel_count_is_used_instead_of_double_rounding():
    out = detect_change([[0.8] * 11], [[0.1] * 4 + [0.8] * 3 + [None] * 4])
    assert out["degraded_grid_pct"] == round(400 / 11, 2)


def test_authenticated_route_preserves_evidence_and_unverified_default(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import analysis

    monkeypatch.setattr(analysis, "AGENT_TOKEN", "test-token")
    app = FastAPI()
    app.include_router(analysis.router)
    identity = {
        "crs": "EPSG:32638",
        "transform": [10, 0, 100, 0, -10, 200],
        "rows": 1,
        "cols": 2,
        "geometry_revision": 1,
    }
    body = _request().model_dump()
    body.update(grid_before_identity=identity, grid_after_identity=identity)
    with TestClient(app, headers={"x-agent-token": "test-token"}) as client:
        response = client.post("/v1/change/detect", json=body)
        assert response.status_code == 200
        comparison = response.json()["comparison"]
        assert comparison["status"] == "reported_comparable"
        assert comparison["reported_evidence"] == PAIR
        assert comparison["cause_established"] is False
        body.pop("comparison_evidence")
        raw = client.post("/v1/change/detect", json=body).json()
        assert raw["comparison"]["status"] == "observation_only"
        assert raw["delta_grid"] == response.json()["delta_grid"]


@pytest.mark.parametrize("end", ["2026-03-10", "2026-03-09", "2026-02-31", "2026-3-11"])
def test_reported_pair_requires_ordered_iso_dates(end):
    with pytest.raises(ValidationError):
        ChangeDetectRequest.model_validate({**_request().model_dump(), "date_after": end})
