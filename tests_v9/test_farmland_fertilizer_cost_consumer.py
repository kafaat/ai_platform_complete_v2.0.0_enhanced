"""Test the 4R-to-seasonal-cost HTTP handoff without a second nutrient engine."""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))

from api import main  # noqa: E402
from api.routers import economics, nutrients  # noqa: E402

pytestmark = pytest.mark.unit

ECONOMICS = "/api/v1/economics/feasibility"
NUTRIENTS = "/api/v1/nutrients/4r-plan"


def _planning(pivot="a", season=1):
    return {
        "input_basis": "synthetic",
        "source_ref": f"fixture:180ha/{pivot}/wheat-{season}",
        "nutrient_basis": "N",
        "target_yield_t_ha": 6.0 if season == 1 else 5.0,
        "uptake_kg_per_t": 25.0,
        "soil_supply_kg_ha": 30.0 if pivot == "a" else 50.0,
        "fertilizer_grade_pct": 46.0,
        "use_efficiency": 0.75,
    }


def _payload(pivot="a", season=1):
    return {
        "area_ha": 50,
        "yield_t_per_ha": 4,
        "price_per_t": 300,
        "total_cost": 10000,
        "fertilizer_cost_scenario": {
            "planning": _planning(pivot, season),
            "currency": "YER",
            "unit_price_per_kg": 2.0,
            "quote_ref": "synthetic quote: procurement only",
        },
    }


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(economics.router)
    app.include_router(nutrients.router)
    # Test-only identity injection. The actual HTTP handlers and role checks execute;
    # JWT verification, persistence, and RLS are not claimed by this test.
    user = main.UserSchema(
        user_id=str(uuid4()),
        tenant_id=str(uuid4()),
        role=main.UserRole.OWNER,
        name_ar="synthetic",
    )
    app.dependency_overrides[main.get_current_user] = lambda: user
    with TestClient(app) as http:
        yield http, app


@pytest.mark.parametrize(
    ("pivot", "season", "expected_rate"),
    [("a", 1, 347.83), ("a", 2, 275.36), ("b", 1, 289.86), ("b", 2, 217.39)],
)
def test_4r_output_prices_one_product_without_mixing_costs(client, pivot, season, expected_rate):
    http, _ = client
    payload = _payload(pivot, season)
    baseline = {key: value for key, value in payload.items() if key != "fertilizer_cost_scenario"}
    prior = http.post(ECONOMICS, json=baseline)
    assert prior.status_code == 200
    nutrient = http.post(
        NUTRIENTS,
        json={"nutrients": ["nitrogen"], "fertilizer_scenario": _planning(pivot, season)},
    )
    assert nutrient.status_code == 200
    response = http.post(ECONOMICS, json=payload)
    assert response.status_code == 200
    result = response.json()
    quote = result.pop("fertilizer_cost_scenario")
    assert result == prior.json()
    assert quote["estimate"] == nutrient.json()["fertilizer_scenario"]["estimate"]
    assert quote["estimate"]["product_kg_ha"] == pytest.approx(expected_rate)
    assert quote["product_kg"] == pytest.approx(expected_rate * 50)
    assert quote["quoted_cost"] == pytest.approx(expected_rate * 50 * 2)
    assert quote["currency"] == "YER"
    assert quote["inputs"]["planning"] == _planning(pivot, season)
    assert len(quote["source_digest"]) == 64
    for flag in (
        "source_ref_verified",
        "quote_verified",
        "lab_supported",
        "local_compliance_evaluated",
        "execution_authorized",
        "included_in_feasibility",
        "included_in_lifecycle",
    ):
        assert quote[flag] is False
    changed = copy.deepcopy(payload)
    changed["fertilizer_cost_scenario"]["quote_ref"] = "synthetic alternate quote"
    other = http.post(ECONOMICS, json=changed).json()["fertilizer_cost_scenario"]
    assert other["source_digest"] != quote["source_digest"]


@pytest.mark.parametrize(
    "bad", ["soil_supply", "quote_ref", "currency", "price", "override", "area", "district"]
)
def test_missing_or_unauthorized_quote_inputs_refused(client, bad):
    http, _ = client
    payload = _payload()
    scenario = payload["fertilizer_cost_scenario"]
    if bad == "soil_supply":
        del scenario["planning"]["soil_supply_kg_ha"]
    elif bad == "quote_ref":
        del scenario["quote_ref"]
    elif bad == "currency":
        scenario["currency"] = "yer"
    elif bad == "price":
        scenario["unit_price_per_kg"] = -1
    elif bad == "override":
        scenario["product_kg"] = 100
    elif bad == "district":
        # Unknown districts must remain refused, never silently priced as baseline.
        scenario["planning"]["district"] = {"district_id": "no_such_zone", "crop": "wheat"}
    else:
        payload["area_ha"] = 0
    assert http.post(ECONOMICS, json=payload).status_code == 422


def test_quote_requires_same_permission_as_manual_4r(client):
    http, app = client
    user = main.UserSchema(
        user_id=str(uuid4()),
        tenant_id=str(uuid4()),
        role=main.UserRole.VIEWER,
        name_ar="synthetic viewer",
    )
    app.dependency_overrides[main.get_current_user] = lambda: user
    payload = _payload()
    assert http.post(ECONOMICS, json=payload).status_code == 403
    assert http.post(NUTRIENTS, json={"fertilizer_scenario": _planning()}).status_code == 403
    del payload["fertilizer_cost_scenario"]
    assert http.post(ECONOMICS, json=payload).status_code == 200


def test_quote_refuses_when_revocation_is_unverifiable_in_production(monkeypatch):
    """The quote path keeps manual 4R's strict revocation; the plain feasibility path does not.

    Production with an unverifiable revocation store must answer 503 on the quote path.
    Calling the permission check without the request would drop the marker and turn
    that 503 into 200, so this test pins the request hand-off.
    """
    app = FastAPI()
    app.include_router(economics.router)

    @app.middleware("http")
    async def _mark_revocation_unverifiable(request, call_next):
        request.state.revocation_unverifiable = True
        return await call_next(request)

    # Test-only identity injection, as in the fixture above.
    user = main.UserSchema(
        user_id=str(uuid4()),
        tenant_id=str(uuid4()),
        role=main.UserRole.OWNER,
        name_ar="synthetic",
    )
    app.dependency_overrides[main.get_current_user] = lambda: user
    monkeypatch.setenv("SAHOOL_ENV", "production")
    payload = _payload()
    with TestClient(app) as http:
        refused = http.post(ECONOMICS, json=payload)
        assert refused.status_code == 503
        assert refused.json()["detail"]["code"] == "token_revocation_unverifiable"
        del payload["fertilizer_cost_scenario"]
        assert http.post(ECONOMICS, json=payload).status_code == 200


@pytest.fixture
def calibrated_district(monkeypatch):
    from core.districts import loader

    entry = {
        "crop": "wheat",
        "variety": "imam",
        "status": "validated",
        "n_factor": 1.2,
        "p_factor": 0.8,
        "k_factor": 1.1,
        "source": "synthetic calibration v1",
    }
    card = {
        "district_id": "test_zone",
        "name_ar": "اختبار",
        "agro_ecological_zone_ar": "اختبار",
        "altitude_range_m": [0, 100],
        "pest_windows": [],
        "nutrient_calibration": [entry],
    }
    monkeypatch.setattr(
        loader, "load_district", lambda district_id: card if district_id == "test_zone" else None
    )
    return entry


def _calibrated_payload(basis="N"):
    payload = _payload()
    payload["fertilizer_cost_scenario"]["planning"].update(
        nutrient_basis=basis,
        target_yield_t_ha=5,
        uptake_kg_per_t=20,
        soil_supply_kg_ha=20,
        fertilizer_grade_pct=50,
        use_efficiency=1,
        district={"district_id": "test_zone", "crop": "wheat", "cultivar": "imam"},
    )
    return payload


@pytest.mark.parametrize(("basis", "factor"), [("N", 1.2), ("P2O5", 0.8), ("K2O", 1.1)])
def test_calibrated_quote_uses_same_rate_and_evidence(client, calibrated_district, basis, factor):
    from api.feasibility_models import canonical_digest

    http, _ = client
    payload = _calibrated_payload(basis)
    planning = payload["fertilizer_cost_scenario"]["planning"]
    nutrient = http.post(NUTRIENTS, json={"fertilizer_scenario": planning})
    response = http.post(ECONOMICS, json=payload)
    assert nutrient.status_code == 200
    assert response.status_code == 200
    plan = nutrient.json()["fertilizer_scenario"]
    quote = response.json()["fertilizer_cost_scenario"]
    assert quote["estimate"] == plan["estimate"]
    assert quote["district_calibration"] == plan["district_calibration"]
    assert quote["district_calibration"]["seasonal_demand_factor"] == factor
    assert quote["district_calibration"]["locally_calibrated"] is True
    assert quote["inputs"]["planning"] == planning
    assert quote["product_kg"] == pytest.approx((100 * factor - 20) / 0.5 * 50)
    assert quote["quoted_cost"] == pytest.approx(quote["product_kg"] * 2)
    assert quote["source_digest"] == canonical_digest(
        {"inputs": quote["inputs"], "district_calibration": quote["district_calibration"]}
    )
    assert quote["source_digest_scope"] == "inputs_and_district_calibration"
    for flag in (
        "source_ref_verified",
        "lab_supported",
        "local_compliance_evaluated",
        "execution_authorized",
        "included_in_feasibility",
        "included_in_lifecycle",
    ):
        assert quote[flag] is False


def test_calibration_source_change_changes_quote_digest(client, calibrated_district):
    http, _ = client
    payload = _calibrated_payload()
    before = http.post(ECONOMICS, json=payload)
    assert before.status_code == 200
    calibrated_district["source"] = "synthetic calibration v2"
    after = http.post(ECONOMICS, json=payload)
    assert after.status_code == 200
    first = before.json()["fertilizer_cost_scenario"]
    second = after.json()["fertilizer_cost_scenario"]
    assert first["inputs"] == second["inputs"]
    assert first["estimate"] == second["estimate"]
    assert first["source_digest"] != second["source_digest"]


def test_uncalibrated_district_keeps_baseline_rate(client, calibrated_district):
    http, _ = client
    calibrated_district.update(status="uncalibrated", n_factor=1, p_factor=1, k_factor=1)
    payload = _calibrated_payload()
    result = http.post(ECONOMICS, json=payload)
    assert result.status_code == 200
    quote = result.json()["fertilizer_cost_scenario"]
    del payload["fertilizer_cost_scenario"]["planning"]["district"]
    baseline = http.post(ECONOMICS, json=payload)
    assert baseline.status_code == 200
    assert quote["estimate"] == baseline.json()["fertilizer_cost_scenario"]["estimate"]
    assert quote["district_calibration"]["locally_calibrated"] is False


def test_no_district_preserves_legacy_digest(client):
    from api.feasibility_models import canonical_digest

    http, _ = client
    result = http.post(ECONOMICS, json=_payload())
    assert result.status_code == 200
    quote = result.json()["fertilizer_cost_scenario"]
    assert quote["source_digest"] == canonical_digest(quote["inputs"])
    assert "district_calibration" not in quote
    assert "source_digest_scope" not in quote


def test_unknown_crop_refused_by_both_consumers(client, calibrated_district):
    http, _ = client
    payload = _calibrated_payload()
    planning = payload["fertilizer_cost_scenario"]["planning"]
    planning["district"]["crop"] = "not_a_real_crop"
    assert http.post(NUTRIENTS, json={"fertilizer_scenario": planning}).status_code == 422
    assert http.post(ECONOMICS, json=payload).status_code == 422


@pytest.mark.parametrize("crop", ["wheat", "قمح", "WHEAT"])
def test_regional_crop_aliases_resolve_to_same_canonical_id(client, calibrated_district, crop):
    http, _ = client
    payload = _calibrated_payload()
    planning = payload["fertilizer_cost_scenario"]["planning"]
    planning["district"]["crop"] = crop
    nutrient = http.post(NUTRIENTS, json={"fertilizer_scenario": planning})
    response = http.post(ECONOMICS, json=payload)
    assert nutrient.status_code == 200
    assert response.status_code == 200
    plan = nutrient.json()["fertilizer_scenario"]
    quote = response.json()["fertilizer_cost_scenario"]
    assert plan["district_calibration"]["crop"] == "wheat"
    assert quote["district_calibration"] == plan["district_calibration"]
    assert quote["estimate"] == plan["estimate"]
