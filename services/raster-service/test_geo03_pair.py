"""Authenticated field comparison: only the reviewed pair can change the quality verdict."""

import json
from unittest.mock import AsyncMock

import numpy as np
import pytest
import rasterio
import routers.fields as fields
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setenv("RASTER_PAIR_REVIEWS_DIR", str(tmp_path))
    monkeypatch.setattr(fields, "_require_service_token", lambda token: None)
    monkeypatch.setattr(fields, "_require_field_tenant", AsyncMock())
    request = dict(date_a="2026-03-01", date_b="2026-03-11", grid=2)
    grids = {}
    for day, value in [(request["date_a"], 0.6), (request["date_b"], 0.55)]:
        grids[day] = dict(
            field_id="f",
            index="ndvi",
            date=day,
            real_data=True,
            grid=[[value] * 2] * 2,
            cloud_pct=0,
            valid_pixel_ratio=1,
            field_coverage={"valid_pixel_ratio": 1},
            grid_identity=dict(
                crs="EPSG:32638",
                transform=[10, 0, 500000, 0, -10, 1500000],
                geometry_revision=4,
                rows=2,
                cols=2,
            ),
            indicator_product=dict(
                quality_gate_passed=True, provenance=dict(scene_id=day, algorithm_version="v2")
            ),
        )

    async def read(field, index, day, size):
        path = tmp_path / f"{day}.tif"
        with rasterio.open(
            path, "w", driver="GTiff", height=2, width=2, count=1, dtype="float64"
        ) as out:
            out.write(np.array(grids[day]["grid"], dtype="float64"), 1)
        grids[day]["indicator_product"]["provenance"]["source_uri"] = path.as_uri()
        return grids[day]

    monkeypatch.setattr(fields, "_real_field_grid", read)
    app = FastAPI()
    app.include_router(fields.router)
    review = dict(
        evidence_id="lab:pair-123",
        sensor_before="S2A",
        sensor_after="S2A",
        registration_rmse_px=0.1,
        phenology_comparable=True,
        baseline_before="05",
        baseline_after="05",
        processing_level_before="L2A",
        processing_level_after="L2A",
    )
    with TestClient(app) as client:

        def compare(tenant="t", **extra):
            token = fields._REQ_TENANT.set(tenant)
            try:
                reply = client.post("/v1/fields/f/change", json=request | extra)
                assert reply.status_code == 200, reply.text
                return reply.json()
            finally:
                fields._REQ_TENANT.reset(token)

        first = compare(comparison_evidence=review)
        assert first["comparison"]["status"] == "observation_only"
        key = first["comparison"]["pair_sha256"]
        path = tmp_path / f"{key}.json"
        path.write_text(json.dumps(dict(pair_sha256=key, evidence=review)))
        yield compare, grids, path, review


def test_the_requested_index_decides_what_a_fall_means(pair):
    compare, grids, *_ = pair
    for grid in grids.values():
        grid["index"] = "msi"
    fall = {"slight_threshold": 0.04, "index": "msi"}
    assert compare(**fall)["change_grid"] == [[1, 1], [1, 1]]


def test_the_requested_thresholds_judge_the_pair(pair):
    compare, *_ = pair
    assert compare()["change_grid"] == [[0, 0], [0, 0]]
    assert compare(slight_threshold=0.04)["change_grid"] == [[-1, -1], [-1, -1]]
    strict = compare(slight_threshold=0.01, severe_threshold=0.04)
    assert strict["change_grid"] == [[-2, -2], [-2, -2]]


def test_review_is_bound_to_actual_pixels_provenance_tenant_and_dates(pair):
    compare, grids, path, review = pair
    result = compare()
    assert result["comparison"]["status"] == "reported_comparable"
    assert result["comparison"]["reported_evidence"] == review
    assert result["comparison"]["cause_established"] is False
    assert compare("other")["comparison"]["status"] == "observation_only"
    assert compare(date_b="2026-03-01")["comparison"]["status"] == "observation_only"
    before = grids["2026-03-01"]
    before["grid"][0][0] = 0.5
    assert compare()["comparison"]["status"] == "observation_only"
    before["grid"][0][0] = 0.6
    before["indicator_product"]["provenance"]["scene_id"] = "replacement"
    assert compare()["comparison"]["status"] == "observation_only"


@pytest.mark.parametrize(
    "bad", ["missing", "binding", "malformed", "bool_rmse", "phase", "offset", "sensor"]
)
def test_missing_invalid_or_incompatible_review_cannot_upgrade(pair, bad):
    compare, _, path, review = pair
    if bad == "missing":
        path.unlink()
    elif bad == "malformed":
        path.write_bytes(b"not-json")
    else:
        changes = {
            "binding": {},
            "bool_rmse": {"registration_rmse_px": False},
            "phase": {"phenology_comparable": False},
            "offset": {"registration_rmse_px": 0.5},
            "sensor": {"sensor_after": "S1"},
        }
        path.write_text(
            json.dumps(
                dict(
                    pair_sha256="wrong" if bad == "binding" else path.stem,
                    evidence=review | changes[bad],
                )
            )
        )
    result = compare()
    assert result["comparison"]["status"] == "observation_only"
    assert result["stable_pct"] == 100


@pytest.mark.parametrize(
    "a,b,code",
    [
        (0.6, 0.5, -1),
        (0.7, 0.6, -1),
        (0.4, 0.3, -1),
        (0.6, 0.4, -2),
        (0.6, 0.50001, 0),
        (0.5, 0.6, 1),
    ],
)
def test_decimal_thresholds_do_not_depend_on_the_start_value(a, b, code):
    from change_detection import detect_change

    assert detect_change([[a]], [[b]], index="ndvi")["change_grid"] == [[code]]
