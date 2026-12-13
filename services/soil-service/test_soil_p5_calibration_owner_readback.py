"""P5 build must consume persisted soil validations, not caller measurements."""

from copy import deepcopy
from unittest.mock import AsyncMock

import main
import p4_store
import pytest
from fastapi.testclient import TestClient

from shared.contracts.soil.p5 import FieldValidationRecord

pytestmark = pytest.mark.unit
TENANT = "aaaaaaaa-0000-4000-8000-00000000000a"
OTHER = "bbbbbbbb-0000-4000-8000-00000000000b"
TOKEN = "synthetic-calibration-test"
URL = "/v1/soil/calibrations/build"


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("valid", 201),
        ("missing", 404),
        ("measurement", 409),
        ("acceptance", 409),
        ("other_tenant", 403),
        ("owner_unknown", 403),
        ("owner_metadata", 503),
        ("bad_token", 401),
    ],
)
def test_calibration_build_consumes_owner_record(monkeypatch, case, status):
    record = FieldValidationRecord.model_validate(
        {
            "validation_id": "synthetic-validation",
            "tenant_id": TENANT,
            "field_id": "pivot-a",
            "governorate": "Al Jawf",
            "crop": "wheat",
            "campaign_id": "synthetic-180ha",
            "accepted": True,
            "measurements": [
                {
                    "property_name": "ec_ds_m",
                    "measured_value": 2.0,
                    "predicted_value": 2.1,
                    "unit": "dS/m",
                    "method": "synthetic",
                    "observed_at": "2026-12-10T00:00:00Z",
                    "evidence_id": "synthetic-evidence",
                }
            ],
            "created_at": "2026-12-10T00:00:00Z",
        }
    ).model_dump(mode="json")
    submitted = deepcopy(record)
    if case == "measurement":
        submitted["measurements"][0]["measured_value"] = 99
    if case == "acceptance":
        record["accepted"] = False
    if case == "other_tenant":
        submitted["tenant_id"] = OTHER
    read = AsyncMock(return_value=None if case == "missing" else record)
    if case == "owner_metadata":
        read.side_effect = p4_store.ValidationSourceMismatch("inconsistent owner row")
    owner = AsyncMock(return_value=None if case == "owner_unknown" else TENANT)

    async def save(pool, **kwargs):
        return kwargs["payload"]

    write = AsyncMock(side_effect=save)
    monkeypatch.setattr(main, "AGENT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "_pool", object())
    monkeypatch.setattr(main, "_field_owner", owner)
    monkeypatch.setattr(p4_store, "get_field_validation", read, raising=False)
    monkeypatch.setattr(p4_store, "save", write)
    client = TestClient(main.app)
    try:
        response = client.post(
            URL,
            headers={
                "X-Tenant-Id": TENANT,
                "X-Agent-Token": "wrong" if case == "bad_token" else TOKEN,
            },
            json={
                "validations": [submitted],
                "governorate": "Al Jawf",
                "crop": "wheat",
                "product_type": "salinity",
                "dataset_version": "synthetic-v1",
                "model_version": "synthetic-v1",
            },
        )
    finally:
        client.close()
    assert response.status_code == status, response.text
    if case == "valid":
        read.assert_awaited_once_with(
            main._pool, validation_id=record["validation_id"], tenant_id=TENANT
        )
        owner.assert_awaited_once_with("pivot-a")
        write.assert_awaited_once()
        assert response.json()["source_validation_ids"] == [record["validation_id"]]
        assert response.json()["metrics"][0]["mae"] == pytest.approx(0.1)
    else:
        write.assert_not_awaited()
        if case in ("other_tenant", "bad_token"):
            read.assert_not_awaited()
