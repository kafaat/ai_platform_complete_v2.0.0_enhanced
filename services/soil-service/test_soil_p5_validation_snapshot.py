"""Owner validation creation requires proof and preserves historical evidence."""

import asyncio
from unittest.mock import AsyncMock

import main
import p4_store
import pytest
from fastapi import HTTPException
from routers.p5_certification import create_validation

from shared.contracts.soil.p5 import FieldValidationRecord

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("case", ["created", "conflict", "unknown", "foreign", "no_db"])
def test_validation_owner_write(monkeypatch, case):
    payload = FieldValidationRecord.model_validate(
        {
            "tenant_id": "tenant-a",
            "field_id": "pivot-a",
            "governorate": "Al Jawf",
            "campaign_id": "synthetic-180ha",
            "measurements": [
                {
                    "property_name": "ec_ds_m",
                    "measured_value": 3.0,
                    "unit": "dS/m",
                    "method": "synthetic-lab",
                    "observed_at": "2026-12-10T00:00:00Z",
                    "evidence_id": "synthetic-evidence",
                }
            ],
        }
    )
    owner = AsyncMock(return_value={"unknown": None, "foreign": "tenant-b"}.get(case, "tenant-a"))
    write = AsyncMock(return_value=payload.model_dump(mode="json"))
    if case == "conflict":
        write.side_effect = p4_store.ValidationWriteConflict("conflict")
    monkeypatch.setattr(main, "AGENT_TOKEN", "synthetic-token")
    monkeypatch.setattr(main, "_pool", None if case == "no_db" else object())
    monkeypatch.setattr(main, "_require_field_tenant", owner)
    monkeypatch.setattr(p4_store, "insert_field_validation", write)
    token = main._REQ_TENANT.set("tenant-a")
    try:
        command = create_validation("pivot-a", payload, "synthetic-token")
        if case == "created":
            assert asyncio.run(command) == payload.model_dump(mode="json")
        else:
            with pytest.raises(HTTPException) as exc:
                asyncio.run(command)
            assert (
                exc.value.status_code
                == {"conflict": 409, "unknown": 403, "foreign": 403, "no_db": 503}[case]
            )
    finally:
        main._REQ_TENANT.reset(token)
    if case in ("created", "conflict"):
        write.assert_awaited_once_with(main._pool, payload=payload.model_dump(mode="json"))
    else:
        write.assert_not_awaited()
