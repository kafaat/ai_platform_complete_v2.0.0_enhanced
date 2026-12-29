"""Only the remaining #2233 boundaries. No live provider or shared CI scans."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # noqa: E402
from weather_runtime import Et0ProductRequest, Et0SeriesRequest  # noqa: E402

pytestmark = pytest.mark.unit
ET0 = "/v1/weather/agro/et0"
SERIES = ET0 + "/series"


@pytest.mark.parametrize(
    "model,extra",
    [(Et0ProductRequest, "daily_t_min"), (Et0SeriesRequest, "t_min_c")],
)
def test_c07_undeclared_observation_follows_the_models_extra_policy(model, extra):
    # A recognised name in the shared contract is not necessarily a field on
    # this model. A mutation deleting the cls.model_fields check must fail here.
    assert extra not in model.model_fields
    assert model.model_config.get("extra") in (None, "ignore")
    candidate = model.model_validate({extra: float("nan")})
    assert extra not in candidate.model_fields_set
    assert candidate.model_dump() == model().model_dump()


def _post(path, raw):
    with TestClient(main.app, raise_server_exceptions=False) as client:
        return client.post(path, content=raw, headers={"Content-Type": "application/json"})


@pytest.mark.parametrize(
    "path,raw,loc",
    [
        (ET0, '{"t_max_c":{"n":NaN}}', ["t_max_c"]),
        (ET0, '{"rh_mean_pct":' + '{"n":' * 450 + "1" + "}" * 451, ["rh_mean_pct"]),
        (SERIES, '{"daily_t_min":[0,{"v":{"n":Infinity}}]}', ["daily_t_min", 1]),
        (SERIES, '{"daily_dates":[null,NaN]}', ["daily_dates", 1]),
        (SERIES, '{"daily_dates":[{"day":-Infinity}]}', ["daily_dates", 0]),
        (SERIES, '{"daily_dates":{"bad":Infinity}}', ["daily_dates"]),
        (SERIES, '{"valid_period":{"meta":[{"n":NaN}]}}', ["valid_period"]),
    ],
    ids=[
        "object-nan",
        "deep-object",
        "sample-object",
        "date-nan",
        "date-dict",
        "date-container",
        "unsafe-response-metadata",
    ],
)
def test_weather_owner_refusal_is_json_safe_and_located(path, raw, loc):
    response = _post(path, raw)
    assert response.status_code == 422, response.text[:180]
    assert len(response.content) < 1024
    error = response.json()["detail"][0]
    assert error["loc"] == ["body", *loc] and error["msg"] and error["type"]
    json.dumps(response.json(), allow_nan=False)
    print(path, loc, response.status_code, len(response.content), error["type"])


def test_valid_period_is_preserved_for_a_safe_sparse_series():
    period = {"source": {"name": "sensor-A"}, "days": 2}
    response = _post(
        SERIES,
        json.dumps(
            {
                "valid_period": period,
                "daily_dates": [None, "2026-11-01"],
                "daily_t_min": [None, 12],
                "daily_t_max": [None, 30],
                "lat_deg": 15.5,
            }
        ),
    )
    assert response.status_code == 200
    assert response.json()["valid_period"] == period


def test_sample_object_contract_caps_its_own_errors_across_fields():
    with pytest.raises(ValidationError) as exc:
        Et0SeriesRequest(daily_t_min=[{}] * 49, daily_t_max=[{"bad": 1}] * 2951)
    errors = exc.value.errors()
    assert len(errors) == 50
    assert errors[-1]["loc"] == ("daily_t_max", 0)
    assert all(item["input"] == "object" for item in errors)


def test_ordinary_date_errors_have_a_separate_http_budget():
    # A model's own error count is not a promise about HTTP serialization.
    payload = {"daily_dates": [False] * 3000}
    with pytest.raises(ValidationError) as exc:
        Et0SeriesRequest(**payload)
    assert exc.value.error_count() == 3000
    response = _post(SERIES, json.dumps(payload))
    assert response.status_code == 422
    details = response.json()["detail"]
    assert details[0]["loc"] == ["body", "daily_dates", 0]
    assert details[0]["type"] == "string_type"
    print(
        "date errors: model, HTTP, bytes",
        exc.value.error_count(),
        len(details),
        len(response.content),
    )
    # Only the shared HTTP policy in #2236 promises these bounds.
    try:
        from shared.refused_request import MAX_BYTES, MAX_ERRORS
    except ModuleNotFoundError as exc:
        if exc.name != "shared.refused_request":
            raise
    else:
        assert 0 < len(details) <= MAX_ERRORS
        assert len(response.content) <= MAX_BYTES
