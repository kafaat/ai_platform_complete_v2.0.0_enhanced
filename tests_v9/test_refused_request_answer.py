"""The shared 422: always writable, always short, and the framework's own where it can be."""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel

from shared.refused_request import MAX_ERRORS, refused_request

pytestmark = pytest.mark.unit


class Asked(BaseModel):
    depth: float
    names: dict[str, int] = {}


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
