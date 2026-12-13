"""P4 evidence writes must not overwrite previously accepted records."""

from unittest.mock import AsyncMock

import main
import p4_store
import pytest
from fastapi import HTTPException
from routers.p4_workflow import create_execution, create_outcome, create_verification

from shared.contracts.soil.p4 import SoilExecutionRecord, SoilOutcomeRecord, SoilVerificationRecord

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("kind", ["execution", "verification", "outcome"])
async def test_p4_owner_write_is_immutable(soil_db, monkeypatch, kind):
    tenant = soil_db.tenant
    scope = {"tenant_id": tenant, "field_id": "pivot-a"}
    execution = SoilExecutionRecord(
        **scope,
        decision_id=f"{tenant}-decision",
        action_type="gypsum_rate",
        profile_hash="h",
        approved_by=["synthetic-reviewer"],
    )
    record, route, table, key, changed = {
        "execution": (
            execution,
            create_execution,
            "soil_execution_records",
            "execution_id",
            {"approved_by": ["other-reviewer"]},
        ),
        "verification": (
            SoilVerificationRecord(**scope, execution_id=execution.execution_id, after={"ec": 4.0}),
            create_verification,
            "soil_verification_records",
            "verification_id",
            {"after": {"ec": 5.0}},
        ),
        "outcome": (
            SoilOutcomeRecord(
                **scope, execution_id=execution.execution_id, effectiveness_score=0.6
            ),
            create_outcome,
            "soil_outcome_records",
            "outcome_id",
            {"effectiveness_score": 0.8},
        ),
    }[kind]
    monkeypatch.setattr(main, "_pool", soil_db.pool)
    monkeypatch.setattr(main, "AGENT_TOKEN", "synthetic-token")
    monkeypatch.setattr(main, "_require_field_tenant", AsyncMock(return_value=tenant))
    token = main._REQ_TENANT.set(tenant)
    try:
        if kind != "execution":
            await create_execution("pivot-a", execution, "synthetic-token")
        saved = await route("pivot-a", record, "synthetic-token")
        assert saved == record.model_dump(mode="json")
        assert await route("pivot-a", record, "synthetic-token") == saved
        with pytest.raises(HTTPException) as exc:
            await route("pivot-a", record.model_copy(update=changed), "synthetic-token")
        assert exc.value.status_code == 409
        assert (
            await p4_store.get(
                soil_db.pool, table=table, id_column=key, record_id=saved[key], tenant_id=tenant
            )
            == saved
        )
    finally:
        main._REQ_TENANT.reset(token)
