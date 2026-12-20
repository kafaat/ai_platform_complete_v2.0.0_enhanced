"""Owner SQL proof using real decisions, append-only approval rows and wrong-tenant reads."""

import asyncio
import json
import os
from uuid import uuid4

import pytest

pytestmark = pytest.mark.skipif(
    not os.getenv("DATABASE_URL"), reason="requires migrated decision database"
)


@pytest.mark.parametrize(
    "case",
    [
        "approved",
        "pending",
        "rejected",
        "wrong_digest",
        "wrong_tenant",
        "wrong_scope",
        "wrong_season",
        "wrong_type",
        "wrong_field",
        "wrong_lineage",
        "expired",
        "naive_expiry",
        "empty_plan",
    ],
)
def test_reviewed_soil_plan(case):
    import asyncpg
    import persistence as db

    async def verify():
        tenant, decision = str(uuid4()), str(uuid4())
        value = {
            "tenant_id": tenant,
            "field_id": "f",
            "season_id": "s",
            "candidate_lineage_id": "candidate",
            "soil_execution": {
                "planned": {"count": 1},
                "action_type": "sampling_plan",
                "profile_hash": "a" * 64,
                "valid_until": "2099-01-01T00:00:00Z",
            },
        }
        if case == "wrong_scope":
            value["tenant_id"] = str(uuid4())
        if case == "wrong_field":
            value["field_id"] = "other"
        if case == "wrong_season":
            value["season_id"] = "other"
        if case == "wrong_lineage":
            value["candidate_lineage_id"] = "different"
        if case == "expired":
            value["soil_execution"]["valid_until"] = "2001-01-01T00:00:00Z"
        if case == "naive_expiry":
            value["soil_execution"]["valid_until"] = "2099-01-01T00:00:00"
        if case == "empty_plan":
            value["soil_execution"]["planned"] = {}
        digest = "f" * 64 if case == "wrong_digest" else db.decision_value_digest(value)
        conn = await asyncpg.connect(os.environ["DATABASE_URL"])
        try:
            async with conn.transaction():
                await conn.execute(
                    "SELECT set_config('app.current_tenant',$1,true)", tenant
                )
                await conn.execute(
                    """INSERT INTO decision_record
                    (decision_id, tenant_id, field_id, season_id, decision_type, stage, decision_value,
                    review_state, candidate_lineage_id, decision_value_digest, created_by)
                    VALUES ($1,$2::uuid,'f','s',$3,'candidate',$4::jsonb,'pending_approval','candidate',$5,'maker')""",
                    decision,
                    tenant,
                    "other" if case == "wrong_type" else "soil_execution",
                    json.dumps(value),
                    digest,
                )
        finally:
            await conn.close()
        if case != "pending":
            result = await db.review_decision(
                tenant_id=tenant,
                decision_id=decision,
                action="reject" if case == "rejected" else "approve",
                new_state="rejected" if case == "rejected" else "approved",
                reason="owner proof",
                reviewed_by="reviewer",
                candidate_lineage_id="candidate",
                idempotency_key=decision,
                policy_version="soil-1",
                decision_value_digest=digest,
            )
            assert result["status"] == "ok"
        proof = await db.read_soil_execution_approval(
            tenant_id=str(uuid4()) if case == "wrong_tenant" else tenant,
            decision_id=decision,
        )
        if case == "approved":
            assert proof["review_id"] == result["review_id"]
            assert proof["planned"] == {"count": 1}
            assert proof["decision_value_digest"] == digest
        else:
            assert proof is None

    asyncio.run(verify())
