"""Read real v155/v159 measurements at P4 creation and P5 replay."""

import json
from uuid import uuid4

import p4_store
import pytest
from test_soil_p5_learning_replay_source import owner_row


@pytest.mark.integration
async def test_superseded_evidence_no_longer_certifies_old_label(soil_db):
    row = owner_row()
    t = soil_db.tenant
    f = row["field_id"]
    e, v, o, learning_id = (
        row[k + "_id"] for k in ("execution", "verification", "outcome", "learning")
    )
    for key in ["execution", "verification", "outcome", "profile", "payload"]:
        row[key]["tenant_id"] = t
    ids = [uuid4().hex for _ in range(3)]
    row["verification"]["evidence_ids"] = ids[:2]
    h = uuid4().hex + uuid4().hex
    for key in ["execution", "profile"]:
        row[key]["profile_hash"] = h
    row["payload"]["source_profile_hash"] = h
    row["payload"]["feature_snapshot"]["profile_hash"] = h
    row["profile"]["profile_id"] = uuid4().hex
    async with soil_db.scope() as c:
        for i, obs in enumerate([*row["observations"], row["observations"][1]]):
            await c.execute(
                """INSERT INTO soil_observations
                (observation_id, contract_version,tenant_id,field_id,property,value_json,unit,
                depth_from_cm,depth_to_cm,observed_at,received_at,source_type,source_id,procedure_id,
                quality_status,confidence,idempotency_key,provenance)
                VALUES($1,'soil-observation.v1',$2,$3,'ec',$4,'dS/m',0,30,$5,$5,'laboratory',
                $6,$7,'accepted',1,$1,$8)""",
                ids[i],
                t,
                f,
                json.dumps(obs["value"]),
                obs["observed_at"],
                obs["source_id"],
                obs["procedure_id"],
                json.dumps(obs["provenance"]),
            )
        await c.execute(
            """INSERT INTO soil_profile_snapshots
            (profile_id,profile_hash,contract_version,tenant_id,field_id,effective_at,
             data_available_at,status,evidence_level,completeness_score,quality_passed,
             selection_policy_version,snapshot)
            VALUES ($1,$2,'soil-profile.v1',$3,$4,'2026-12-10','2026-12-10',$5,$6,0.2,true,'synthetic-test',$7)""",
            row["profile"]["profile_id"],
            h,
            t,
            f,
            row["status"],
            row["evidence_level"],
            json.dumps(row["profile"]),
        )
        await c.execute(
            "INSERT INTO soil_execution_records VALUES($1,$2,$3,$4,$5,$6,$7)",
            e,
            t,
            f,
            row["decision_id"],
            row["action_type"],
            h,
            json.dumps(row["execution"]),
        )
        await c.execute(
            "INSERT INTO soil_verification_records VALUES($1,$2,$3,$4,$5)",
            v,
            t,
            f,
            e,
            json.dumps(row["verification"]),
        )
        await c.execute(
            "INSERT INTO soil_outcome_records VALUES($1,$2,$3,$4,$5,$6)",
            o,
            t,
            f,
            e,
            v,
            json.dumps(row["outcome"]),
        )

    async def read(tenant):
        return await p4_store.get_learning_attribution(
            soil_db.pool, learning_id=learning_id, tenant_id=tenant
        )

    records = await p4_store.get_p4_learning_inputs(
        soil_db.pool, tenant_id=t, field_id=f, execution_id=e, outcome_id=o
    )
    assert len(records["observations"]) == 2
    assert row["payload"]["eligible_for_training"]
    await p4_store.save_learning_attribution(
        soil_db.pool, payload=row["payload"], outcome_snapshot=row["outcome"]
    )
    assert await read(soil_db.other_tenant) is None
    assert await read(t) == row["payload"]
    try:
        async with soil_db.scope() as c:
            await c.execute(
                "INSERT INTO soil_observation_supersessions VALUES($1,$2,$3)", t, ids[1], ids[2]
            )
        with pytest.raises(p4_store.LearningSourceMismatch):
            await read(t)
        async with soil_db.scope() as c:
            assert (
                json.loads(
                    await c.fetchval(
                        "SELECT payload FROM soil_learning_attributions WHERE learning_id=$1",
                        learning_id,
                    )
                )
                == row["payload"]
            )
    finally:
        async with soil_db.scope() as c:
            await c.execute("DELETE FROM soil_observation_supersessions WHERE tenant_id=$1", t)
