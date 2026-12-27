"""The sowing depth route over HTTP: a reference range, never a working depth."""

import pytest
from api.routers import seed
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit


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


MOIST = {"moisture_from_mm": 25, "moisture_to_mm": 60}


def test_a_risk_in_the_seedbed_or_none_looked_at_offers_no_range(ask):
    adverse = ask("sowing-depth", crop_id="wheat", seedbed_risk="adverse", **MOIST).json()
    assert (adverse["status"], adverse["candidate_range_mm"]) == ("blocked", None)
    unknown = ask("sowing-depth", crop_id="wheat", **MOIST).json()
    assert (unknown["status"], unknown["candidate_range_mm"]) == ("reference_only", None)


@pytest.mark.parametrize(
    "query, status",
    [
        ({"soil_texture": "gravel"}, "invalid_input"),
        ({"variety_id": "no_such_variety"}, "unsupported_reference"),
    ],
)
def test_the_route_passes_on_everything_it_was_asked(ask, query, status):
    answer = ask("sowing-depth", crop_id="wheat", seedbed_risk="clear", **MOIST, **query).json()
    assert (answer["status"], answer["candidate_range_mm"]) == (status, None)


@pytest.mark.parametrize(
    "query",
    [
        {"moisture_from_mm": 25},
        {"moisture_to_mm": 60},
        {"variety_id": "x"},
        {"soil_texture": "clay"},
        {"seedbed_risk": "clear"},
        {"crop_id": "wheat", "seed_size_mm": -1},
    ],
)
def test_a_question_without_its_crop_or_with_a_bad_size_gets_nothing(ask, query):
    answer = ask("sowing-depth", **({"seed_size_mm": 4} | query)).json()
    assert answer["supported"] is False and "recommended_depth_mm" not in answer


@pytest.mark.parametrize("name", ["crop_id", "variety_id"])
def test_an_endless_name_is_an_unknown_one(ask, name):
    answer = ask("sowing-depth", **({"crop_id": "wheat"} | {name: "a" * 5000}))
    assert answer.status_code == 200 and answer.json()["status"] == "unsupported_reference"


def test_a_layer_too_thin_to_sow_in_is_none(ask):
    thin = {"moisture_from_mm": 39.9999, "moisture_to_mm": 60, "seedbed_risk": "clear"}
    answer = ask("sowing-depth", crop_id="wheat", **thin).json()
    assert (answer["status"], answer["candidate_range_mm"]) == ("no_suitable_interval", None)


@pytest.mark.parametrize("temp", [-61, 151])
def test_storage_temperature_has_bounds(ask, temp):
    assert ask("storage-check", temp_f=temp, humidity_pct=5).status_code == 422


def test_a_candidate_says_it_is_no_working_depth(ask):
    answer = ask("sowing-depth", crop_id="wheat", seedbed_risk="clear", **MOIST).json()
    assert "ليس عمق تشغيل أو وصفة" in answer["message_ar"]


def test_a_varietys_own_range_is_the_one_used_and_a_broken_one_is_no_range(monkeypatch):
    from api.seed_and_practices import crop_sowing_depth
    from core.crop_cards import loader

    own = {
        "sowing_depth_mm": {"min": 15, "max": 20},
        "source": "https://example.test/variety",
        "scope": "variety",
        "calibration_status": "reference_only",
    }
    card = {"parent_crop_id": "wheat", "establishment": own}
    monkeypatch.setattr(loader, "load_variety_card", lambda _id: card)
    answer = crop_sowing_depth("wheat", variety_id="dwarf")
    assert answer["reference_range_mm"] == {"min": 15, "max": 20}
    card["establishment"] = own | {"calibration_status": "calibrated"}
    assert crop_sowing_depth("wheat", variety_id="dwarf")["reference_range_mm"] is None


@pytest.mark.parametrize("kind", ["crop", "variety"])
def test_a_card_with_a_broken_range_is_not_a_valid_card(kind):
    from core.crop_cards import loader

    if kind == "crop":
        card, check = loader.load_crop_card("wheat"), loader.validate_crop_card
    else:
        card = loader.load_variety_card(loader.list_variety_cards()[0])
        check = loader.validate_variety_card
    assert check(card)["valid"] is True
    broken = {"sowing_depth_mm": {"min": 40, "max": 20}, "source": "s", "scope": "s"}
    assert check(card | {"establishment": broken})["valid"] is False


@pytest.fixture(scope="module")
def zones():
    """The zones route as it is, and the same body read without any sowing-depth mode."""
    from api.api_models import ManagementZonesGenerateRequest
    from api.main import get_current_user
    from api.routers import gis_cloud_native as gis
    from core.canonical_schemas import UserRole, UserSchema

    app = FastAPI()
    app.include_router(gis.router)
    app.dependency_overrides[get_current_user] = lambda: UserSchema(
        user_id="u",
        tenant_id="0b6d2d50-6374-4db4-b755-292ee8c47e15",
        role=UserRole.OWNER,
        name_ar="م",
    )

    @app.post("/plain")
    def plain(req: ManagementZonesGenerateRequest):
        try:
            return gis.generate_management_zones(
                req.samples, n_zones=req.n_zones, feature_keys=req.feature_keys, weights=req.weights
            )
        except ValueError as exc:
            raise gis.HTTPException(status_code=422, detail=str(exc)) from exc

    client = TestClient(app, raise_server_exceptions=False)
    headers = {"Content-Type": "application/json"}
    return lambda path, body: client.post(path, content=body, headers=headers)


ZONES = "/api/v1/gis/cloud-native/phase6/management-zones/generate"
SAMPLE = '{"id": 1, "ndvi": 0.5}'


@pytest.mark.parametrize(
    "body, status",
    [
        (f'{{"samples": [{SAMPLE}, {SAMPLE}, {SAMPLE}]}}', 200),
        (f'{{"samples": [{SAMPLE}, {SAMPLE}, {SAMPLE}], "mode": "kmeans"}}', 200),
        (f'{{"samples": [{SAMPLE}, {SAMPLE}, {SAMPLE}], "mode": null}}', 200),
        (f'{{"samples": [{SAMPLE}, {SAMPLE}, {SAMPLE}], "mode": ["x"]}}', 200),
        (f'{{"samples": [{SAMPLE}], "n_zones": 99}}', 422),
        ('{"samples": [{"id": 1, "ndvi": NaN}], "n_zones": 99}', 422),
        ('{"samples": "many"}', 422),
        ('{"n_zones": 3}', 422),
        ("[]", 422),
        ("null", 422),
        ("", 422),
        ("{", 422),
    ],
)
def test_a_zones_request_is_answered_as_if_there_were_no_other_mode(zones, body, status):
    answer, plain = zones(ZONES, body), zones("/plain", body)
    assert (answer.status_code, answer.json()) == (plain.status_code, plain.json())
    assert answer.status_code == status, answer.text


@pytest.mark.parametrize(
    "more, where",
    [
        ('"samples": [NaN]', "samples"),
        ('"field_id": 5', "field_id"),
        (
            '"field_id": "f", "assessments": [{"zone_id": "z", "zone_version": 1,'
            ' "moisture_from_mm": NaN, "moisture_to_mm": Infinity}]',
            "assessments",
        ),
    ],
)
def test_a_wrong_sowing_depth_request_is_told_where_without_what_was_sent(zones, more, where):
    answer = zones(ZONES, '{"mode": "sowing-depth-advisory", ' + more + "}")
    assert answer.status_code == 422, answer.text
    told = answer.json()["detail"]
    assert where in {error["loc"][1] for error in told} and {e["loc"][0] for e in told} == {"body"}
    assert not any("input" in error for error in told)
