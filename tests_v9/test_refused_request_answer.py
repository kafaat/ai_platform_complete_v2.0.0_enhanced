"""The shared 422: always writable, always short, and the framework's own where it can be."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel, field_validator

from shared.refused_request import MAX_BYTES, MAX_ERRORS, refused_request
from tests_v9.service_module import load_service_main

pytestmark = pytest.mark.unit


class Asked(BaseModel):
    depth: float
    names: dict[str, int] = {}
    crop: str = ""

    @field_validator("crop")
    @classmethod
    def known(cls, value):
        if value:
            raise ValueError(f"unknown crop {value}")
        return value


def _client(shared: bool) -> TestClient:
    app = FastAPI()
    if shared:
        app.add_exception_handler(RequestValidationError, refused_request)

    @app.post("/")
    def ask(asked: Asked):
        return {}

    return TestClient(app, raise_server_exceptions=False)


def _post(raw: str, shared: bool = True):
    return _client(shared).post("/", content=raw, headers={"Content-Type": "application/json"})


@pytest.mark.parametrize("raw", ['{"depth": "deep"}', "{}", "[1]", '{"names": {"a": "ب"}}', "{"])
def test_an_ordinary_refusal_is_the_frameworks_own(raw):
    ours, framework = _post(raw), _post(raw, shared=False)
    assert ours.status_code == framework.status_code == 422
    assert ours.json() == framework.json()


@pytest.mark.parametrize(
    "raw,loc",
    [
        ('{"depth": [NaN]}', ["body", "depth"]),
        ('{"dep": Infinity}', ["body", "depth"]),
        ('{"depth": ' + "[" * 1500 + "]" * 1500 + "}", ["body", "depth"]),
        ('{"depth": "\\ud800"}', ["body", "depth"]),
    ],
    ids=["NaN", "Infinity beside", "deep", "half a pair"],
)
def test_a_value_that_cannot_be_repeated_is_left_out(raw, loc):
    assert _post(raw, shared=False).status_code == 500, "the framework's answer broke here"
    answer = _post(raw)
    assert answer.status_code == 422
    assert answer.headers["content-type"] == "application/json"
    [fault] = json.loads(answer.content)["detail"]
    assert fault["loc"] == loc and set(fault) == {"type", "loc", "msg"}


@pytest.mark.parametrize("value", ["true-ish", float("nan")])
def test_thousands_of_faults_are_not_all_told(value):
    names = {f"n{n}": value for n in range(2000)}
    answer = _post(json.dumps({"depth": 1, "names": names}))
    assert answer.status_code == 422 and len(answer.json()["detail"]) == MAX_ERRORS == 50


@pytest.mark.parametrize(
    "asked",
    [
        # Each fault repeats the whole body.
        {"names": {f"n{n}": "x" for n in range(60)}, "crop": "c" * 40_000},
        {"depth": 1, "names": {"n" * 60_000 + str(n): "x" for n in range(60)}},
        {"depth": 1, "crop": "c" * 100_000},
    ],
    ids=["a long value", "long names", "a message that quotes"],
)
def test_the_answer_is_short_whatever_was_sent(asked):
    raw = json.dumps(asked)
    assert len(_post(raw, shared=False).content) > MAX_BYTES, "the framework's answer is long here"
    answer = _post(raw)
    assert answer.status_code == 422 and len(answer.content) <= MAX_BYTES
    assert answer.json()["detail"][0]["loc"][0] == "body"


def test_a_message_that_quotes_half_a_pair_is_written_too():
    fault = {"type": "value_error", "loc": ("body", "\ud800"), "msg": "unknown \ud800", "input": 1}
    answer = asyncio.run(refused_request(None, RequestValidationError([fault])))
    assert answer.status_code == 422
    told = {"type": "value_error", "loc": ["body", "?"], "msg": "unknown ?"}
    assert json.loads(answer.body) == {"detail": [told]}


@pytest.mark.parametrize("service", ["field-management-service", "weather-service"])
def test_the_service_answers_with_it(service):
    main = load_service_main(f"services/{service}", required_attrs=("app",))
    assert main.app.exception_handlers[RequestValidationError] is refused_request
