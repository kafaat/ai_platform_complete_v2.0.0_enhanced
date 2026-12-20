"""P5 must prove label exclusion at the persisted dataset, with real P4 replay."""

import json
from unittest.mock import AsyncMock
from uuid import uuid4

import main
import pytest
from fastapi import HTTPException
from p4_governance import build_learning
from routers.p5_certification import create_learning_dataset

from shared.contracts.soil.p4 import SoilExecutionRecord, SoilOutcomeRecord
from shared.contracts.soil.profile import SoilProfileSnapshot


@pytest.mark.integration
@pytest.mark.parametrize("historical_positive", [False, True])
async def test_dataset_rechecks_owner_label_and_preserves_history(
    monkeypatch, soil_db, historical_positive
):
    tenant = soil_db.tenant
    field = "synthetic-pivot"
    profile = SoilProfileSnapshot(
        profile_id=str(uuid4()),
        profile_hash=uuid4().hex + uuid4().hex,
        tenant_id=tenant,
        field_id=field,
        effective_at="2026-12-10T00:00:00Z",
        data_available_at="2026-12-10T00:00:00Z",
        status="verified",
        evidence_level="lab_verified",
        layers=[{"depth_from_cm": 0, "depth_to_cm": 30}],
        completeness_score=0.2,
        quality_gate={"passed": True},
        selection_policy_version="synthetic-test",
    )
    execution = SoilExecutionRecord(
        tenant_id=tenant,
        field_id=field,
        decision_id=str(uuid4()),
        action_type="gypsum_rate",
        profile_hash=profile.profile_hash,
        approved_by=["reviewer"],
    )
    outcome = SoilOutcomeRecord(
        tenant_id=tenant,
        field_id=field,
        execution_id=execution.execution_id,
        effectiveness_score=0.6,
    )
    label = build_learning(outcome, execution, profile.model_dump(mode="json"))
    assert not label.eligible_for_training
    assert "verification_missing" in label.exclusion_reasons
    if historical_positive:
        label.eligible_for_training = True
        label.exclusion_reasons = []
    async with soil_db.scope() as conn:
        await conn.execute(
            """INSERT INTO soil_profile_snapshots
            (profile_id,profile_hash,contract_version,tenant_id,field_id,effective_at,
             data_available_at,status,evidence_level,completeness_score,quality_passed,
             selection_policy_version,snapshot)
            VALUES ($1,$2,'soil-profile.v1',$3,$4,$5,$6,$7,$8,0.2,true,$9,$10::jsonb)""",
            profile.profile_id,
            profile.profile_hash,
            tenant,
            field,
            profile.effective_at,
            profile.data_available_at,
            profile.status,
            profile.evidence_level,
            profile.selection_policy_version,
            profile.model_dump_json(),
        )
        await conn.execute(
            """INSERT INTO soil_execution_records
            (execution_id,tenant_id,field_id,decision_id,action_type,profile_hash,payload)
            VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb)""",
            execution.execution_id,
            tenant,
            field,
            execution.decision_id,
            execution.action_type,
            execution.profile_hash,
            execution.model_dump_json(),
        )
        await conn.execute(
            """INSERT INTO soil_outcome_records
            (outcome_id,tenant_id,field_id,execution_id,payload)
            VALUES ($1,$2,$3,$4,$5::jsonb)""",
            outcome.outcome_id,
            tenant,
            field,
            execution.execution_id,
            outcome.model_dump_json(),
        )
        await conn.execute(
            """INSERT INTO soil_learning_attributions
            (learning_id,tenant_id,field_id,outcome_id,execution_id,profile_hash,
             eligible_for_training,payload) VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb)""",
            label.learning_id,
            tenant,
            field,
            outcome.outcome_id,
            execution.execution_id,
            execution.profile_hash,
            label.eligible_for_training,
            label.model_dump_json(),
        )

    monkeypatch.setattr(main, "AGENT_TOKEN", "synthetic-token")
    monkeypatch.setattr(main, "_pool", soil_db.pool)
    monkeypatch.setattr(main, "_require_field_tenant", AsyncMock(return_value=tenant))
    request = {
        "name": "synthetic",
        "version": "v1",
        "feature_schema_version": "f1",
        "target_schema_version": "t1",
        "learning_rows": [{"learning_id": label.learning_id}],
    }
    token = main._REQ_TENANT.set(tenant)
    try:
        if historical_positive:
            with pytest.raises(HTTPException) as exc:
                await create_learning_dataset(request, "synthetic-token")
            assert exc.value.status_code == 503
        else:
            result = await create_learning_dataset(request, "synthetic-token")
        async with soil_db.scope() as conn:
            rows = await conn.fetch(
                "SELECT eligible_for_training,payload FROM soil_learning_datasets WHERE tenant_id=$1",
                tenant,
            )
            stored = await conn.fetchval(
                "SELECT payload FROM soil_learning_attributions WHERE learning_id=$1",
                label.learning_id,
            )
            assert json.loads(stored) == label.model_dump(mode="json")
            if historical_positive:
                assert not rows
            else:
                assert len(rows) == 1 and not rows[0]["eligible_for_training"]
                persisted = json.loads(rows[0]["payload"])
                assert result == persisted
                assert not persisted["source_learning_ids"]
                assert persisted["excluded_learning_rows"] == {
                    label.learning_id: label.exclusion_reasons
                }
        async with soil_db.scope(soil_db.other_tenant) as conn:
            assert not await conn.fetchval(
                "SELECT COUNT(*) FROM soil_learning_datasets WHERE tenant_id=$1", tenant
            )
    finally:
        main._REQ_TENANT.reset(token)
        async with soil_db.scope() as conn:
            await conn.execute("DELETE FROM soil_learning_datasets WHERE tenant_id=$1", tenant)
