"""Reject invalid agronomic numbers through the real models, routers and kernels.

Only authentication, external ET0 and database transport are substituted. These
tests exercise FastAPI's actual validation/error serialization, including valid
JSON numbers such as 1e309 and non-standard constants accepted by its parser.
"""

from __future__ import annotations

import json
import math
from unittest.mock import AsyncMock

import pytest
from api.calibration_ingest import validate_region_calibration
from api.irrigation_models import FieldIrrigationRequest
from api.irrigation_recommendation_policy import recommend_irrigation
from api.routers import calibration as calibration_route
from api.routers import irrigation_recommendation as irrigation_route
from api.weather_advice import irrigation_advice
from core.canonical_schemas import UserRole, UserSchema
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

_IRRIGATION_BASE = {
    "crop": "wheat",
    "t_min_c": 20.0,
    "t_max_c": 30.0,
    "rain_recent_mm": 0.0,
    "forecast_rain_mm": 0.0,
    "depletion_mm": 60.0,
    "taw_mm": 100.0,
}
_CORE_BASE = {k: v for k, v in _IRRIGATION_BASE.items() if k not in {"t_min_c", "t_max_c"}}
_CORE_BASE["et0_mm"] = 5.0
_IRRIGATION_FIELDS = (
    "rain_recent_mm",
    "forecast_rain_mm",
    "soil_moisture_pct",
    "kc_override",
    "soil_ece",
    "soil_ec_age_days",
    "crop_salt_tolerance_ece",
    "salt_slope_pct",
    "water_ec",
    "irrigation_efficiency",
    "depletion_mm",
    "taw_mm",
    "raw_fraction",
    "water_price_per_m3",
    "yield_value_per_ha",
)
_CALIBRATION_FIELDS = (
    "raw_fraction",
    "root_depth_m",
    "kc_dyn_min",
    "kc_dyn_max",
    "forecast_infiltration",
    "yield_uncertainty",
    "price_uncertainty",
)
_BAD_JSON_NUMBERS = (
    '"NaN"',
    '"Infinity"',
    '"-Infinity"',
    '"1e309"',
    "1e309",
    "NaN",
    "Infinity",
    "-Infinity",
    "true",
    "false",
)
_BAD_CORE_NUMBERS = [float("nan"), float("inf"), -float("inf"), True, False, 10**400]
_UPTAKE = {"initial": 0.1, "development": 0.2, "mid": 0.5, "late": 0.2}


def _raw_body(payload, field, literal):
    payload = {**payload, field: "__numeric_test_literal__"}
    return json.dumps(payload).replace('"__numeric_test_literal__"', literal)


def _strict_json(response):
    def reject_constant(value):
        raise AssertionError(f"Response contains non-JSON numeric constant {value}")

    return json.loads(response.text, parse_constant=reject_constant)


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(irrigation_route.router)
    app.include_router(calibration_route.router)
    user = UserSchema(
        user_id="numeric-test",
        tenant_id="numeric-test-tenant",
        role=UserRole.OWNER,
        name_ar="اختبار",
    )
    app.dependency_overrides[irrigation_route.get_current_user] = lambda: user
    engine = AsyncMock(return_value={"et0_mm": 5.0, "method": "fixture", "unit": "mm/day"})
    monkeypatch.setattr(irrigation_route, "_engine_et0", engine)
    db_calls = []

    def forbid_database(*args, **kwargs):
        db_calls.append((args, kwargs))
        raise AssertionError("Invalid numeric input reached persistence")

    monkeypatch.setattr(calibration_route, "tenant_connection", forbid_database)
    monkeypatch.setattr(irrigation_route, "tenant_connection", forbid_database)
    with TestClient(app, raise_server_exceptions=False) as http:
        yield http, engine, db_calls


@pytest.mark.parametrize("field", _IRRIGATION_FIELDS)
@pytest.mark.parametrize("literal", _BAD_JSON_NUMBERS)
def test_irrigation_http_rejects_invalid_numbers_before_weather(client, field, literal):
    http, engine, db_calls = client
    response = http.post(
        "/api/v1/irrigation-recommendation",
        content=_raw_body(_IRRIGATION_BASE, field, literal),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text
    detail = _strict_json(response)["detail"]
    assert any(field in error["loc"] for error in detail)
    engine.assert_not_awaited()
    assert not db_calls


@pytest.mark.parametrize("field", _CALIBRATION_FIELDS)
@pytest.mark.parametrize("literal", _BAD_JSON_NUMBERS)
@pytest.mark.parametrize("endpoint", ["propose-values", "override"])
def test_calibration_http_rejects_invalid_scalars(client, field, literal, endpoint):
    http, _, db_calls = client
    response = http.post(
        f"/api/v1/calibration/sanaa/{endpoint}",
        content=_raw_body({"source_ar": "synthetic fixture"}, field, literal),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert any(field in error["loc"] for error in _strict_json(response)["detail"])
    assert not db_calls


@pytest.mark.parametrize("phase", list(_UPTAKE))
@pytest.mark.parametrize("literal", _BAD_JSON_NUMBERS)
@pytest.mark.parametrize("endpoint", ["propose-values", "override"])
def test_calibration_http_rejects_invalid_nested_uptake(client, phase, literal, endpoint):
    http, _, db_calls = client
    uptake = _raw_body(_UPTAKE, phase, literal)
    body = '{"source_ar":"synthetic fixture","uptake_fractions":' + uptake + "}"
    response = http.post(
        f"/api/v1/calibration/sanaa/{endpoint}",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert any(
        "uptake_fractions" in error["loc"] and phase in error["loc"]
        for error in _strict_json(response)["detail"]
    )
    assert not db_calls


@pytest.mark.parametrize(
    "field",
    [
        "root_depth_m",
        "rain_recent_mm",
        "forecast_rain_mm",
        "water_price_per_m3",
        "yield_value_per_ha",
    ],
)
@pytest.mark.parametrize("literal", _BAD_JSON_NUMBERS)
def test_field_http_rejects_invalid_numbers_before_field_read(client, field, literal):
    http, engine, db_calls = client
    response = http.post(
        "/api/v1/fields/fixture-field/irrigation-recommendation",
        content=_raw_body({}, field, literal),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text
    assert any(field in error["loc"] for error in _strict_json(response)["detail"])
    engine.assert_not_awaited()
    assert not db_calls


@pytest.mark.parametrize("field", [*_IRRIGATION_FIELDS, "et0_mm", "ec_max_age_days"])
@pytest.mark.parametrize("value", _BAD_CORE_NUMBERS)
def test_irrigation_kernel_rejects_invalid_numbers_without_http(field, value):
    with pytest.raises(ValueError, match=field):
        recommend_irrigation(**{**_CORE_BASE, field: value})


@pytest.mark.parametrize(
    "field",
    [
        "et0_mm",
        "rain_recent_mm",
        "forecast_rain_mm",
        "soil_moisture_pct",
        "kc_override",
        "soil_ece",
        "crop_salt_tolerance_ece",
        "salt_slope_pct",
    ],
)
@pytest.mark.parametrize("value", _BAD_CORE_NUMBERS)
def test_advice_kernel_rejects_invalid_numbers_without_http(field, value):
    with pytest.raises(ValueError, match=field):
        irrigation_advice(**{"et0_mm": 5.0, "crop": "wheat", field: value})


@pytest.mark.parametrize("field", _CALIBRATION_FIELDS)
@pytest.mark.parametrize("value", _BAD_CORE_NUMBERS)
def test_calibration_kernel_rejects_invalid_scalars_without_http(field, value):
    result = validate_region_calibration("sanaa", {field: value}, source_ar="fixture")
    assert not result["accepted"] and not result["override_block"]
    assert result["ready_to_persist"] is False and result["validated"] is False
    assert result["calibrated"] is False
    assert result["rejected"][0]["field"] == field
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("phase", list(_UPTAKE))
@pytest.mark.parametrize("value", _BAD_CORE_NUMBERS)
def test_calibration_kernel_rejects_invalid_uptake_before_sum(phase, value):
    result = validate_region_calibration(
        "sanaa", {"uptake_fractions": {**_UPTAKE, phase: value}}, source_ar="fixture"
    )
    assert not result["accepted"] and not result["ready_to_persist"]
    assert not result["validated"] and not result["calibrated"]
    assert result["rejected"][0]["field"] == "uptake_fractions"
    json.dumps(result, allow_nan=False)


def test_calibration_rejected_nested_unknown_field_remains_json_safe():
    result = validate_region_calibration("sanaa", {"unknown": {"nested": [float("nan")]}})
    assert not result["ready_to_persist"] and not result["accepted"]
    json.dumps(result, allow_nan=False)


def test_finite_irrigation_preserves_trigger_and_forecast_hold(client):
    http, _, _ = client
    dry = http.post("/api/v1/irrigation-recommendation", json=_IRRIGATION_BASE)
    assert dry.status_code == 200
    assert _strict_json(dry)["should_irrigate"] is True
    assert dry.json()["target_refill_mm"] == 48.0
    wet = http.post(
        "/api/v1/irrigation-recommendation",
        json={
            **_IRRIGATION_BASE,
            "forecast_rain_mm": "25.0",
            "depletion_mm": "60",
            "taw_mm": "100.0",
            "rain_recent_mm": "0.0",
            "soil_ec_age_days": "2",
        },
    )
    assert wet.status_code == 200
    assert _strict_json(wet)["forecast_hold"] is True
    assert wet.json()["should_irrigate"] is None and wet.json()["target_refill_mm"] is None


@pytest.mark.parametrize("field", ["rain_recent_mm", "forecast_rain_mm"])
@pytest.mark.parametrize("omitted", [True, False])
def test_missing_or_null_rain_keeps_existing_503_contract(client, field, omitted):
    http, engine, _ = client
    body = {**_IRRIGATION_BASE, field: None}
    if omitted:
        del body[field]
    response = http.post("/api/v1/irrigation-recommendation", json=body)
    assert response.status_code == 503
    _strict_json(response)
    engine.assert_not_awaited()


def test_optional_nulls_and_finite_numeric_strings_keep_calibration_contract(client):
    http, _, _ = client
    response = http.post(
        "/api/v1/calibration/sanaa/propose-values",
        json={
            "raw_fraction": "0.5",
            "root_depth_m": None,
            "uptake_fractions": {k: str(v) for k, v in _UPTAKE.items()},
            "source_ar": "synthetic fixture",
        },
    )
    assert response.status_code == 200
    result = _strict_json(response)
    assert result["accepted"] == {"raw_fraction": 0.5, "uptake_fractions": _UPTAKE}
    assert result["ready_to_persist"] is True and result["validated"] is True
    assert result["calibrated"] is False
    assert FieldIrrigationRequest(root_depth_m="1.2").root_depth_m == 1.2
    assert FieldIrrigationRequest(root_depth_m=None).root_depth_m is None


@pytest.mark.parametrize(
    "field,lower,upper,open_lower",
    [
        ("raw_fraction", 0.30, 0.70, False),
        ("root_depth_m", 0.0, 3.0, True),
        ("kc_dyn_min", 0.10, 0.50, False),
        ("kc_dyn_max", 0.80, 1.50, False),
        ("forecast_infiltration", 0.0, 1.0, False),
        ("yield_uncertainty", 0.0, 1.0, False),
        ("price_uncertainty", 0.0, 1.0, False),
    ],
)
def test_existing_calibration_bounds_are_unchanged(field, lower, upper, open_lower):
    for value, accepted in [
        (lower, not open_lower),
        (upper, True),
        (math.nextafter(lower, -math.inf), False),
        (math.nextafter(lower, math.inf), True),
        (math.nextafter(upper, math.inf), False),
    ]:
        result = validate_region_calibration("sanaa", {field: value})
        assert bool(result["accepted"]) is accepted


def test_overflowing_calculation_never_returns_infinite_recommendation(client):
    with pytest.raises(ValueError):
        irrigation_advice(et0_mm=1e308, crop="wheat", kc_override=1e308)
    http, _, _ = client
    response = http.post(
        "/api/v1/irrigation-recommendation", json={**_IRRIGATION_BASE, "kc_override": 1e308}
    )
    assert response.status_code == 422, response.text
    _strict_json(response)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True])
def test_invalid_et0_provider_result_is_dependency_failure(client, value):
    http, engine, _ = client
    engine.return_value = {"et0_mm": value, "method": "fixture", "unit": "mm/day"}
    response = http.post("/api/v1/irrigation-recommendation", json=_IRRIGATION_BASE)
    assert response.status_code == 503, response.text
    _strict_json(response)


@pytest.mark.parametrize(
    "path,body",
    [
        ("/api/v1/irrigation-recommendation", '{"unknown":1e309}'),
        ("/api/v1/irrigation-recommendation", "[1e309]"),
        ("/api/v1/calibration/sanaa/propose-values", "[1e309]"),
        ("/api/v1/calibration/sanaa/propose-values", '{"uptake_fractions":[1e309]}'),
        ("/api/v1/calibration/sanaa/override", '{"root_depth_m":{"invalid":1e309}}'),
    ],
)
def test_invalid_container_errors_do_not_echo_nonfinite_json(client, path, body):
    http, engine, db_calls = client
    response = http.post(path, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422, response.text
    assert _strict_json(response)["detail"]
    engine.assert_not_awaited()
    assert not db_calls
