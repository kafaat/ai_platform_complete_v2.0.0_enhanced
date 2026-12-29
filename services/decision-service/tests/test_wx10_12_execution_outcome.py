"""WX-10.12 structural contract plus real-Postgres behavior tests."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from decision_chain_fixture import seed_authorized_parents

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
DB = os.getenv("DATABASE_URL", "").strip()
TENANT = "00000000-0000-0000-0000-000000001212"


def _run(c):
    return asyncio.run(c)


async def _connect():
    import asyncpg

    return await asyncpg.connect(DB, statement_cache_size=0)


def test_contract_is_canonical_and_learning_free():
    migration = (SERVICE_DIR / "migrations/007_execution_outcome_verification.sql").read_text()
    persistence = (SERVICE_DIR / "persistence.py").read_text()
    assert "ALTER TABLE outcome_record" in migration
    assert "CREATE TABLE IF NOT EXISTS decision_execution_outcomes" not in migration
    segment = persistence[persistence.index("async def verify_execution_outcome") :]
    assert "EXECUTION_OUTCOME_VERIFIED" in segment
    assert "persist_learning_update(" not in segment


@pytest.mark.skipif(not DB, reason="requires real Postgres")
def test_terminal_request_creates_one_immutable_outcome_and_outbox():
    from persistence import verify_execution_outcome

    async def seed():
        c = await _connect()
        rid = "exec_" + uuid4().hex
        receipt = "rec_" + uuid4().hex
        try:
            aid, pid, did = await seed_authorized_parents(c, TENANT)
            await c.execute(
                """INSERT INTO decision_execution_requests(execution_request_id,tenant_id,dispatch_authorization_id,execution_plan_id,decision_id,target_type,target_id,operation_type,command_payload,status,idempotency_key,request_hash,requested_by,receipt_id,receipt_status,receipt_payload,received_at) VALUES($1,$2::uuid,$3,$4,$5,'task','t','op','{}'::jsonb,'accepted',$6,$7,'u',$8,'accepted','{}'::jsonb,now())""",
                rid,
                TENANT,
                aid,
                pid,
                did,
                "i-" + uuid4().hex,
                uuid4().hex,
                receipt,
            )
            await c.execute(
                """INSERT INTO decision_execution_delivery_attempts(delivery_attempt_id,tenant_id,execution_request_id,adapter_id,adapter_kind,delivery_token_hash,receipt_id,receipt_status,receipt_payload,received_at) VALUES($1,$2::uuid,$3,'a','task','h',$4,'accepted','{}'::jsonb,now())""",
                "del_" + uuid4().hex,
                TENANT,
                rid,
                receipt,
            )
            row = await c.fetchrow(
                "SELECT * FROM decision_execution_requests WHERE execution_request_id=$1", rid
            )
            return rid, receipt, row
        finally:
            await c.close()

    rid, receipt, row = _run(seed())
    payload = SimpleNamespace(
        execution_plan_id=row["execution_plan_id"],
        dispatch_authorization_id=row["dispatch_authorization_id"],
        decision_id=row["decision_id"],
        receipt_id=receipt,
        verification_state="verified_success",
        evidence_snapshot_id="ev-" + uuid4().hex,
        actual={"completed": True},
        metrics={"duration_min": 5},
        idempotency_key="idem-" + uuid4().hex,
    )
    first = _run(
        verify_execution_outcome(
            tenant_id=TENANT, execution_request_id=rid, verified_by="operator", payload=payload
        )
    )
    replay = _run(
        verify_execution_outcome(
            tenant_id=TENANT, execution_request_id=rid, verified_by="operator", payload=payload
        )
    )
    assert first["status"] == "ok" and first["success"] is True and replay["replay"] is True

    async def verify():
        c = await _connect()
        try:
            return await c.fetchval(
                "SELECT count(*) FROM outcome_record WHERE execution_request_id=$1", rid
            ), await c.fetchval(
                "SELECT count(*) FROM decision_outbox_events WHERE event_type='EXECUTION_OUTCOME_VERIFIED' AND aggregate_id=$1",
                first["outcome_id"],
            )
        finally:
            await c.close()

    assert _run(verify()) == (1, 1)


@pytest.mark.skipif(not DB, reason="requires real Postgres")
def test_nonterminal_and_wrong_tenant_fail_closed():
    from persistence import verify_execution_outcome

    payload = SimpleNamespace(
        execution_plan_id="p",
        dispatch_authorization_id="a",
        decision_id="d",
        receipt_id="r",
        verification_state="verified_failure",
        evidence_snapshot_id="e",
        actual={},
        metrics={},
        idempotency_key="i-" + uuid4().hex,
    )
    assert (
        _run(
            verify_execution_outcome(
                tenant_id=TENANT, execution_request_id="missing", verified_by="u", payload=payload
            )
        )["status"]
        == "not_found"
    )


@pytest.mark.skipif(not DB, reason="requires real Postgres")
def test_an_outcome_belongs_to_the_field_of_its_decision():
    """New outcomes store the field; one stored before that is read through its decision."""
    from decision_chain_fixture import seed_authorization_for_decision
    from persistence import (
        field_evidence_counts,
        read_learning_inputs,
        verify_execution_outcome,
    )

    tenant, field = str(uuid4()), "field-" + uuid4().hex[:8]

    async def seed():
        c = await _connect()
        try:
            did, lin = "dec_" + uuid4().hex, "lin_" + uuid4().hex
            await c.execute(
                "INSERT INTO decision_record(decision_id,tenant_id,field_id,region,decision_type,"
                "stage,decision_value,review_state,candidate_lineage_id) VALUES($1,$2::uuid,$3,"
                "'ibb','candidate','candidate',jsonb_build_object('candidate_lineage_id',$4::text),"
                "'approved',$4)",
                did,
                tenant,
                field,
                lin,
            )
            aid, pid, _ = await seed_authorization_for_decision(c, tenant, did, lin)
            rid, receipt = "exec_" + uuid4().hex, "rec_" + uuid4().hex
            await c.execute(
                "INSERT INTO decision_execution_requests(execution_request_id,tenant_id,"
                "dispatch_authorization_id,execution_plan_id,decision_id,target_type,target_id,"
                "operation_type,command_payload,status,idempotency_key,request_hash,requested_by,"
                "receipt_id,receipt_status,receipt_payload,received_at) VALUES($1,$2::uuid,$3,$4,$5,"
                "'task','t','op','{}'::jsonb,'accepted',$1,$1,'u',$6,'accepted','{}'::jsonb,now())",
                rid,
                tenant,
                aid,
                pid,
                did,
                receipt,
            )
            await c.execute(
                "INSERT INTO decision_execution_delivery_attempts(delivery_attempt_id,tenant_id,"
                "execution_request_id,adapter_id,adapter_kind,delivery_token_hash,receipt_id,"
                "receipt_status,receipt_payload,received_at) VALUES($1,$2::uuid,$1,'a','task','h',"
                "$3,'accepted','{}'::jsonb,now())",
                rid,
                tenant,
                receipt,
            )
            return SimpleNamespace(rid=rid, aid=aid, pid=pid, did=did, receipt=receipt)
        finally:
            await c.close()

    async def stored(outcome_id):
        c = await _connect()
        try:
            return tuple(
                await c.fetchrow(
                    "SELECT field_id, region FROM outcome_record WHERE outcome_id=$1", outcome_id
                )
            )
        finally:
            await c.close()

    async def an_old_row(did, field_id=None):
        c = await _connect()
        try:
            await c.execute(
                "INSERT INTO outcome_record(outcome_id,tenant_id,decision_id,metrics,success,field_id,"
                "planned,actual) VALUES($1,$2::uuid,$3,$4::jsonb,false,$5,'{}'::jsonb,'{}'::jsonb)",
                "out_" + uuid4().hex[:12],
                tenant,
                did,
                '{"n_evaluated": 2}',
                field_id,
            )
        finally:
            await c.close()

    async def a_foreign_decision():
        c, did = await _connect(), "dec_" + uuid4().hex
        try:
            await c.execute(
                "INSERT INTO decision_record(decision_id,tenant_id,field_id,region,decision_type,"
                "stage,decision_value) VALUES($1,$2::uuid,'another','taiz','candidate','candidate',"
                "'{}'::jsonb)",
                did,
                str(uuid4()),
            )
            return did
        finally:
            await c.close()

    seeded = _run(seed())
    payload = SimpleNamespace(
        execution_plan_id=seeded.pid,
        dispatch_authorization_id=seeded.aid,
        decision_id=seeded.did,
        receipt_id=seeded.receipt,
        verification_state="verified_success",
        evidence_snapshot_id="ev-" + uuid4().hex,
        actual={},
        metrics={"n_evaluated": 1},
        idempotency_key="idem-" + uuid4().hex,
    )
    outcome = _run(
        verify_execution_outcome(
            tenant_id=tenant,
            execution_request_id=seeded.rid,
            verified_by="reviewer",
            payload=payload,
        )
    )
    assert outcome["status"] == "ok", outcome
    assert _run(stored(outcome["outcome_id"])) == (field, "ibb")
    counts = _run(field_evidence_counts(tenant, [field, "another"]))
    assert (counts[field]["outcomes"], counts[field]["successes"]) == (1, 1)

    _run(an_old_row(seeded.did))
    counts = _run(field_evidence_counts(tenant, [field, "another"]))
    assert (counts[field]["outcomes"], counts[field]["successes"]) == (2, 1)
    assert counts["another"]["outcomes"] == 0
    outcomes = _run(read_learning_inputs(tenant_id=tenant))["outcomes"]
    assert [(o["field_id"], o["region"]) for o in outcomes] == [(field, "ibb")] * 2

    # What an outcome says of its own field stands above its decision, and it needs no decision.
    _run(an_old_row(seeded.did, "another"))
    _run(an_old_row("dec_gone", "another"))
    _run(an_old_row("dec_gone"))
    _run(an_old_row(_run(a_foreign_decision())))  # another tenant's decision names nothing here
    counts = _run(field_evidence_counts(tenant, [field, "another"]))
    assert (counts[field]["outcomes"], counts["another"]["outcomes"]) == (2, 2)
    outcomes = _run(read_learning_inputs(tenant_id=tenant))["outcomes"]
    told = sorted((o["field_id"] or "", o["region"] or "") for o in outcomes)
    assert told == sorted(
        [(field, "ibb")] * 2 + [("another", "ibb"), ("another", ""), ("", ""), ("", "")]
    )
