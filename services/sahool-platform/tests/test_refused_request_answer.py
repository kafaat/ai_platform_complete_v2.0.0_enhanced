"""A refused request is answered with a 422, also where the number sent cannot be written as JSON.

FastAPI repeats the refused value in its answer. NaN and Infinity have no form in JSON, so the
answer itself failed and the caller read a 500 (lab receipt 2229-v1).
"""

from __future__ import annotations

import json

import pytest
from api import main
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

pytestmark = pytest.mark.unit


class _Reading(BaseModel):
    ndvi: float = Field(ge=-1, le=1, allow_inf_nan=False)


@pytest.fixture
def client():
    """The handler the platform registers, on a route that needs no login."""
    app = FastAPI()
    app.add_exception_handler(
        RequestValidationError, main.app.exception_handlers[RequestValidationError]
    )

    @app.post("/reading")
    async def reading(body: _Reading):
        return body

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_a_number_json_cannot_write_is_refused_with_422(client, number):
    answer = client.post(
        "/reading",
        content=f'{{"ndvi": {number}}}',
        headers={"content-type": "application/json"},
    )
    assert answer.status_code == 422, answer.text
    (error,) = json.loads(answer.text, parse_constant=pytest.fail)["detail"]
    assert set(error) == {"type", "loc", "msg"}
    assert error["type"] == "finite_number"
    assert error["loc"] == ["body", "ndvi"]


def test_other_refusals_keep_the_answer_they_had(client):
    answer = client.post("/reading", json={"ndvi": 2})
    assert answer.status_code == 422
    (error,) = answer.json()["detail"]
    assert error["type"] == "less_than_equal"
    assert error["input"] == 2
    assert error["ctx"] == {"le": 1.0}


def test_a_value_nested_too_deep_to_repeat_is_refused_with_422(client):
    answer = client.post(
        "/reading",
        content='{"ndvi": ' + "[" * 3000 + "]" * 3000 + "}",
        headers={"content-type": "application/json"},
    )
    assert answer.status_code == 422, answer.text
    (error,) = answer.json()["detail"]
    assert (error["type"], error["loc"]) == ("float_type", ["body", "ndvi"])
