"""Validation errors outside the timeseries router must stay JSON-safe.

FastAPI's default 422 body echoes each error's ``input``. When the request body
carries a raw JSON NaN/Infinity, encoding that error body fails and the client
gets a 500 instead of a 422. Exercise the real analysis router (change detection
and SAR moisture events) with raw JSON text; no provider or database is used.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

SERVICE_DIR = Path(__file__).resolve().parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from routers import analysis  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(analysis.router)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _post(client, path, body):
    # Raw text keeps the nonstandard NaN token that the JSON parser accepts.
    return client.post(
        path,
        content=json.dumps(body),
        headers={"Content-Type": "application/json", "X-Agent-Token": "unused"},
    )


def _identity(transform):
    return {
        "crs": "EPSG:32638",
        "transform": transform,
        "geometry_revision": 1,
        "rows": 1,
        "cols": 2,
    }


def _change_body(transform):
    return {
        "field_id": "field-1",
        "date_before": "2026-01-01",
        "date_after": "2026-02-01",
        "grid_before": [[0.1, 0.2]],
        "grid_after": [[0.2, 0.3]],
        "grid_before_identity": _identity(transform),
        "grid_after_identity": _identity([10.0, 0.0, 400000.0, 0.0, -10.0, 1770000.0]),
    }


def _sar_body(amount_mm):
    return {
        "field_id": "field-1",
        "date": "2026-01-15",
        "mode": "tillage_change_evidence",
        "tillage": {
            "field_geometry": {
                "type": "Polygon",
                "coordinates": [[[45.0, 15.0], [45.1, 15.0], [45.1, 15.1], [45.0, 15.0]]],
            },
            "backscatter_kind": "sigma0_linear",
            "moisture_events": [
                {"date": "2026-01-10", "kind": "rain", "amount_mm": 1.0},
                {"date": "2026-01-12", "kind": "irrigation", "amount_mm": amount_mm},
            ],
        },
    }


def _assert_json_safe_422(response):
    assert response.status_code == 422, response.text
    body = response.json()
    json.dumps(body, allow_nan=False)
    return body["detail"]


def test_change_detect_nan_transform_is_a_serializable_422(client):
    transform = [float("nan"), 0.0, 400000.0, 0.0, -10.0, 1770000.0]
    detail = _assert_json_safe_422(_post(client, "/v1/change/detect", _change_body(transform)))
    assert detail[0]["loc"] == ["body", "grid_before_identity", "transform", 0]


def test_change_detect_ordinary_422_keeps_loc_msg_type(client):
    transform = ["not-a-number", 0.0, 400000.0, 0.0, -10.0, 1770000.0]
    detail = _assert_json_safe_422(_post(client, "/v1/change/detect", _change_body(transform)))
    assert detail == [
        {
            "loc": ["body", "grid_before_identity", "transform", 0],
            "msg": detail[0]["msg"],
            "type": "float_parsing",
        }
    ]
    assert detail[0]["msg"]


def test_change_detect_model_level_error_with_nan_grid_is_a_serializable_422(client):
    # A model-level error echoes the whole body, including a NaN grid cell.
    body = _change_body([10.0, 0.0, 400000.0, 0.0, -10.0, 1770000.0])
    body["grid_before"] = [[float("nan"), 0.2]]
    body["grid_before_identity"]["crs"] = "EPSG:4326"
    detail = _assert_json_safe_422(_post(client, "/v1/change/detect", body))
    assert detail[0]["loc"] == ["body"]
    assert "change_grid_spatial_identity_mismatch" in detail[0]["msg"]


def test_sar_moisture_event_nan_amount_is_a_serializable_422(client):
    detail = _assert_json_safe_422(_post(client, "/v1/sar/rvi", _sar_body(float("nan"))))
    assert detail[0]["loc"] == ["body", "tillage", "moisture_events", 1, "amount_mm"]


def test_sar_moisture_event_ordinary_422_keeps_loc_msg_type(client):
    detail = _assert_json_safe_422(_post(client, "/v1/sar/rvi", _sar_body(-1.0)))
    assert detail == [
        {
            "loc": ["body", "tillage", "moisture_events", 1, "amount_mm"],
            "msg": detail[0]["msg"],
            "type": "greater_than_equal",
        }
    ]
    assert detail[0]["msg"]


def test_thousands_of_bad_values_are_answered_briefly(client):
    body = _change_body(["x" * 200] * 6) | {"grid_before": [["x"] * 5000]}
    answer = _post(client, "/v1/change/detect", body)
    assert answer.status_code == 422 and len(answer.content) <= 64 * 1024
    assert len(answer.json()["detail"]) == 50
