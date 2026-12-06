"""Prediction-calibration HTTP behavior given the rows returned by its scoped storage reader.

The migrated governed-learning suite exercises the SQL, crop filter and tenant RLS.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLATFORM = Path(__file__).resolve().parents[1] / "services/sahool-platform"
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

from api.routers import learning  # noqa: E402
from core.canonical_schemas import UserRole, UserSchema  # noqa: E402

pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-000000000001"
OTHER_TENANT = "00000000-0000-0000-0000-000000000002"
PATH = "/api/v1/learning/prediction-calibration"


def _pair(farm, *, matured=True):
    return {"pred": 6.0, "act": 4.0, "crop_id": "wheat", "fid": farm, "matured_within_lag": matured}


@pytest.fixture
def route(monkeypatch):
    rows_by_tenant = {
        TENANT: [_pair("farm-1"), _pair("farm-1"), _pair("farm-2"), _pair("farm-3", matured=False)],
        OTHER_TENANT: [],
    }
    acting_tenant = [TENANT]

    async def read_rows(user, crop_id):
        return rows_by_tenant[str(user.tenant_id)]

    reader = AsyncMock(side_effect=read_rows)
    monkeypatch.setattr(learning, "_read_prediction_outcomes", reader)

    def current_user():
        return UserSchema(
            user_id="offline-fixture-reviewer",
            tenant_id=acting_tenant[0],
            role=UserRole.OWNER,
            name_ar="مراجع",
        )

    app = FastAPI()
    app.include_router(learning.router)
    app.dependency_overrides[learning.get_current_user] = current_user
    with TestClient(app) as client:
        yield client, reader, acting_tenant, rows_by_tenant


def test_prediction_calibration_requests_the_actors_scope_and_composes_eligible_rows(route):
    client, reader, acting_tenant, _ = route
    response = client.get(PATH, params={"crop_id": "wheat"})
    assert response.status_code == 200
    result = response.json()
    assert result["bias_type"] == "overprediction"
    assert result["can_calibrate"] is True
    assert result["correction_factor"] < 1.0
    assert result["n_pairs"] == 3
    assert result["n_farms"] == 2
    assert result["excluded_reasons"] == {"immature": 1}
    user, crop = reader.await_args.args
    assert (str(user.tenant_id), crop) == (TENANT, "wheat")

    acting_tenant[0] = OTHER_TENANT
    response = client.get(PATH)
    assert response.status_code == 200
    result = response.json()
    assert result["n_pairs"] == 0
    assert result["can_calibrate"] is False
    assert result["correction_factor"] == 1.0
    assert result["bias_type"] == "insufficient"


def test_repeated_farm_and_immature_pair_give_neutral_calibration(route):
    client, _, _, rows = route
    rows[TENANT] = [_pair("farm-1")] * 3 + [_pair("farm-2", matured=False)]
    response = client.get(PATH)
    assert response.status_code == 200
    result = response.json()
    assert result["n_pairs"] == 3
    assert result["n_farms"] == 1
    assert result["excluded_reasons"] == {"immature": 1}
    assert result["can_calibrate"] is False
    assert result["correction_factor"] == 1.0
    assert result["bias_type"] == "insufficient"


def test_missing_source_schema_is_reported_as_unavailable(route):
    client, reader, _, _ = route
    reader.side_effect = None
    reader.return_value = None
    response = client.get(PATH)
    assert response.status_code == 200
    result = response.json()
    assert result["has_pairs"] is False
    assert result["schema_ready"] is False
    assert result["live_data_wired"] is False
    assert result["can_calibrate"] is False
    assert result["correction_factor"] == 1.0
    assert result["bias_type"] == "insufficient"


@pytest.mark.parametrize(
    "holdout_actual, expected", [(4.0, "review_candidate"), (6.0, "holdout_not_improved")]
)
def test_scoped_yield_evaluation_excludes_leakage_and_checks_holdout(holdout_actual, expected):
    from datetime import UTC, datetime, timedelta

    from api.prediction_calibration_evaluation import evaluate_prediction_candidate

    cutoff = datetime(2026, 6, 1, tzinfo=UTC)
    scope = {"crop_id": "wheat", "region": "ibb", "cultivar": None, "model_version": "v1"}

    def row(i, farm, *, later=False, actual=4.0):
        issued = cutoff + timedelta(days=1 if later else -10)
        return {
            "outcome_id": i,
            "farm_id": farm,
            "field_id": f"field-{i}",
            "season_id": "s1",
            "predicted_yield_t_ha": 6.0,
            "actual_yield_t_ha": actual,
            "matured_within_lag": True,
            "recommendation": {"predicted_yield_t_ha": 6.0},
            "issued_at": issued,
            "outcome_recorded_at": issued + timedelta(days=2),
        }

    rows = [
        row(1, "a"),
        row(2, "a"),
        row(3, "b"),
        row(4, "c", later=True, actual=holdout_actual),
        row(5, "d", later=True, actual=holdout_actual),
        row(6, "d", later=True, actual=holdout_actual),
        row(7, "a", later=True),
        {**row(8, "e"), "outcome_recorded_at": cutoff + timedelta(days=1)},
        {**row(9, "f", later=True), "recommendation": {"predicted_yield_t_ha": 5.0}},
        {**row(10, "g", later=True), "field_id": "field-6"},
    ]
    decision = evaluate_prediction_candidate(rows, scope=scope, cutoff=cutoff)
    assert decision["status"] == expected
    assert decision["fit_pairs"] == 3
    assert decision["holdout_pairs"] == 3
    assert decision["holdout_excluded_fit_farm"] == 1
    assert decision["eligible_for_review"] == (expected == "review_candidate")
    assert decision["applied"] is False
    assert len(decision["evidence_sha256"]) == 64


def test_scoped_evaluation_requires_a_complete_context(route):
    client, *_ = route
    assert client.get(PATH, params={"crop_id": "wheat", "region": "ibb"}).status_code == 422
