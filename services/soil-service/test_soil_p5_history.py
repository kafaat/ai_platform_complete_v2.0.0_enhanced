"""P5 must prove label exclusion at the persisted dataset, with real P4 replay."""

import json
from unittest.mock import AsyncMock
from uuid import uuid4

import main
import p4_store
import pytest
from fastapi import HTTPException
from p4_governance import build_learning
from p4_measurement_fixtures import verified_pair
from p5_history import DatasetUnavailable, load_training_dataset
from routers.p5_certification import create_learning_dataset

from shared.contracts.soil.p4 import SoilExecutionRecord, SoilOutcomeRecord, SoilVerificationRecord
from shared.contracts.soil.profile import SoilProfileSnapshot


async def seed(soil_db, i):
    tenant = soil_db.tenant
    field = f"pivot-{i % 5}"
    times, meta, labels, obs = verified_pair(tenant, field)
    for r in obs:
        r["observation_id"] = uuid4().hex
        r["source_id"] = uuid4().hex
    meta["evidence_ids"] = [r["observation_id"] for r in obs]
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
        **times,
    )
    verification = SoilVerificationRecord(
        tenant_id=tenant,
        field_id=field,
        execution_id=execution.execution_id,
        before={"ec": 5},
        after={"ec": 4},
        **meta,
    )
    outcome = SoilOutcomeRecord(
        tenant_id=tenant,
        field_id=field,
        execution_id=execution.execution_id,
        effectiveness_score=0.6,
        verification_id=verification.verification_id,
        **labels,
    )
    label = build_learning(
        outcome,
        execution,
        profile.model_dump(mode="json"),
        verification=verification,
        observations=obs,
    )
    assert label.eligible_for_training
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
        for r in obs:
            await conn.execute(
                """INSERT INTO soil_observations
            (observation_id,contract_version,tenant_id,field_id,property,value_json,unit,depth_from_cm,
            depth_to_cm,observed_at,received_at,source_type,source_id,procedure_id,quality_status,confidence,
            idempotency_key,provenance)
            VALUES($1,'soil-observation.v1',$2,$3,'ec',$4::jsonb,'dS/m',0,30,$5,$5,'laboratory',$6,$7,
            'accepted',1,$1,$8::jsonb)""",
                r["observation_id"],
                tenant,
                field,
                json.dumps(r["value"]),
                r["observed_at"],
                r["source_id"],
                r["procedure_id"],
                json.dumps(r["provenance"]),
            )
        await conn.execute(
            """INSERT INTO soil_verification_records
        (verification_id,tenant_id,field_id,execution_id,payload)
        VALUES ($1,$2,$3,$4,$5::jsonb)""",
            verification.verification_id,
            tenant,
            field,
            execution.execution_id,
            verification.model_dump_json(),
        )
        await conn.execute(
            """INSERT INTO soil_outcome_records
            (outcome_id,tenant_id,field_id,execution_id,payload,verification_id)
            VALUES ($1,$2,$3,$4,$5::jsonb,$6)""",
            outcome.outcome_id,
            tenant,
            field,
            execution.execution_id,
            outcome.model_dump_json(),
            verification.verification_id,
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

    return label.learning_id, obs[0]["observation_id"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_history_replays_rows_and_rejects_stale_labels(soil_db, monkeypatch):
    tenant = soil_db.tenant
    seeded = [await seed(soil_db, i) for i in range(30)]
    monkeypatch.setattr(main, "AGENT_TOKEN", "synthetic-token")
    monkeypatch.setattr(main, "_pool", soil_db.pool)
    monkeypatch.setattr(main, "_require_field_tenant", AsyncMock(return_value=tenant))
    request = {
        "name": "synthetic",
        "version": "v1",
        "feature_schema_version": "f1",
        "target_schema_version": "t1",
        "learning_rows": [{"learning_id": lid} for lid, _ in seeded],
    }
    token = main._REQ_TENANT.set(tenant)
    try:
        result = await create_learning_dataset(request, "synthetic-token")
        assert result["eligible_for_training"] is True
        assert sorted(lid for lid, _ in seeded) == result["source_learning_ids"]
        assert [result[k] for k in ["train_count", "validation_count", "test_count"]] == [21, 4, 5]
        ref = {"revalidate_dataset_id": result["dataset_id"]}
        original = p4_store.get_learning_attribution

        async def verify_snapshot(pool, **kwargs):
            async with pool.acquire() as conn:
                assert await conn.fetchval("SHOW transaction_isolation") == "repeatable read"
                assert await conn.fetchval("SHOW transaction_read_only") == "on"
            return await original(pool, **kwargs)

        monkeypatch.setattr(p4_store, "get_learning_attribution", verify_snapshot)
        resp = await create_learning_dataset(ref, "synthetic-token")
        assert resp.status_code == 200 and json.loads(resp.body) == result
        _, rows = await load_training_dataset(
            soil_db.pool,
            tenant_id=tenant,
            dataset_id=result["dataset_id"],
            field_owner=main._require_field_tenant,
        )
        assert sorted(row["learning_id"] for row in rows) == result["source_learning_ids"]
        assert len(rows) == 30 and all(row["eligible_for_training"] is True for row in rows)
        with pytest.raises(HTTPException) as bad:
            await create_learning_dataset({**ref, "learning_rows": []}, "synthetic-token")
        assert bad.value.status_code == 422
        other = main._REQ_TENANT.set(soil_db.other_tenant)
        try:
            with pytest.raises(HTTPException) as foreign:
                await create_learning_dataset(ref, "synthetic-token")
            assert foreign.value.status_code == 404
        finally:
            main._REQ_TENANT.reset(other)
        async with soil_db.scope() as c:
            await c.execute(
                """INSERT INTO soil_observation_supersessions
                (tenant_id,superseded_observation_id,replacement_observation_id)
                VALUES($1,$2,$3)""",
                tenant,
                seeded[0][1],
                seeded[5][1],
            )
        with pytest.raises(HTTPException) as stale:
            await create_learning_dataset(ref, "synthetic-token")
        assert stale.value.status_code == 409
        with pytest.raises(DatasetUnavailable):
            await load_training_dataset(
                soil_db.pool,
                tenant_id=tenant,
                dataset_id=result["dataset_id"],
                field_owner=main._require_field_tenant,
            )
        monkeypatch.setattr(p4_store, "get_learning_attribution", original)
        request["version"] = "v2"
        with pytest.raises(HTTPException) as exc:
            await create_learning_dataset(request, "synthetic-token")
        assert exc.value.status_code == 503
        async with soil_db.scope() as c:
            assert 1 == await c.fetchval(
                "SELECT count(*) FROM soil_learning_datasets WHERE tenant_id=$1", tenant
            )
            assert result == json.loads(
                await c.fetchval(
                    "SELECT payload FROM soil_learning_datasets WHERE tenant_id=$1", tenant
                )
            )
    finally:
        main._REQ_TENANT.reset(token)
        async with soil_db.scope() as c:
            await c.execute("DELETE FROM soil_learning_datasets WHERE tenant_id=$1", tenant)
            await c.execute("DELETE FROM soil_observation_supersessions WHERE tenant_id=$1", tenant)
