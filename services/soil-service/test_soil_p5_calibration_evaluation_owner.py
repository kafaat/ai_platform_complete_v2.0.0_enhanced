"""P5 evaluation must use the persisted, tenant-scoped owner artifact."""

from copy import deepcopy
from unittest.mock import AsyncMock

import main
import p4_store
import pytest
from fastapi.testclient import TestClient
from p5_certification import evaluate_promotion

from shared.contracts.soil.p5 import RegionalCalibrationArtifact

pytestmark = pytest.mark.unit
TENANT = "aaaaaaaa-0000-4000-8000-00000000000a"
OTHER = "bbbbbbbb-0000-4000-8000-00000000000b"
TOKEN = "synthetic-calibration-evaluation-test"
CALIBRATION = "synthetic-180ha-wheat-calibration"
URL = f"/v1/soil/calibrations/{CALIBRATION}/evaluate"


def owner_artifact():
    return RegionalCalibrationArtifact.model_validate(
        {
            "calibration_id": CALIBRATION,
            "tenant_id": TENANT,
            "governorate": "Al Jawf",
            "crop": "wheat",
            "product_type": "salinity",
            "dataset_version": "synthetic-season-1",
            "model_version": "synthetic-v1",
            "source_validation_ids": ["synthetic-pivot-a", "synthetic-pivot-b"],
            "metrics": [{"property_name": "ec_ds_m", "n": 2, "mae": 1.8}],
            "status": "insufficient_data",
            "training_data_hash": "a" * 64,
            "leakage_checks_passed": False,
            "created_at": "2026-12-10T00:00:00Z",
        }
    ).model_dump(mode="json")


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("valid", 200),
        ("missing", 404),
        ("forged_metrics", 409),
        ("forged_status", 409),
        ("forged_sources", 409),
        ("other_tenant", 403),
        ("foreign_owner_row", 404),
        ("wrong_owner_identity", 404),
        ("owner_metadata", 503),
        ("malformed_owner", 503),
        ("db_unavailable", 503),
        ("bad_token", 401),
    ],
)
def test_evaluation_consumes_owner_artifact(monkeypatch, case, status):
    stored = owner_artifact()
    submitted = deepcopy(stored)
    if case == "forged_metrics":
        submitted["metrics"][0].update(n=100, mae=0.1)
    elif case == "forged_status":
        submitted.update(status="candidate", leakage_checks_passed=True)
    elif case == "forged_sources":
        submitted["source_validation_ids"] = ["foreign-pivot"]
    elif case == "other_tenant":
        submitted["tenant_id"] = OTHER
    elif case == "foreign_owner_row":
        stored["tenant_id"] = OTHER
    elif case == "wrong_owner_identity":
        stored["calibration_id"] = "different-calibration"
    elif case == "malformed_owner":
        stored.pop("metrics")
    read = AsyncMock(return_value=None if case == "missing" else stored)
    if case == "owner_metadata":
        read.side_effect = p4_store.ValidationSourceMismatch("inconsistent owner row")
    monkeypatch.setattr(main, "AGENT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "_pool", None if case == "db_unavailable" else object())
    monkeypatch.setattr(p4_store, "get_regional_calibration", read, raising=False)
    client = TestClient(main.app)
    try:
        response = client.post(
            URL,
            headers={
                "X-Tenant-Id": TENANT,
                "X-Agent-Token": "wrong" if case == "bad_token" else TOKEN,
            },
            json=submitted,
        )
    finally:
        client.close()
    assert response.status_code == status, response.text
    if case in ("other_tenant", "bad_token", "db_unavailable"):
        read.assert_not_awaited()
    else:
        read.assert_awaited_once_with(main._pool, calibration_id=CALIBRATION, tenant_id=TENANT)
    if case == "valid":
        expected = evaluate_promotion(RegionalCalibrationArtifact.model_validate(stored))
        assert response.json() == expected.model_dump(mode="json")
        assert response.json()["promotable"] is False
        assert "calibration_not_candidate" in response.json()["reasons"]


def test_http_training_list_cannot_certify_independence(monkeypatch):
    record = {
        "validation_id": "v",
        "tenant_id": TENANT,
        "field_id": "f",
        "campaign_id": "c",
        "accepted": True,
        "governorate": "Al Jawf",
        "created_at": "2026-01-01T00:00:00Z",
        "measurements": [
            {
                "property_name": "ec_ds_m",
                "measured_value": 2,
                "predicted_value": 2,
                "unit": "dS/m",
                "method": "lab",
                "observed_at": "2026-01-01T00:00:00Z",
                "evidence_id": "e",
            }
        ],
    }
    monkeypatch.delenv("SAHOOL_SOIL_CV_DIR", raising=False)
    monkeypatch.setattr(main, "AGENT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "_pool", object())
    monkeypatch.setattr(main, "_require_field_tenant", AsyncMock(return_value=TENANT))
    monkeypatch.setattr(p4_store, "get_field_validation", AsyncMock(return_value=record))
    monkeypatch.setattr(p4_store, "save", AsyncMock(side_effect=lambda *a, **kw: kw["payload"]))
    client = TestClient(main.app)
    try:
        for fields, expected in [(["outside"], "not_evaluated"), (["f"], "failed")]:
            response = client.post(
                "/v1/soil/calibrations/build",
                headers={"X-Tenant-Id": TENANT, "X-Agent-Token": TOKEN},
                json={
                    "validations": [record],
                    "governorate": "Al Jawf",
                    "dataset_version": "ds",
                    "model_version": "v1",
                    "product_type": "salinity",
                    "training_field_ids": fields,
                },
            )
            assert response.status_code == 201, response.text
            assert response.json()["leakage_status"] == expected
            assert not response.json()["leakage_checks_passed"]
    finally:
        client.close()
