"""The sowing depth route over HTTP: a reference range, never a working depth."""

import pytest
from api.routers import seed
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def ask():
    app = FastAPI()
    app.include_router(seed.router)
    client = TestClient(app, raise_server_exceptions=False)
    return lambda path, **params: client.get(f"/api/v1/seed/{path}", params=params)


@pytest.mark.parametrize("size", ["nan", "inf", "-inf", "1e308", "0", "-1", "100.1", "101"])
def test_a_size_no_seed_has_gets_no_depth(ask, size):
    answer = ask("sowing-depth", seed_size_mm=size)
    assert answer.status_code == 200, answer.text
    assert answer.json()["supported"] is False and "recommended_depth_mm" not in answer.json()


@pytest.mark.parametrize("bad", ["nan", "inf", "-1", "1001"])
def test_an_impossible_moist_layer_is_refused(ask, bad):
    answer = ask("sowing-depth", crop_id="wheat", moisture_from_mm=bad, moisture_to_mm=40)
    assert answer.status_code == 200 and answer.json()["status"] == "invalid_input"


def test_nothing_the_route_answers_may_be_worked_with(ask):
    full = {"moisture_from_mm": 25, "moisture_to_mm": 60, "seedbed_risk": "clear"}
    answer = ask("sowing-depth", crop_id="wheat", **full).json()
    assert answer["candidate_range_mm"] == {"min": 25, "max": 40}
    assert answer["recommended_depth_mm"] is None and answer["operational_eligible"] is False
    for query in ({"seed_size_mm": 4}, {"seed_size_mm": 4, "precision": True}, full, {}):
        assert ask("sowing-depth", **query).json()["operational_eligible"] is False


@pytest.mark.parametrize(
    "temp, humidity, status",
    [("nan", 5, 422), (60, "inf", 422), (60, -500, 422), (60, 101, 422), (40, 50, 200)],
)
def test_storage_is_judged_on_real_readings(ask, temp, humidity, status):
    answer = ask("storage-check", temp_f=temp, humidity_pct=humidity)
    assert answer.status_code == status, answer.text
