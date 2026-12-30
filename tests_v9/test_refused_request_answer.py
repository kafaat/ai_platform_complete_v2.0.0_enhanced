"""The shared 422: always writable, always short, and the framework's own where it can be."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel, field_validator

from shared.refused_request import MAX_BYTES, MAX_ERRORS, refused_request, short_faults

ROOT = Path(__file__).resolve().parents[1]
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
        # A missing value repeats the whole body.
        {"names": {f"n{n}": "x" for n in range(60)}, "note": "c" * 70_000},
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


def test_a_short_answer_still_names_no_more_faults_than_the_limit():
    names = {f"n{n}": "x" for n in range(MAX_ERRORS + 10)}
    raw = json.dumps({"depth": 1, "names": names})
    assert len(_post(raw, shared=False).content) < MAX_BYTES, "short enough without the byte limit"
    assert len(_post(raw).json()["detail"]) == MAX_ERRORS


@pytest.mark.parametrize("letter", ["a", "ب", "🌾", "\x01"])
@pytest.mark.parametrize("steps", [3, 20, 300])
def test_the_paths_do_not_make_it_long(letter, steps):
    """Two bytes sent can be six bytes answered, once for each fault and each step of its path."""
    names = tuple(letter * 300 + str(n) for n in range(steps))
    faults = [{"type": "t", "loc": ("body", *names, n), "msg": letter * 300} for n in range(60)]
    told = short_faults(faults)
    assert len(JSONResponse({"detail": told}).body) <= MAX_BYTES
    assert 1 <= len(told) <= MAX_ERRORS and told[0]["loc"][:2] == ["body", letter * 200]


def test_a_message_that_quotes_half_a_pair_is_written_too():
    fault = {"type": "value_error", "loc": ("body", "\ud800"), "msg": "unknown \ud800", "input": 1}
    answer = asyncio.run(refused_request(None, RequestValidationError([fault])))
    assert answer.status_code == 422
    told = {"type": "value_error", "loc": ["body", "?"], "msg": "unknown ?"}
    assert json.loads(answer.body) == {"detail": [told]}


# Each service in a process of its own: several name their modules alike (``agronomic_context``), and
# one loaded here would answer in the place of another's in the tests that come after.
_HANDLER = """
import importlib, sys
import pytest
from fastapi.exceptions import RequestValidationError
from tests_v9.service_module import load_service_main
service = sys.argv[1]
try:
    if service == "ai_agronomist":  # it is a package
        main = importlib.import_module("services.ai_agronomist.main")
    else:
        main = load_service_main(f"services/{service}", required_attrs=("app",))
except pytest.skip.Exception as missing:
    print("skipped:", missing)
else:
    found = main.app.exception_handlers[RequestValidationError]
    print(found.__module__, found.__name__)
"""


@pytest.mark.parametrize(
    "service",
    [
        "actuator-service",
        "ai_agronomist",
        "auth",
        "decision-service",
        "field-management-service",
        "indicators-service",
        "raster-service",
        "scout-ingest-service",
        "soil-service",
        "vegetation-analysis-service",
        "weather-service",
    ],
)
def test_the_service_answers_with_it(service):
    env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}
    command = [sys.executable, "-c", _HANDLER, service]
    said = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    told = (said.stdout.splitlines() or [""])[-1]
    if told.startswith("skipped:"):
        pytest.skip(told)
    assert told == "shared.refused_request refused_request", said.stderr[-2000:]
