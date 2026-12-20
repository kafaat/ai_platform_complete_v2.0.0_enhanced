"""P4 evidence writes must not overwrite previously accepted records."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import main
import p4_store
import pytest
import soil_store
from fastapi import HTTPException
from routers.p4_workflow import create_execution, create_outcome, create_verification

from shared.contracts.soil.p4 import (
    SoilExecutionRecord,
    SoilOutcomeRecord,
    SoilVerificationRecord,
)
from shared.contracts.soil.profile import SoilProfileSnapshot

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("kind", ["execution", "verification", "outcome"])
async def test_p4_owner_write_is_immutable(soil_db, monkeypatch, kind):
    tenant = soil_db.tenant
    scope = {"tenant_id": tenant, "field_id": "pivot-a"}
    execution = SoilExecutionRecord(
        **scope,
        decision_id=f"{tenant}-decision",
        action_type="sampling_plan",
        profile_hash=tenant.replace("-", "") * 2,
        decision_value_digest="b" * 64,
        season_id="season-a",
        review_id="review-a",
        planned={"count": 1},
        approved_by=["synthetic-reviewer"],
    )
    now = datetime.now(UTC)
    profile = SoilProfileSnapshot(
        **scope,
        profile_id=f"profile-{tenant}",
        profile_hash=execution.profile_hash,
        effective_at=now - timedelta(hours=3),
        data_available_at=now - timedelta(hours=2),
        status="verified",
        evidence_level="lab_verified",
        layers=[{"depth_from_cm": 0, "depth_to_cm": 30}],
        completeness_score=1,
        quality_gate={"passed": True},
        selection_policy_version="test",
    )
    assert await soil_store.persist_snapshot(soil_db.pool, profile)
    async with soil_db.scope() as conn:
        await conn.execute(
            "INSERT INTO soil_profile_current(tenant_id,field_id,current_profile_id) VALUES($1,$2,$3)",
            tenant,
            scope["field_id"],
            profile.profile_id,
        )
    proof = dict(
        **execution.model_dump(mode="json"),
        authoritative=True,
        reviewed_by="synthetic-reviewer",
        reviewed_at=(now - timedelta(hours=1)).isoformat(),
        valid_until=(now + timedelta(days=1)).isoformat(),
    )
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", "test-only")
    monkeypatch.setattr(
        httpx.AsyncClient,
        "get",
        AsyncMock(return_value=httpx.Response(200, json=proof)),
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
                soil_db.pool,
                table=table,
                id_column=key,
                record_id=saved[key],
                tenant_id=tenant,
            )
            == saved
        )
    finally:
        main._REQ_TENANT.reset(token)
