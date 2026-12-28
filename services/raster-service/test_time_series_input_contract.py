"""F03: malformed observations must not become trends or unserializable responses.

Exercise the registered routes with real service-token verification and the pure
builders. No imagery provider, database or production application startup is used.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

SERVICE_DIR = Path(__file__).resolve().parent
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import raster_settings  # noqa: E402
import time_series as ts  # noqa: E402
from raster_api_models import TimeSeriesAnalyzeRequest  # noqa: E402
from routers import timeseries_routes  # noqa: E402

pytestmark = pytest.mark.unit

INVALID_VALUES = [
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="infinity"),
    pytest.param(float("-inf"), id="negative-infinity"),
    pytest.param("NaN", id="nan-string"),
    pytest.param("Infinity", id="infinity-string"),
    pytest.param("-Inf", id="negative-infinity-string"),
    pytest.param("not-a-number", id="nonnumeric-string"),
    pytest.param(True, id="true"),
    pytest.param(False, id="false"),
]
INVALID_DATES = ["2026-02-31", "2025-02-29T12:00:00Z", "2026-03-01T25:00:00", "2026-02", True]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(raster_settings, "AGENT_TOKEN", "timeseries-test-token")
    app = FastAPI()
    app.include_router(timeseries_routes.router)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _post(client, endpoint, scenes, **extra):
    # Sending raw text also exercises nonstandard NaN/Infinity accepted by the
    # JSON parser; the error response itself must still be valid JSON.
    return client.post(
        f"/v1/imagery/timeseries/{endpoint}",
        content=json.dumps({"scene_values": scenes, **extra}),
        headers={"Content-Type": "application/json", "X-Agent-Token": "timeseries-test-token"},
    )


@pytest.mark.parametrize("value", INVALID_VALUES)
def test_request_rejects_nonfinite_boolean_and_nonnumeric_values(value):
    with pytest.raises(ValidationError):
        TimeSeriesAnalyzeRequest(scene_values=[{"datetime": "2026-01-15", "mean": value}])


@pytest.mark.parametrize("day", INVALID_DATES)
def test_request_rejects_present_invalid_dates(day):
    with pytest.raises(ValidationError):
        TimeSeriesAnalyzeRequest(scene_values=[{"date": day, "mean": 0.4}])


def test_an_invalid_supplied_date_alias_is_not_hidden_by_datetime_precedence():
    scenes = [{"datetime": "2026-01-15", "date": "2026-02-31", "mean": 0.4}]
    with pytest.raises(ValidationError):
        TimeSeriesAnalyzeRequest(scene_values=scenes)


def test_direct_builder_also_rejects_an_invalid_supplied_date_alias():
    with pytest.raises(ValueError):
        ts.build_time_series([{"datetime": "2026-01-15", "date": "2026-02-31", "mean": 0.4}])


def test_request_model_stays_usable_without_service_imports(tmp_path):
    probe = """
import importlib.util, sys
from pydantic import ValidationError
spec = importlib.util.spec_from_file_location("isolated_models", sys.argv[1])
models = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = models
spec.loader.exec_module(models)
scenes = [{"date": "2024-02-29", "mean": "31.5", "scene_id": "A"}]
assert models.TimeSeriesAnalyzeRequest(scene_values=scenes).scene_values == scenes
for bad in [{"date": "2026-02-31", "mean": 0.4}, {"date": "2026-01-15", "mean": "NaN"}]:
    try:
        models.TimeSeriesAnalyzeRequest(scene_values=[bad])
    except ValidationError:
        pass
    else:
        raise AssertionError("invalid scene accepted")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", probe, str(SERVICE_DIR / "raster_api_models.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("endpoint", ["analyze", "parallel"])
@pytest.mark.parametrize("value", INVALID_VALUES)
def test_invalid_values_return_a_serializable_422(client, endpoint, value):
    response = _post(client, endpoint, [{"datetime": "2026-01-15", "mean": value}])
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["detail"]
    json.dumps(body, allow_nan=False)


def test_model_error_location_keeps_the_scene_index():
    scenes = [{"date": "2026-01-15", "mean": 0.1}] * 3 + [{"date": "2026-04-15", "mean": "x"}]
    with pytest.raises(ValidationError) as caught:
        TimeSeriesAnalyzeRequest(scene_values=scenes)
    assert [error["loc"] for error in caught.value.errors()] == [("scene_values", 3, "mean")]


@pytest.mark.parametrize("endpoint", ["analyze", "parallel"])
@pytest.mark.parametrize(
    "bad,field",
    [({"datetime": "2026-01-15", "mean": float("nan")}, "mean"), ({"date": "2026-02-31"}, "date")],
)
def test_422_location_names_the_offending_scene_index(client, endpoint, bad, field):
    scenes = [{"date": "2026-01-15", "mean": 0.1}] * 3 + [bad]
    response = _post(client, endpoint, scenes)
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert [error["loc"] for error in detail] == [["body", "scene_values", 3, field]]
    assert all(set(error) == {"loc", "msg", "type"} for error in detail)


@pytest.mark.parametrize("endpoint", ["analyze", "parallel"])
def test_impossible_date_never_enters_a_monthly_trend(client, endpoint):
    response = _post(client, endpoint, [{"datetime": "2026-02-31", "mean": 0.4}])
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("endpoint", ["analyze", "parallel"])
def test_valid_generic_values_and_missing_observations_keep_their_contract(client, endpoint):
    scenes = [
        {"date": "2024-02-29", "mean": "-4.5", "scene_id": "A", "quality": {"valid": True}},
        {"datetime": "2024-04-01T10:00:00+03:00", "date": "2020-01-01", "mean": 5.5},
        {"datetime": "2024-04-10", "mean": None},
        {"datetime": "2024-05-01"},
        {"mean": 42.0},
        {"datetime": "", "date": None, "mean": 0.0},
        {},
    ]
    request = TimeSeriesAnalyzeRequest(scene_values=scenes)
    assert request.scene_values == scenes  # extra provenance and original values survive validation
    response = _post(client, endpoint, scenes)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["scenes_used"] == 2
    assert [m["month"] for m in result["monthly_composite"]] == ["2024-02", "2024-04"]
    assert [m["median"] for m in result["monthly_composite"]] == [-4.5, 5.5]
    assert result["trend"]["slope"] == 5.0
    assert result["trend"]["slope_unit"] == "index_per_month"
    if endpoint == "parallel":
        assert result["scenes_failed"] == 0
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("endpoint", ["analyze", "parallel"])
@pytest.mark.parametrize(
    ("index", "judged"),
    [("ndvi", "improving"), ("salinity", "declining"), (None, "context_dependent")],
)
def test_the_caller_says_what_its_figures_are_of(client, endpoint, index, judged):
    scenes = [{"date": "2026-01-15", "mean": 0.05}, {"date": "2026-02-15", "mean": 0.4}]
    trend = _post(client, endpoint, scenes, index=index).json()["trend"]
    assert (trend["movement"], trend["direction"], trend["index"]) == ("rising", judged, index)


@pytest.mark.parametrize("endpoint", ["analyze", "parallel"])
def test_an_empty_series_remains_insufficient(client, endpoint):
    response = _post(client, endpoint, [])
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["scenes_used"] == 0
    assert result["trend"]["direction"] == "insufficient_data"
    assert result["monthly_composite"] == []


@pytest.mark.parametrize("endpoint", ["analyze", "parallel"])
def test_validation_error_wrapper_preserves_authentication_failures(client, endpoint):
    response = client.post(
        f"/v1/imagery/timeseries/{endpoint}",
        json={"scene_values": [{"datetime": "2026-01-15", "mean": 0.4}]},
        headers={"X-Agent-Token": "wrong-token"},
    )
    assert response.status_code == 401


def test_validation_error_wrapper_does_not_relabel_processing_failures(client, monkeypatch):
    # Fault injection at the calculation boundary; the router and error handling
    # remain real. An internal failure is not a malformed-client-input response.
    def broken_calculation(*args, **kwargs):
        raise RuntimeError("calculation failed")

    monkeypatch.setattr(ts, "build_time_series", broken_calculation)
    response = _post(client, "analyze", [{"datetime": "2026-01-15", "mean": 0.4}])
    assert response.status_code == 500


@pytest.mark.parametrize("value", INVALID_VALUES)
def test_direct_builder_rejects_invalid_values_before_statistics(value):
    with pytest.raises(ValueError):
        ts.build_time_series([{"datetime": "2026-01-15", "mean": value}])


@pytest.mark.parametrize("day", INVALID_DATES)
def test_direct_builder_rejects_a_present_invalid_date(day):
    with pytest.raises(ValueError):
        ts.build_time_series([{"datetime": day, "mean": 0.4}])


def test_a_custom_value_key_keeps_generic_values_and_skips_missing_data():
    result = ts.build_time_series(
        [{"date": "2026-01-15", "lst": "31.5"}, {"date": "2026-04-15", "lst": 34.5}, {"lst": None}],
        value_key="lst",
    )
    assert result["scenes_used"] == 2
    assert result["trend"]["slope"] == 1.0


def test_serial_processor_output_is_validated_too():
    with pytest.raises(ValueError):
        ts.build_time_series([{"date": "2026-01-15"}], process_scene=lambda _: float("nan"))


async def test_parallel_invalid_results_are_counted_and_never_reach_the_trend():
    scenes = [
        {"date": "2026-01-15", "value": 10.0},
        {"date": "2026-02-15", "value": float("nan")},
        {"date": "2026-02-31", "value": 500.0},
        {"date": "2026-03-15", "value": True},
        {"date": "2026-03-16", "value": "not-a-number"},
        {"date": "2026-04-15", "value": "16.0"},
        {"date": "2026-05-15", "value": None},
        {"value": 20.0},
    ]

    async def process(scene):
        return scene.get("value")

    result = await ts.build_time_series_parallel(scenes, process)
    assert result["scenes_used"] == 2
    assert result["scenes_failed"] == 4
    assert result["trend"]["slope"] == 2.0
    assert [m["month"] for m in result["monthly_composite"]] == ["2026-01", "2026-04"]
    json.dumps(result, allow_nan=False)
