"""P4 child evidence writes must prove the parent's field and tenant."""

import json

import p4_store
import pytest

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "child_table,case,reason",
    [
        ("soil_verification_records", "other_field", "execution reference unavailable"),
        ("soil_outcome_records", "other_tenant", "execution reference unavailable"),
        ("soil_outcome_records", "invalid_verification", "verification reference unavailable"),
    ],
)
async def test_parent_refusal_precedes_insert(soil_db, child_table, case, reason):
    tenant = soil_db.tenant
    parent_tenant = soil_db.other_tenant if case == "other_tenant" else tenant
    parent_field = "pivot-b" if case == "other_field" else "pivot-a"
    execution_id = f"{tenant}-execution"
    payload = {"execution_id": execution_id, "tenant_id": parent_tenant, "field_id": parent_field}

    async with soil_db.scope(parent_tenant) as conn:
        await conn.execute(
            """INSERT INTO soil_execution_records
            (execution_id,tenant_id,field_id,decision_id,action_type,profile_hash,payload)
            VALUES ($1,$2,$3,$4,'gypsum_rate','h',$5::jsonb)""",
            execution_id,
            parent_tenant,
            parent_field,
            f"{tenant}-decision",
            json.dumps(payload),
        )

    extra = {"execution_id": execution_id}
    key = "verification_id"
    if child_table == "soil_outcome_records":
        key = "outcome_id"
        extra["verification_id"] = (
            f"{tenant}-missing-verification" if case == "invalid_verification" else None
        )
    record_id = f"{tenant}-child"
    with pytest.raises(p4_store.P4EvidenceWriteConflict, match=reason):
        await p4_store.insert_p4_evidence(
            soil_db.pool,
            table=child_table,
            id_column=key,
            record_id=record_id,
            tenant_id=tenant,
            field_id="pivot-a",
            payload={},
            extra=extra,
        )
    assert (
        await p4_store.get(
            soil_db.pool, table=child_table, id_column=key, record_id=record_id, tenant_id=tenant
        )
        is None
    )
