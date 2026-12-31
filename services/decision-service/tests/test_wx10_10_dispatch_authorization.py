"""WX-10.10 dispatch-authorization boundary against real Postgres."""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

DB = os.getenv("DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(not DB, reason="requires real Postgres")
TENANT = "00000000-0000-0000-0000-000000001010"
OTHER = "00000000-0000-0000-0000-000000002010"


def _run(coro):
    # Every asyncio.run owns a loop, as does each decision-service pool.
    # Release pooled connections on that same loop, including failed assertions.
    async def managed():
        from persistence import close_pools

        try:
            return await coro
        finally:
            await close_pools()

    return asyncio.run(managed())


async def _connect():
    import asyncpg

    return await asyncpg.connect(DB, statement_cache_size=0)


async def _seed(*, state="approved", tenant=TENANT):
    decision_id = "dec_" + uuid4().hex
    review_id = "rev_" + uuid4().hex
    lineage = "lin_" + uuid4().hex
    plan_id = "xplan_" + uuid4().hex
    conn = await _connect()
    try:
        await conn.execute(
            """INSERT INTO decision_record
               (decision_id,tenant_id,decision_type,stage,decision_value,review_state,candidate_lineage_id)
               VALUES ($1,$2::uuid,'crop_decision_candidate','candidate',$3::jsonb,$4,$5)""",
            decision_id,
            tenant,
            json.dumps({"candidate_lineage_id": lineage}),
            state,
            lineage,
        )
        await conn.execute(
            """INSERT INTO decision_reviews
               (review_id,decision_id,tenant_id,action,previous_state,new_state,reason,reviewed_by,
                candidate_lineage_id,idempotency_key,request_hash,policy_version)
               VALUES ($1,$2,$3::uuid,$4,'pending_approval',$5,'ok','reviewer',$6,$7,$8,'p1')""",
            review_id,
            decision_id,
            tenant,
            "approve" if state == "approved" else "reject",
            state,
            lineage,
            "seed-" + uuid4().hex,
            uuid4().hex,
        )
        await conn.execute(
            """INSERT INTO decision_execution_plans
               (execution_plan_id,tenant_id,decision_id,review_id,candidate_lineage_id,
                operation_type,status,idempotency_key,request_hash,created_by)
               VALUES ($1,$2::uuid,$3,$4,$5,'irrigation','planned',$6,$7,'planner')""",
            plan_id,
            tenant,
            decision_id,
            review_id,
            lineage,
            "plan-" + uuid4().hex,
            uuid4().hex,
        )
        return plan_id, decision_id, review_id, lineage
    finally:
        await conn.close()


def _payload(**over):
    values = dict(
        expected_plan_state="planned",
        policy_version="dispatch-policy-v1",
        weather_snapshot_id="wx-snapshot-1",
        resource_snapshot_id="resource-snapshot-1",
        authorization_reason="operator verified",
    )
    values.update(over)
    return SimpleNamespace(**values)


def _authorize(plan_id, decision_id, review_id, lineage, **over):
    from persistence import authorize_dispatch

    args = dict(
        tenant_id=TENANT,
        execution_plan_id=plan_id,
        decision_id=decision_id,
        review_id=review_id,
        candidate_lineage_id=lineage,
        idempotency_key="idem-" + uuid4().hex,
        authorized_by="operations-manager",
        payload=_payload(),
    )
    args.update(over)
    return authorize_dispatch(**args)


def test_planned_approved_source_creates_one_authorization_and_outbox():
    plan, did, rid, lin = _run(_seed())
    res = _run(_authorize(plan, did, rid, lin))
    assert res["status"] == "ok" and res["authorization_state"] == "authorized"
    assert res["authoritative"] is True and res["persisted"] is True

    async def counts():
        conn = await _connect()
        try:
            return (
                await conn.fetchval(
                    "SELECT count(*) FROM decision_dispatch_authorizations WHERE execution_plan_id=$1",
                    plan,
                ),
                await conn.fetchval(
                    """SELECT count(*) FROM decision_outbox_events
                       WHERE event_type='DISPATCH_AUTHORIZATION_CREATED'
                         AND payload->>'execution_plan_id'=$1""",
                    plan,
                ),
            )
        finally:
            await conn.close()

    assert _run(counts()) == (1, 1)


def test_rejected_decision_conflicts():
    plan, did, rid, lin = _run(_seed(state="rejected"))
    assert _run(_authorize(plan, did, rid, lin)) == {
        "status": "conflict",
        "reason": "decision_not_approved",
    }


def test_wrong_tenant_is_not_found_without_oracle():
    plan, did, rid, lin = _run(_seed(tenant=OTHER))
    assert _run(_authorize(plan, did, rid, lin))["status"] == "not_found"


def test_source_identity_mismatches_conflict():
    plan, did, rid, lin = _run(_seed())
    assert _run(_authorize(plan, "wrong", rid, lin))["reason"] == "decision_id_mismatch"
    assert _run(_authorize(plan, did, "wrong", lin))["reason"] == "review_id_mismatch"
    assert _run(_authorize(plan, did, rid, "wrong"))["reason"] == "candidate_lineage_mismatch"


def test_idempotent_replay_and_payload_mismatch():
    plan, did, rid, lin = _run(_seed())
    key = "idem-" + uuid4().hex
    first = _run(_authorize(plan, did, rid, lin, idempotency_key=key))
    replay = _run(_authorize(plan, did, rid, lin, idempotency_key=key))
    assert replay["replay"] is True
    assert replay["dispatch_authorization_id"] == first["dispatch_authorization_id"]
    changed = _payload(weather_snapshot_id="wx-snapshot-2")
    assert _run(_authorize(plan, did, rid, lin, idempotency_key=key, payload=changed)) == {
        "status": "conflict",
        "reason": "idempotency_key_payload_mismatch",
    }


def test_two_concurrent_authorizations_yield_one_record():
    plan, did, rid, lin = _run(_seed())

    async def race():
        from persistence import authorize_dispatch

        common = dict(
            tenant_id=TENANT,
            execution_plan_id=plan,
            decision_id=did,
            review_id=rid,
            candidate_lineage_id=lin,
            authorized_by="operations-manager",
            payload=_payload(),
        )
        return await asyncio.gather(
            authorize_dispatch(idempotency_key="a-" + uuid4().hex, **common),
            authorize_dispatch(idempotency_key="b-" + uuid4().hex, **common),
        )

    results = _run(race())
    assert sum(r["status"] == "ok" for r in results) == 1
    assert sum(r["status"] == "conflict" for r in results) == 1


def test_dispatch_authorization_is_append_only():
    import asyncpg

    plan, did, rid, lin = _run(_seed())
    res = _run(_authorize(plan, did, rid, lin))

    async def mutate(sql):
        conn = await _connect()
        try:
            await conn.execute(sql, res["dispatch_authorization_id"])
        finally:
            await conn.close()

    for sql in (
        "UPDATE decision_dispatch_authorizations SET policy_version='x' WHERE dispatch_authorization_id=$1",
        "DELETE FROM decision_dispatch_authorizations WHERE dispatch_authorization_id=$1",
    ):
        with pytest.raises(asyncpg.PostgresError):
            _run(mutate(sql))


# ── separation of duties (DECISION_REQUIRE_SEPARATION_OF_DUTIES) ───────────────────────────
def test_the_reviewer_cannot_authorize_dispatch_when_sod_is_on(monkeypatch):
    monkeypatch.setenv("DECISION_REQUIRE_SEPARATION_OF_DUTIES", "true")
    plan, did, rid, lin = _run(_seed())
    res = _run(_authorize(plan, did, rid, lin, authorized_by="Reviewer"))
    assert res == {"status": "forbidden", "reason": "separation_of_duties_violation"}
    assert _run(_authorize(plan, did, rid, lin))["status"] == "ok"


def test_the_reviewer_may_authorize_when_sod_is_off(monkeypatch):
    monkeypatch.setenv("DECISION_REQUIRE_SEPARATION_OF_DUTIES", "false")
    plan, did, rid, lin = _run(_seed())
    assert _run(_authorize(plan, did, rid, lin, authorized_by="reviewer"))["status"] == "ok"


async def _versioned_plan(
    *,
    different_version=False,
    expired=False,
    refs=None,
    task=False,
    learning=False,
    reviewer="reviewer",
    field=None,
    issued=None,
    valve=None,
    operation="irrigation",
):
    from persistence import decision_value_digest

    field = field or "e01-" + uuid4().hex
    plan, decision, review, lineage = [uuid4().hex for _ in range(4)]
    value = {**(issued or {"season_id": "current"}), "candidate_lineage_id": lineage}
    if refs is not None:
        value["dispatch_evidence"] = refs
    digest = decision_value_digest(value)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", TENANT)
            if learning:
                for spec in (
                    "decision_agronomic_context_snapshots VALUES "
                    "($1,$2::uuid,$3,'current',now(),'v1','v1','{}',$4,'owner',now(),$1,$4)",
                    "decision_vegetation_snapshots VALUES "
                    "($1,$2::uuid,$3,'current','v1',$4,now(),now(),'{}','{}','{}',now())",
                    "decision_field_historical_context_snapshots VALUES "
                    "($1,$2::uuid,$3,'current',now(),now()-interval '2 days',now(),'v1','{}',$4,"
                    "'owner',now(),$1,$4)",
                    "decision_feature_manifests VALUES "
                    "($1,$2::uuid,$3,now(),now(),$4,'owner',now(),$1,$4)",
                ):
                    scope = [value["season_id"]] if "'current'" in spec else []
                    await conn.execute(
                        "INSERT INTO " + spec.replace("'current'", "$5"),
                        decision,
                        TENANT,
                        field,
                        digest,
                        *scope,
                    )
            await conn.execute(
                """INSERT INTO decision_record
                 (decision_id,tenant_id,field_id,decision_type,stage,decision_value,review_state,
                  candidate_lineage_id,decision_value_digest,agronomic_context_snapshot_id,
                  vegetation_snapshot_id,field_historical_context_snapshot_id,feature_manifest_id,
                  feature_manifest_hash,season_id,crop_id,cultivar_id)
                 VALUES ($1,$2::uuid,$3,'irrigation','candidate',$4::jsonb,'approved',$5,$6,
                         $7,$7,$7,$7,$8,$9,'wheat','variety')""",
                decision,
                TENANT,
                field,
                json.dumps(value),
                lineage,
                digest,
                decision if learning else None,
                digest if learning else None,
                value["season_id"] if learning else None,
            )
            await conn.execute(
                """INSERT INTO decision_reviews
                 (review_id,decision_id,tenant_id,action,previous_state,new_state,reason,reviewed_by,
                  candidate_lineage_id,idempotency_key,request_hash,policy_version,approved_decision_value_digest)
                 VALUES ($1,$2,$3::uuid,'approve','pending_approval','approved','ok',$7,
                         $4,$5,$6,'review-policy',$6)""",
                review,
                decision,
                TENANT,
                lineage,
                uuid4().hex,
                digest,
                reviewer,
            )
            if issued:
                return field, (None, decision, review, lineage)
            await conn.execute(
                """INSERT INTO decision_execution_plans
                 (execution_plan_id,tenant_id,decision_id,review_id,candidate_lineage_id,decision_value_digest,
                  operation_type,status,idempotency_key,request_hash,created_by,planned_end,required_resources,
                  target_zone_ids)
                 VALUES ($1,$2::uuid,$3,$4,$5,$6,$11,'planned',$7,$8,'planner',
                         now()+CASE WHEN $9::boolean THEN interval '-1 day' ELSE interval '1 day' END,$10::jsonb,$12::jsonb)""",
                plan,
                TENANT,
                decision,
                review,
                lineage,
                ("0" * 64 if different_version else digest),
                uuid4().hex,
                "1" * 64,
                expired,
                json.dumps(
                    [{"target_type": "task", "target_id": "operator"}]
                    if task
                    else [{"device_id": valve}]
                    if valve
                    else []
                ),
                operation,
                json.dumps([] if operation == "irrigation" else [field]),
            )
        return field, (plan, decision, review, lineage)
    finally:
        await conn.close()


def test_e01_field_and_season_readback_after_concurrent_same_key_grant():
    from persistence import list_review_queue

    async def case():
        field, chain = await _versioned_plan()
        key = uuid4().hex

        async def reload(f=field):
            return await list_review_queue(tenant_id=TENANT, field_id=f, season_id="current")

        (initial,) = await reload()
        assert (
            initial["execution_plan"] is None and initial["plan_history"]["authorization"] is None
        )
        receipts = await asyncio.gather(
            *(_authorize(*chain, idempotency_key=key) for _ in range(2))
        )
        assert sorted(r["replay"] for r in receipts) == [False, True]
        assert not await reload("other-" + field)
        (after,) = await reload()
        history = after["plan_history"]
        assert history["review_id"] == chain[2] and not history["expired"]
        authorization = history["authorization"]
        assert (
            authorization["dispatch_authorization_id"] == receipts[0]["dispatch_authorization_id"]
        )
        assert authorization["weather_snapshot_id"] == _payload().weather_snapshot_id
        assert authorization["resource_snapshot_id"] == _payload().resource_snapshot_id
        assert authorization["policy_version"] == _payload().policy_version
        assert not {"command_payload", "authorized_by", "idempotency_key"} & authorization.keys()
        conn = await _connect()
        try:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", TENANT)
                assert not await conn.fetchval(
                    "SELECT EXISTS(SELECT FROM decision_execution_requests WHERE dispatch_authorization_id=$1)",
                    authorization["dispatch_authorization_id"],
                )
        finally:
            await conn.close()

    _run(case())


@pytest.mark.parametrize(
    "change,reason",
    [("different_version", "dispatch_evidence_mismatch"), ("expired", "plan_expired")],
)
def test_e01_invalid_evidence_is_not_an_active_authorization(change, reason):
    from persistence import list_review_queue

    async def case():
        field, chain = await _versioned_plan(**{change: True})
        refusal = await _authorize(*chain)
        assert refusal == {"status": "conflict", "reason": reason}
        (item,) = await list_review_queue(tenant_id=TENANT, field_id=field, season_id="current")
        if change == "expired":
            assert item["plan_history"]["expired"] and not item["plan_history"]["authorization"]
        else:
            assert item["plan_history"] is None

    _run(case())


@pytest.mark.parametrize("proof", ["accepted_only", "wrong_receipt", "verified_task", "equipment"])
def test_e02_readonly_execution_chain_never_converts_delivery_into_success(proof):
    from persistence import list_review_queue

    async def case():
        field, chain = await _versioned_plan()
        plan, decision, _, _ = chain
        grant = (await _authorize(*chain))["dispatch_authorization_id"]
        request, attempt, receipt, outcome, attribution = [uuid4().hex for _ in range(5)]
        kind = "equipment" if proof == "equipment" else "task"
        conn = await _connect()
        try:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", TENANT)
                await conn.execute(
                    """INSERT INTO decision_execution_requests
                      (execution_request_id,tenant_id,dispatch_authorization_id,execution_plan_id,decision_id,
                       target_type,target_id,operation_type,status,idempotency_key,request_hash,requested_by,
                       receipt_id,receipt_status,received_at)
                      VALUES ($1,$2::uuid,$3,$4,$5,$6,'test','irrigation','accepted',$1,'hash','user',
                              $7,'accepted',now())""",
                    request,
                    TENANT,
                    grant,
                    plan,
                    decision,
                    kind,
                    receipt,
                )
                await conn.execute(
                    """INSERT INTO decision_execution_delivery_attempts
                      (delivery_attempt_id,tenant_id,execution_request_id,adapter_id,adapter_kind,
                       delivery_token_hash,receipt_id,receipt_status,received_at)
                      VALUES ($1,$2::uuid,$3,'test',$4,'private',$5,'accepted',now())""",
                    attempt,
                    TENANT,
                    request,
                    kind,
                    "different-" + uuid4().hex if proof == "wrong_receipt" else receipt,
                )
                if proof != "accepted_only":
                    await conn.execute(
                        """INSERT INTO outcome_record
                          (outcome_id,tenant_id,decision_id,execution_request_id,execution_plan_id,
                           dispatch_authorization_id,receipt_id,verification_state,evidence_snapshot_id,
                           verified_by,verified_at,success,planned,actual,metrics)
                          VALUES ($1,$2::uuid,$3,$4,$5,$6,$7,'verified_success','evidence','u',now(),true,
                                  '{"operation":"irrigation"}'::jsonb,'{"observed":true}'::jsonb,'{}'::jsonb)""",
                        outcome,
                        TENANT,
                        decision,
                        request,
                        plan,
                        grant,
                        receipt,
                    )
                if proof == "verified_task":
                    await conn.execute(
                        """INSERT INTO decision_learning_attributions
                         (learning_attribution_id,tenant_id,outcome_id,decision_id,execution_request_id,
                          field_id,season_id,crop_id,cultivar_id,agronomic_context_snapshot_id,
                          vegetation_snapshot_id,field_historical_context_snapshot_id,feature_manifest_id,
                          feature_manifest_hash,model_id,label,evidence_snapshot_id,idempotency_key,request_hash,
                          attributed_by)
                         SELECT $1,d.tenant_id,$3,d.decision_id,$5,d.field_id,d.season_id,d.crop_id,d.cultivar_id,
                                d.agronomic_context_snapshot_id,d.vegetation_snapshot_id,
                                d.field_historical_context_snapshot_id,d.feature_manifest_id,d.feature_manifest_hash,
                                'model','success','evidence',$1,'h','u'
                           FROM decision_record d
                          WHERE d.tenant_id=$2::uuid AND d.decision_id=$4 AND d.field_id=$6""",
                        attribution,
                        TENANT,
                        outcome,
                        decision,
                        request,
                        field,
                    )
        finally:
            await conn.close()
        (item,) = await list_review_queue(tenant_id=TENANT, field_id=field, season_id="current")
        (row,) = item["plan_history"]["authorization"]["requests"]
        assert row["execution_request_id"] == request and row["delivery_attempt_id"] == attempt
        assert row["receipt_id"] == (None if proof == "wrong_receipt" else receipt)
        assert "private" not in json.dumps(row)
        if proof == "verified_task":
            assert (
                row["verified_outcome_id"] == outcome
                and row["verification_state"] == "verified_success"
            )
            assert row["attributions"] == [
                {"learning_attribution_id": attribution, "model_id": "model"}
            ]
        else:
            assert not row["verified_outcome_id"] and not row["attributions"]

    _run(case())


@pytest.mark.parametrize(
    "mode",
    [
        "expired",
        "short",
        "disabled",
        "invalid",
        "stop",
        "farm_first",
        "farm_request",
        "deployment_first",
        "earlier_042",
        "earlier_043",
    ],
)
def test_c05_attested_claim_cutoff(monkeypatch, mode):
    from datetime import UTC, datetime, timedelta

    from persistence import claim_execution_request, create_execution_request

    from shared.ai.advice_farm_age import farm_deadline

    if mode in {"disabled", "farm_first", "farm_request"}:
        monkeypatch.delenv("ADVICE_FARM_CLAIM_POLICY", raising=False)
    else:
        monkeypatch.setenv("ADVICE_FARM_CLAIM_POLICY", "earliest-v1")

    async def case():
        _, chain = await _versioned_plan()
        grant = (await _authorize(*chain))["dispatch_authorization_id"]
        moment = datetime.now(UTC)
        end = farm_deadline(
            {"irrigation": 1},
            [{"operation_type": "irrigation"}],
            moment - timedelta(seconds=3570 if mode == "short" else 3601),
        )
        if mode == "invalid":
            end = "2027-01-01T00:00:00"
        valid_until = None
        if mode == "earlier_042":
            valid_until = moment - timedelta(seconds=1)
            end = (moment + timedelta(hours=1)).isoformat()
        elif mode == "earlier_043":
            valid_until = moment + timedelta(hours=1)
        command = {"command": "CLOSE"} if mode == "stop" else {}
        payload = SimpleNamespace(
            execution_plan_id=chain[0],
            decision_id=chain[1],
            target_type="task",
            target_id="task-provider",
            command_payload=command,
            operation_type="irrigation",
            idempotency_key=uuid4().hex,
            dispatch_authorization_id=grant,
        )
        made = await create_execution_request(
            tenant_id=TENANT,
            dispatch_authorization_id=grant,
            requested_by="operator",
            payload=payload,
            field_unchanged="attested",
            farm_deadline=end,
            advice_valid_until=valid_until,
            farm_mode={
                "farm_first": "earliest-v1",
                "farm_request": "request-only-v1",
                "deployment_first": "request-only-v1",
            }.get(mode),
        )
        if mode == "invalid":
            assert made["reason"] == "invalid_advice_deadline"
            return
        request = made["execution_request_id"]
        attempt = await claim_execution_request(
            tenant_id=TENANT,
            execution_request_id=request,
            adapter_id="isolated",
            adapter_kind="task",
            delivery_token=uuid4().hex,
        )
        if mode != "short":
            # 042 sets a hard deadline even when no policy is selected or the
            # farm requested the old request-only behavior.
            # An arbitrary command named CLOSE in a human task is not a proven safe stop.
            assert attempt == {"status": "conflict", "reason": "advice_older_than_farm_limit"}
            conn = await _connect()
            try:
                async with conn.transaction():
                    await conn.execute("SELECT set_config('app.current_tenant',$1,true)", TENANT)
                    assert not await conn.fetchval(
                        "SELECT EXISTS(SELECT FROM decision_execution_delivery_attempts "
                        "WHERE execution_request_id=$1)",
                        request,
                    )
            finally:
                await conn.close()
        else:
            assert attempt["status"] == "ok"
            left = attempt["plan_window_remaining_s"]
            assert 0 < left <= 30

    _run(case())


def _reviewed_dispatch_refs():
    return dict(
        policy_version="dispatch-policy-v1",
        weather_snapshot_id="wx-snapshot-1",
        resource_snapshot_id="resource-snapshot-1",
        valid_until="2099-01-01T00:00:00Z",
    )


@pytest.mark.parametrize(
    "case,reason",
    [
        ("expired", "dispatch_policy_expired"),
        ("snapshot", "dispatch_snapshot_mismatch"),
        ("plan", "dispatch_plan_changed"),
        ("exact", None),
    ],
)
def test_e01_reviewed_dispatch_policy_and_plan_binding(case, reason):
    from persistence import list_review_queue

    async def attempt():
        refs = _reviewed_dispatch_refs()
        if case == "expired":
            refs["valid_until"] = "2020-01-01T00:00:00Z"
        field, chain = await _versioned_plan(refs=refs)
        (row,) = await list_review_queue(tenant_id=TENANT, field_id=field, season_id="current")
        plan = row["plan_history"]
        assert plan["dispatch_evidence"] == refs
        payload = _payload(expected_plan_digest="c" * 64 if case == "plan" else plan["plan_digest"])
        if case == "snapshot":
            payload.weather_snapshot_id = "different"
        result = await _authorize(*chain, payload=payload)
        if reason:
            assert result == {"status": "conflict", "reason": reason}
        else:
            assert result["status"] == "ok"

    _run(attempt())


def test_a_lost_authorization_is_given_again_after_its_time_but_opens_nothing(monkeypatch):
    import persistence

    async def case():
        refs = _reviewed_dispatch_refs()
        field, chain = await _versioned_plan(refs=refs, valve="valve-1")
        (row,) = await persistence.list_review_queue(
            tenant_id=TENANT, field_id=field, season_id="current"
        )
        payload = _payload(expected_plan_digest=row["plan_history"]["plan_digest"])
        key = "idem-" + uuid4().hex

        async def ask(**over):
            return await _authorize(*chain, payload=payload, **{"idempotency_key": key, **over})

        async def request(command, **more):
            return await persistence.create_execution_request(
                tenant_id=TENANT,
                dispatch_authorization_id=first["dispatch_authorization_id"],
                requested_by="operator",
                payload=SimpleNamespace(
                    execution_plan_id=chain[0],
                    decision_id=chain[1],
                    target_type="equipment",
                    target_id="valve-1",
                    operation_type="irrigation",
                    command_payload={"command": command, "payload": {"field_id": field, **more}},
                    idempotency_key=uuid4().hex,
                ),
            )

        first = await ask()
        assert first["status"] == "ok", first
        # The approved policy ends first. Then the plan does too.
        with monkeypatch.context() as late:
            late.setattr(persistence, "_plan_expired", lambda at, now: at == refs["valid_until"])
            again = await ask()
            assert again["status"] == "ok" and again["replay"] is True, again
            assert again["dispatch_authorization_id"] == first["dispatch_authorization_id"]
            fresh = await ask(idempotency_key="idem-" + uuid4().hex)
            assert fresh["reason"] == "dispatch_policy_expired"
            assert (await request("open_valve", duration_sec=60))[
                "reason"
            ] == "dispatch_policy_expired"
            late.setattr(persistence, "_plan_expired", lambda at, now: True)
            assert (await ask())["replay"] is True
            late.setattr(persistence, "_plan_expired", lambda at, now: at == refs["valid_until"])
            closed = await request("close")
            assert closed["status"] == "ok", closed
        conn = await _connect()
        try:
            await conn.execute(
                "UPDATE decision_record SET review_state='rejected' WHERE decision_id=$1", chain[1]
            )
        finally:
            await conn.close()
        assert (await ask())["reason"] == "decision_not_approved"

    _run(case())


def test_one_key_sent_by_two_people_at_once_answers_only_the_first():
    async def case():
        _, chain = await _versioned_plan()
        key = "idem-" + uuid4().hex
        conn = await _connect()
        try:
            # Both have looked for an earlier answer, and found none, before either may go on.
            async with conn.transaction():
                await conn.execute(
                    "SELECT 1 FROM decision_execution_plans WHERE execution_plan_id=$1 FOR UPDATE",
                    chain[0],
                )
                asked = [
                    asyncio.create_task(_authorize(*chain, idempotency_key=key, authorized_by=who))
                    for who in ("operations-manager", "another-manager")
                ]
                for _ in range(100):
                    waiting = await conn.fetchval(
                        "SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted"
                    )
                    if waiting >= 2:
                        break
                    await asyncio.sleep(0.05)
                assert waiting >= 2
            answers = await asyncio.gather(*asked)
        finally:
            await conn.close()
        assert sorted(a["status"] for a in answers) == ["conflict", "ok"], answers
        (refused,) = [a for a in answers if a["status"] == "conflict"]
        assert refused["reason"] == "idempotency_key_actor_mismatch"

    _run(case())


@pytest.mark.parametrize(
    "command,over",
    [("open_valve", True), ("open_valve", False), ("close", True)],
)
def test_a_request_is_not_claimed_to_open_after_its_dispatch_policy(monkeypatch, command, over):
    import persistence

    async def case():
        # Kept from the test's clock: the approved policy ends in an hour, the plan in a day.
        end = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)).isoformat()
        refs = {**_reviewed_dispatch_refs(), "valid_until": end}
        field, chain = await _versioned_plan(refs=refs, valve="valve-1")
        (row,) = await persistence.list_review_queue(
            tenant_id=TENANT, field_id=field, season_id="current"
        )
        payload = _payload(expected_plan_digest=row["plan_history"]["plan_digest"])
        grant = await _authorize(*chain, payload=payload)
        more = {"duration_sec": 60} if command == "open_valve" else {}

        async def request():
            return await persistence.create_execution_request(
                tenant_id=TENANT,
                dispatch_authorization_id=grant["dispatch_authorization_id"],
                requested_by="operator",
                payload=SimpleNamespace(
                    execution_plan_id=chain[0],
                    decision_id=chain[1],
                    target_type="equipment",
                    target_id="valve-1",
                    operation_type="irrigation",
                    command_payload={"command": command, "payload": {"field_id": field, **more}},
                    idempotency_key=uuid4().hex,
                ),
            )

        asked = await request()
        assert asked["status"] == "ok", asked
        delivery = dict(
            tenant_id=TENANT,
            execution_request_id=asked["execution_request_id"],
            adapter_id="actuator",
            adapter_kind="equipment",
            delivery_token=uuid4().hex,
        )

        async def claim():
            return await persistence.claim_execution_request(**delivery)

        with monkeypatch.context() as late:
            if over:
                late.setattr(persistence, "_plan_expired", lambda at, now: at == end)
                # Under another key it is the request that exists, and its water stays held.
                assert (await request())["reason"] == "execution_request_already_exists"
            taken = await claim()
            if command == "open_valve" and over:
                assert taken == {"status": "conflict", "reason": "dispatch_policy_expired"}
                return
        assert taken["status"] == "ok", taken
        left = taken["plan_window_remaining_s"]
        if command == "close":
            assert left > 7200
            return
        assert 0 < left <= 3600
        # Its adapter may have sent it already: it is answered, with no time left to open in.
        monkeypatch.setattr(persistence, "_plan_expired", lambda at, now: at == end)
        again = await claim()
        assert again["replay"] is True and again["plan_window_remaining_s"] == 0.0

    _run(case())


def test_a_person_is_still_sent_to_stop_after_the_dispatch_policy(monkeypatch):
    import persistence

    async def case():
        refs = _reviewed_dispatch_refs()
        field, chain = await _versioned_plan(refs=refs, task=True, operation="stop_irrigation")
        (row,) = await persistence.list_review_queue(
            tenant_id=TENANT, field_id=field, season_id="current"
        )
        payload = _payload(expected_plan_digest=row["plan_history"]["plan_digest"])
        grant = await _authorize(*chain, payload=payload)
        assert grant["status"] == "ok", grant
        monkeypatch.setattr(persistence, "_plan_expired", lambda at, now: at == refs["valid_until"])
        sent = await persistence.create_execution_request(
            tenant_id=TENANT,
            dispatch_authorization_id=grant["dispatch_authorization_id"],
            requested_by="operator",
            payload=SimpleNamespace(
                execution_plan_id=chain[0],
                decision_id=chain[1],
                target_type="task",
                target_id="operator",
                operation_type="stop_irrigation",
                command_payload={"field_id": field},
                idempotency_key=uuid4().hex,
            ),
        )
        assert sent["status"] == "ok", sent

    _run(case())


async def _operator_journey(*, tamper=False, learning=False):
    from persistence import (
        claim_execution_request,
        create_execution_request,
        list_review_queue,
        record_execution_receipt,
        verify_execution_outcome,
    )

    field, chain = await _versioned_plan(
        refs=_reviewed_dispatch_refs(), task=True, learning=learning
    )

    async def read():
        (candidate,) = await list_review_queue(
            tenant_id=TENANT, field_id=field, season_id="current"
        )
        return candidate["plan_history"]

    plan = await read()
    grant = await _authorize(*chain, payload=_payload(expected_plan_digest=plan["plan_digest"]))
    aid = grant["dispatch_authorization_id"]
    identity = dict(execution_plan_id=chain[0], decision_id=chain[1], dispatch_authorization_id=aid)
    task = SimpleNamespace(
        **identity,
        target_type="task",
        target_id=plan["task_target_id"],
        operation_type="irrigation",
        idempotency_key="human:" + aid,
        command_payload={"field_id": "other" if tamper else field},
    )

    async def submit():
        return await create_execution_request(
            tenant_id=TENANT,
            dispatch_authorization_id=aid,
            requested_by="operator",
            payload=task,
        )

    first = await submit()
    if tamper:
        assert first["reason"] == "human_target_mismatch"
        assert not (await read())["authorization"]["requests"]
        return
    # Lost reply. Read the committed request before replaying a duplicate transport message.
    (stored,) = (await read())["authorization"]["requests"]
    rid = stored["execution_request_id"]
    assert rid == first["execution_request_id"] == (await submit())["execution_request_id"]
    delivery = dict(
        tenant_id=TENANT,
        execution_request_id=rid,
        adapter_id="test-provider",
        delivery_token=uuid4().hex,
    )
    assert (await claim_execution_request(**delivery, adapter_kind="task"))["status"] == "ok"
    receipt = uuid4().hex
    assert (
        await record_execution_receipt(
            **delivery,
            receipt_id=receipt,
            receipt_status="accepted",
            receipt_payload={"provider_task_id": "simulated"},
        )
    )["status"] == "ok"
    body = SimpleNamespace(
        **identity,
        receipt_id=receipt,
        verification_state="verified_success",
        evidence_snapshot_id="ev-" + uuid4().hex,
        actual={"observation": "field report"},
        metrics={},
        idempotency_key="verify:" + rid,
    )

    async def verify():
        return await verify_execution_outcome(
            tenant_id=TENANT,
            execution_request_id=rid,
            verified_by="observer",
            payload=body,
        )

    assert (await verify())["reason"] == "independent_observation_required"
    body.actual = {"observed_value": 12, "measurement": "irrigation_depth", "unit": "mm"}
    outcome = await verify()
    assert outcome["status"] == "ok", outcome
    (row,) = (await read())["authorization"]["requests"]
    assert row["verified_outcome_id"] == outcome["outcome_id"]
    return row, read, body


@pytest.mark.parametrize("tamper", [True, False])
def test_e02_operator_journey_on_reviewed_human_target(tamper):
    _run(_operator_journey(tamper=tamper))


async def _attributed_model():
    from persistence import create_learning_attribution

    row, read, proof = await _operator_journey(learning=True)
    outcome = row["verified_outcome_id"]
    model = "model-" + uuid4().hex
    assert row["evidence_snapshot_id"] == proof.evidence_snapshot_id

    async def submit():
        return await create_learning_attribution(
            tenant_id=TENANT,
            outcome_id=outcome,
            attributed_by="analyst",
            payload=SimpleNamespace(
                model_id=model,
                feature_set_id=None,
                label="success",
                weight=1.0,
                attribution_method="verified_outcome",
                evidence_snapshot_id=row["evidence_snapshot_id"],
                metadata={},
                idempotency_key=f"attribute:{outcome}:{model}",
            ),
        )

    return model, read, submit


def test_e04_two_sessions_recover_one_attribution_in_scope():
    from persistence import build_calibration_dataset

    async def case():
        model, read, submit = await _attributed_model()
        replies = await asyncio.gather(submit(), submit())
        (row,) = (await read())["authorization"]["requests"]
        (entry,) = row["attributions"]
        assert {r["learning_attribution_id"] for r in replies} == {entry["learning_attribution_id"]}
        own = await build_calibration_dataset(
            tenant_id=TENANT, model_id=model, feature_set_id=None, limit=500
        )
        assert own["count"] == 1 and own["items"][0]["outcome_id"] == row["verified_outcome_id"]
        assert not (
            await build_calibration_dataset(
                tenant_id=OTHER, model_id=model, feature_set_id=None, limit=500
            )
        )["items"]

    _run(case())


@pytest.mark.parametrize("provision", ["failed", "rolled_back", "owner_withdrawal"])
def test_e05_owner_release_to_delayed_registry_proof(monkeypatch, tmp_path, provision):
    import persistence as db

    class Payload(SimpleNamespace):
        def model_dump(self):
            return vars(self)

    def body(**values):
        return Payload(idempotency_key=uuid4().hex, **values)

    async def case():
        model, _, submit = await _attributed_model()
        await submit()

        async def read(tenant=TENANT):
            return await db.build_calibration_dataset(
                tenant_id=tenant,
                model_id=model,
                feature_set_id=None,
                limit=500,
                include_workflow=True,
            )

        dataset = await read()
        manifest = tmp_path / "fixtures.json"
        monkeypatch.setenv("DECISION_MODEL_RELEASES_FILE", str(manifest))
        policy = dict(
            policy_version="test-policy",
            primary_metric="mae",
            min_improvement=0.1,
            lower_is_better=True,
            max_regression=0.0,
            guardrail_metrics=["accuracy"],
        )
        holdout = dict(
            tested_independent_fields=2,
            tested_independent_seasons=2,
            dataset_frozen_at="2025-02-01T10:00:00Z",
            evaluation_completed_at="2025-02-02T10:00:00Z",
        )
        evidence = dict(
            dataset_fingerprint=dataset["dataset_fingerprint"],
            dataset_count=dataset["count"],
            evaluator_version="fixture",
            baseline_metrics={"mae": 2.0, "accuracy": 0.8},
            candidate_metrics={"mae": 1.0, "accuracy": 0.9},
            candidate_artifact_uri="local://test/new",
            candidate_artifact_digest=uuid4().hex * 2,
            artifact_format="fixture",
        )
        registry = dict(
            registry_alias="demo",
            previous_artifact_uri="local://test/old",
            previous_artifact_digest="b" * 64,
        )
        release = dict(
            owner_reference="fixture-only",
            feature_set_id=None,
            evaluation=evidence,
            holdout=holdout,
            policy=policy,
            target_environment="staging",
            **registry,
        )

        async def evaluate(data):
            return await db.create_model_evaluation_run(
                tenant_id=TENANT,
                evaluated_by="operator",
                payload=body(
                    model_id=model, feature_set_id=None, **data, metadata={"holdout": holdout}
                ),
            )

        invalid = await evaluate({**evidence, "dataset_fingerprint": "0" * 64})
        assert invalid["reason"] == "dataset_fingerprint_mismatch"
        evaluation = await evaluate(evidence)
        assert evaluation["status"] == "ok", evaluation

        async def decide(criteria):
            return await db.create_model_promotion_decision(
                tenant_id=TENANT,
                decided_by="operator",
                payload=body(
                    evaluation_run_id=evaluation["evaluation_run_id"], **criteria, metadata={}
                ),
            )

        assert (await decide(policy))["reason"] == "owner_evaluation_required"
        manifest.write_text(json.dumps({TENANT: {model: release}}))
        assert (await read())["owner_release"]["owner_reference"] == "fixture-only"
        assert (await decide({**policy, "min_improvement": 0.0}))[
            "reason"
        ] == "owner_policy_mismatch"
        eligibility = await decide(policy)
        assert eligibility["decision_state"] == "promotion_eligible"
        request = await db.create_model_activation_request(
            tenant_id=TENANT,
            requested_by="operator",
            payload=body(
                promotion_decision_id=eligibility["promotion_decision_id"],
                target_environment="staging",
                metadata={},
            ),
        )
        assert request["status"] == "ok", request

        async def approve(actor):
            return await db.review_model_activation_request(
                tenant_id=TENANT,
                activation_request_id=request["activation_request_id"],
                reviewed_by=actor,
                payload=body(
                    review_decision="approved", review_reason="reviewed", **registry, metadata={}
                ),
            )

        assert (await approve("operator"))["status"] == "forbidden"
        approved = await approve("independent")
        command = approved["activation_command"]["activation_command_id"]
        (before,) = (await read())["model_history"]
        assert not before["activation_receipt_id"] and before["activation_command_id"] == command
        assert not (await read(OTHER))["model_history"]
        worker = dict(adapter_id="isolated", delivery_token=uuid4().hex)
        if provision == "owner_withdrawal":
            from model_governance import preflight

            def write(data):
                manifest.write_text(json.dumps({TENANT: {model: data}}))

            async def claim():
                return await db.claim_model_registry_activation_command(
                    tenant_id=TENANT,
                    command_id=command,
                    **worker,
                )

            args = ["--tenant", TENANT, "--model", model]
            assert preflight(args) == 0
            for delta in (
                {"owner_reference": "superseded"},
                {"registry_alias": "other"},
                {"previous_artifact_digest": "e" * 64},
                {"target_environment": "production"},
            ):
                write({**release, **delta})
                assert (await claim())["reason"] == "owner_activation_policy_required"
            write(release)
            valid = manifest.read_text()
            manifest.write_text(
                valid.replace('"owner_reference":', '"owner_reference":"fake","owner_reference":')
            )
            assert preflight(args) == 1
            assert (await claim())["reason"] == "owner_activation_policy_required"
            write(release)
            first = await claim()
            assert first["status"] == "ok" and first["replay"] is False
            manifest.rename(tmp_path / "withdrawn.json")
            assert preflight(args) == 1
            assert (await claim())["reason"] == "owner_activation_withdrawn_after_claim"
            write(release)
            assert (await claim())["activation_claim_id"] == first["activation_claim_id"]
            return
        assert (
            await db.claim_model_registry_activation_command(
                tenant_id=TENANT,
                command_id=command,
                **worker,
            )
        )["status"] == "ok"
        failed = provision == "failed"
        receipt = await db.record_model_registry_activation_receipt(
            tenant_id=TENANT,
            command_id=command,
            recorded_by="worker",
            payload=body(
                **worker,
                receipt_state="failed" if failed else "activated",
                active_artifact_uri=None if failed else evidence["candidate_artifact_uri"],
                active_artifact_digest=None if failed else evidence["candidate_artifact_digest"],
                registry_version="simulated",
                failure_reason="unavailable" if failed else None,
                receipt_payload={},
            ),
        )
        assert receipt["status"] == "ok", receipt
        (history,) = (await read())["model_history"]
        assert history["activation_state"] == ("failed" if failed else "activated")
        if failed:
            return
        rollback = await db.create_model_registry_rollback_command(
            tenant_id=TENANT,
            receipt_id=history["activation_receipt_id"],
            requested_by="worker",
            payload=body(reason="simulated regression"),
        )
        undo = rollback["rollback_command_id"]
        assert (
            await db.claim_model_registry_rollback_command(
                tenant_id=TENANT,
                command_id=undo,
                **worker,
            )
        )["status"] == "ok"
        await db.record_model_registry_rollback_receipt(
            tenant_id=TENANT,
            command_id=undo,
            recorded_by="worker",
            payload=body(
                **worker,
                receipt_state="rolled_back",
                registry_version="restored",
                active_artifact_uri=registry["previous_artifact_uri"],
                active_artifact_digest=registry["previous_artifact_digest"],
                failure_reason=None,
                receipt_payload={},
            ),
        )
        (end,) = (await read())["model_history"]
        assert end["rollback_state"] == "rolled_back" and end["rollback_receipt_id"]

    _run(case())


def test_bound_dispatch_never_relaxes_independent_authorization(monkeypatch):
    monkeypatch.setenv("DECISION_REQUIRE_SEPARATION_OF_DUTIES", "false")

    async def case():
        _, chain = await _versioned_plan(refs=_reviewed_dispatch_refs())
        reply = await _authorize(
            *chain,
            payload=_payload(expected_plan_digest="1" * 64),
            authorized_by=" Reviewer ",
        )
        assert reply["status"] == "forbidden"

    _run(case())


# The DATABASE_URL-only CI job still runs every decision-side witness. Only the
# cross-service cases need the separate, disposable platform database.
_PLATFORM_ADMIN = os.getenv("TEST_DATABASE_ADMIN_URL", "").strip()
_PLATFORM_APP = os.getenv("TEST_DATABASE_URL", "").strip()
_requires_platform = pytest.mark.skipif(
    not _PLATFORM_ADMIN, reason="isolated platform database needed"
)


@asynccontextmanager
async def _live_platform(monkeypatch):
    import socket

    import asyncpg
    import uvicorn
    from api import platform_runtime
    from api.routers.internal_service import router
    from fastapi import FastAPI

    if not _PLATFORM_APP:
        pytest.fail("The platform administrator URL requires a separate TEST_DATABASE_URL")
    async with AsyncExitStack() as cleanup:
        admin = await asyncpg.connect(_PLATFORM_ADMIN)
        cleanup.push_async_callback(admin.close)
        pool = await asyncpg.create_pool(_PLATFORM_APP, min_size=1, max_size=4)
        cleanup.push_async_callback(pool.close)
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        monkeypatch.setenv("DECISION_CLAIM_AUTH_DATABASE_URL", _PLATFORM_APP)
        monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "true")
        monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "true")
        monkeypatch.setenv("DECISION_CLAIM_AUTHORITY_KEY", uuid4().hex)
        app = FastAPI()
        app.include_router(router)
        sock = cleanup.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        monkeypatch.setenv("DECISION_CLAIM_PLATFORM_URL", url)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        serve = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            farm, field = uuid4().hex, str(uuid4())
            await admin.execute(
                "INSERT INTO farms(farm_id,tenant_id,name) VALUES ($1,$2,'demo')", farm, TENANT
            )
            await admin.execute(
                "INSERT INTO fields(field_id,tenant_id,name,farm_id) VALUES ($1,$2,'demo',$3)",
                field,
                TENANT,
                farm,
            )
            actors = []
            for role in ("agronomist", "manager", "manager"):
                actor = str(
                    await admin.fetchval(
                        """INSERT INTO users(email,password_hash,full_name,role,tenant_id)
                       VALUES ($1,'disabled','case',$2,$3) RETURNING id""",
                        uuid4().hex + "@example.invalid",
                        role,
                        TENANT,
                    )
                )
                await admin.execute(
                    """INSERT INTO farm_access_grants(tenant_id,user_id,farm_id,granted_by)
                       VALUES ($1,$2,$3,'test-owner')""",
                    TENANT,
                    actor,
                    farm,
                )
                actors.append(actor)

            async def specialty(action, expired=False):
                await admin.execute(
                    """INSERT INTO user_specialty_events
                       (tenant_id,user_id,specialty,action,actor_user_id,reason,expires_at)
                       VALUES ($1,$2,'irrigation',$3,'test-owner','claim integration case',
                               CASE WHEN $4 THEN now()-interval '1 second' END)""",
                    TENANT,
                    actors[0],
                    action,
                    expired,
                )

            await specialty("grant")
            yield admin, field, actors, specialty
        finally:
            server.should_exit = True
            await serve


async def _queue_live(field, actors, refs=None):
    from persistence import create_execution_request, list_review_queue

    _, chain = await _versioned_plan(
        refs=refs or _reviewed_dispatch_refs(),
        task=True,
        reviewer=actors[0],
        field=field,
    )
    (row,) = await list_review_queue(tenant_id=TENANT, field_id=field, season_id="current")
    plan = row["plan_history"]
    payload = _payload(expected_plan_digest=plan["plan_digest"])
    for key, value in (refs or {}).items():
        setattr(payload, key, value)
    grant = await _authorize(*chain, authorized_by=actors[1], payload=payload)
    aid = grant["dispatch_authorization_id"]
    task = SimpleNamespace(
        execution_plan_id=chain[0],
        decision_id=chain[1],
        dispatch_authorization_id=aid,
        target_type="task",
        target_id=plan["task_target_id"],
        operation_type="irrigation",
        idempotency_key="human:" + aid,
        command_payload={"field_id": field},
    )
    queued = await create_execution_request(
        tenant_id=TENANT,
        dispatch_authorization_id=aid,
        requested_by=actors[2],
        payload=task,
    )
    return dict(
        tenant_id=TENANT,
        execution_request_id=queued["execution_request_id"],
        adapter_id="local-task",
        adapter_kind="task",
        delivery_token=uuid4().hex,
    )


@_requires_platform
@pytest.mark.parametrize(
    "change",
    [
        "specialty",
        "farm",
        "farm_switch_off",
        "granted_switch_off",
        "role",
        "executor",
        "inactive",
        "expired",
        "replay",
        "offline",
    ],
)
def test_c05_live_authority_after_enqueue(monkeypatch, change):
    from persistence import claim_execution_request

    async def run():
        async with _live_platform(monkeypatch) as (admin, field, actors, specialty):
            delivery = await _queue_live(field, actors)
            if change == "replay":
                first = await claim_execution_request(**delivery)
                assert first["status"] == "ok", first
                assert first["plan_window_remaining_s"] > 0
            if change in {"specialty", "replay"}:
                await specialty("revoke")
            elif change == "expired":
                await specialty("grant", expired=True)
            elif change == "granted_switch_off":
                # The grant is read whatever the tenant-wide switch says: here it is there.
                monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "false")
                assert (await claim_execution_request(**delivery))["status"] == "ok"
                return
            elif change in {"farm", "farm_switch_off"}:
                if change == "farm_switch_off":
                    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "false")
                await admin.execute(
                    "UPDATE farm_access_grants SET is_active=false WHERE user_id=$1", actors[2]
                )
            elif change == "role":
                await admin.execute("UPDATE users SET role='viewer' WHERE id::text=$1", actors[1])
            elif change == "executor":
                await admin.execute("UPDATE users SET role='viewer' WHERE id::text=$1", actors[2])
            elif change == "inactive":
                await admin.execute("UPDATE users SET active=false WHERE id::text=$1", actors[0])
            elif change == "offline":
                monkeypatch.delenv("DECISION_CLAIM_AUTH_DATABASE_URL")
            result = await claim_execution_request(**delivery)
            if change == "replay":
                assert result["delivery_attempt_id"] == first["delivery_attempt_id"]
                assert result["plan_window_remaining_s"] == 0
                return
            reason = (
                "claim_authority_unavailable" if change == "offline" else "claim_authority_denied"
            )
            assert result == {"status": "conflict", "reason": reason}
            conn = await _connect()
            try:
                async with conn.transaction():
                    await conn.execute("SELECT set_config('app.current_tenant',$1,true)", TENANT)
                    assert (
                        await conn.fetchval(
                            "SELECT status FROM decision_execution_requests WHERE execution_request_id=$1",
                            delivery["execution_request_id"],
                        )
                        == "queued"
                    )
            finally:
                await conn.close()

    _run(run())


@_requires_platform
@pytest.mark.parametrize("tamper", ["tenant", "field", "scope", "mixed", "old"])
def test_c05_signed_scope_isolation(monkeypatch, tamper):
    import time

    import httpx

    from shared.security import claim_check
    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    async def run():
        async with _live_platform(monkeypatch) as (_, field, actors, _grant):
            payload = json.dumps(
                dict(
                    reviewed_by=actors[0],
                    authorized_by=actors[1],
                    requested_by=actors[2],
                    specialty="irrigation",
                )
            )
            signed_at = time.time() - (15 if tamper == "old" else 0)
            with monkeypatch.context() as clock:
                clock.setattr(time, "time", lambda: signed_at)
                headers = tenant_assertion_headers(
                    key=claim_check.key(),
                    key_id="current",
                    service=claim_check.SERVICE,
                    tenant_id=TENANT,
                    method="GET",
                    path=claim_check.path_for(field, payload),
                )
            headers[claim_check.HEADER] = (
                payload.replace("irrigation", "soil") if tamper == "scope" else payload
            )
            params = {"tenant_id": OTHER if tamper == "tenant" else TENANT}
            if tamper == "mixed":
                params["water_preopen"] = "true"
            url = os.environ["DECISION_CLAIM_PLATFORM_URL"]
            target = "other" if tamper == "field" else field
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.get(
                    f"{url}/internal/fields/{target}/state", params=params, headers=headers
                )
                assert response.status_code == 401
                assert response.json() == {"detail": "claim_signature_invalid"}

    _run(run())


@_requires_platform
def test_c05_one_person_cannot_review_and_authorize(monkeypatch):
    from live_claim import _query

    async def run():
        async with _live_platform(monkeypatch) as (_, field, actors, _grant):
            url = os.environ["DECISION_CLAIM_PLATFORM_URL"]
            _, manager, other = actors

            async def allowed(reviewer):
                said = dict(
                    reviewed_by=reviewer,
                    authorized_by=manager,
                    requested_by=manager,
                    specialty=None,
                )
                return await _query(url, TENANT, field, said)

            assert await allowed(other) is True
            assert await allowed(manager) is False

    _run(run())


async def _issue(monkeypatch, admin, field, actors, change):
    from api.irrigation_recommendation_policy import irrigation_decision_provenance
    from api.water_decision_bridge import bind_task_evidence
    from api.water_ledger_compute import ledger_today
    from core.canonical_schemas import UserRole, UserSchema

    season, weather = str(uuid4()), uuid4().hex
    day = ledger_today()
    project = await admin.fetchval(
        """INSERT INTO irrigation_projects(tenant_id,field_id,season_id,farm_id,name,lifecycle_state)
           SELECT tenant_id,field_id,$2,farm_id,'demo','operational' FROM fields
           WHERE field_id=$1 RETURNING id""",
        field,
        season,
    )
    ids = []
    for table, column, value in [
        ("water_sources", "source_type", "well"),
        ("pumps", "pump_type", "surface"),
        ("machines", "machine_type", "drip"),
        ("controllers", "provider", "demo"),
        ("energy_systems", "system_type", "grid"),
    ]:
        ids.append(
            await admin.fetchval(
                f"INSERT INTO irrigation_{table}(tenant_id,project_id,name,{column}) "
                "VALUES ($1,$2,'demo',$3) RETURNING id",
                TENANT,
                project,
                value,
            )
        )
    well = await admin.fetchval(
        "INSERT INTO irrigation_wells(tenant_id,water_source_id,name) VALUES ($1,$2,'well') RETURNING id",
        TENANT,
        ids[0],
    )
    await admin.execute(
        """INSERT INTO canonical_irrigation_capability_graphs
           (capability_id,tenant_id,project_id,field_id,season_id,well_id,pump_id,machine_id,
            controller_id,energy_system_id,status,operational_eligible,maximum_flow_lps,
            maximum_daily_depth_mm,maximum_safe_depth_mm_event,terminal_pressure_bar,capability_digest,payload)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'verified',true,10,10,10,1,repeat('a',64),'{}')""",
        uuid4().hex,
        TENANT,
        project,
        field,
        season,
        well,
        *ids[1:],
    )

    async def gate(allowed):
        await admin.execute(
            """INSERT INTO irrigation_executability_gates
               (tenant_id,project_id,field_id,season_id,machine_id,irrigation_capability_digest,
                commissioning_certification_digest,execution_allowed,valid_until,blocking_reasons,
                executability_digest,snapshot)
               VALUES ($1,$2,$3,$4,$5,repeat('a',64),repeat('b',64),$6,
                       now()+interval '2 hours','[]',$7,'{}')""",
            TENANT,
            project,
            field,
            season,
            ids[2],
            allowed,
            uuid4().hex + uuid4().hex,
        )

    await gate(True)
    ledger = await admin.fetchrow(
        """INSERT INTO water_ledger(tenant_id,field_id,ledger_date,weather_snapshot_id,
           et0_mm,et0_method,et0_quality) VALUES ($1,$2,$3,$4,3,'fao56_penman_monteith','validated')
           RETURNING ledger_id, updated_at, ledger_date""",
        TENANT,
        field,
        day,
        weather,
    )
    policy = irrigation_decision_provenance(
        {"policy_knobs": {"policy": "test"}, "policy": "net_only"}, evidence_refs=[]
    )["policy_version"]
    monkeypatch.setenv("IRRIGATION_TASK_TARGET_ID", "human-provider")
    monkeypatch.setenv("IRRIGATION_TASK_POLICY_VERSION", policy)
    candidate = dict(
        field_id=field,
        season_id=season,
        requires_expert_review=False,
        recommendation=dict(
            should_irrigate=True,
            forecast_hold=False,
            application={"gross_refill_mm": 11 if change == "depth" else 4},
        ),
        provenance=dict(
            et0="wrong" if change == "missing" else weather, applied_water_status="recorded"
        ),
    )
    user = UserSchema(user_id=actors[1], tenant_id=TENANT, role=UserRole.MANAGER, name_ar="")
    if change == "revision":
        await admin.execute(
            "UPDATE water_ledger SET updated_at=updated_at+interval '1 second' WHERE field_id=$1",
            field,
        )
    await bind_task_evidence(user, candidate, policy, ledger)
    return candidate, gate


async def _prepared_task(monkeypatch, admin, field, actors, change):
    import datetime

    from persistence import create_execution_plan, create_execution_request, list_review_queue

    candidate, gate = await _issue(monkeypatch, admin, field, actors, change)
    if change in ("missing", "depth", "revision"):
        assert "dispatch_evidence" not in candidate and "task_source" not in candidate
        return
    refs = candidate["dispatch_evidence"]
    _, (_, decision, review, lineage) = await _versioned_plan(
        field=field,
        reviewer=actors[0],
        issued=candidate,
    )
    payload = SimpleNamespace(
        operation_type="irrigation",
        target_zone_ids=[],
        constraints={},
        safety_conditions={},
        planned_start=None,
        planned_end=datetime.datetime.fromisoformat(refs["valid_until"]),
        weather_window_reference=None,
        required_resources=[
            dict(target_type="task", target_id="other" if change == "target" else "human-provider")
        ],
    )
    saved = await create_execution_plan(
        tenant_id=TENANT,
        decision_id=decision,
        review_id=review,
        candidate_lineage_id=lineage,
        payload=payload,
        created_by=actors[1],
        idempotency_key=uuid4().hex,
    )
    if change == "target":
        assert saved["reason"] == "task_source_mismatch"
        return
    assert saved["status"] == "ok", saved
    (row,) = await list_review_queue(
        tenant_id=TENANT, field_id=field, season_id=candidate["season_id"]
    )
    plan = row["plan_history"]
    assert plan["dispatch_evidence"] == refs and plan["task_target_id"] == "human-provider"
    if change == "weather":
        await admin.execute(
            "UPDATE water_ledger SET weather_snapshot_id='changed' WHERE field_id=$1", field
        )
    if change == "blocked":
        await gate(False)
    if change == "policy":
        monkeypatch.setenv("IRRIGATION_TASK_POLICY_VERSION", "rotated")
    grant = await _authorize(
        plan["execution_plan_id"],
        decision,
        review,
        lineage,
        authorized_by=actors[1],
        payload=_payload(**refs, expected_plan_digest=plan["plan_digest"]),
    )
    if change in {"weather", "blocked", "policy"}:
        assert grant == {"status": "conflict", "reason": "task_evidence_or_authority_changed"}
        return
    assert grant["status"] == "ok", grant
    aid = grant["dispatch_authorization_id"]
    task = SimpleNamespace(
        execution_plan_id=plan["execution_plan_id"],
        decision_id=decision,
        dispatch_authorization_id=aid,
        target_type="task",
        target_id=plan["task_target_id"],
        operation_type="irrigation",
        idempotency_key="human:" + aid,
        command_payload={"field_id": field},
    )
    queued = await create_execution_request(
        tenant_id=TENANT,
        dispatch_authorization_id=aid,
        requested_by=actors[2],
        payload=task,
    )
    assert queued["status"] == "ok", queued
    if change == "late":
        await gate(False)
    return dict(
        tenant_id=TENANT,
        execution_request_id=queued["execution_request_id"],
        adapter_id="human-provider",
        adapter_kind="task",
        delivery_token=uuid4().hex,
    )


@_requires_platform
@pytest.mark.parametrize(
    "change",
    ["current", "weather", "blocked", "late", "policy", "missing", "depth", "revision", "target"],
)
def test_e01_owner_snapshots(monkeypatch, change):
    from persistence import claim_execution_request

    async def run():
        async with _live_platform(monkeypatch) as (admin, field, actors, _grant):
            delivery = await _prepared_task(monkeypatch, admin, field, actors, change)
            if delivery:
                result = await claim_execution_request(**delivery)
                if change == "late":
                    assert result["reason"] == "task_evidence_or_authority_changed"
                else:
                    assert result["status"] == "ok", result
                    assert 0 < result["plan_window_remaining_s"] <= 7200

    _run(run())


@_requires_platform
@pytest.mark.skipif(
    not os.getenv("TEST_NATS_URL", "").strip(), reason="requires disposable JetStream"
)
@pytest.mark.parametrize("scenario", ["crash", "race", "wrong_stream", "revoked"])
def test_e02_real_jetstream(monkeypatch, scenario):
    import task_relay
    from nats.js.errors import APIError
    from persistence import claim_execution_request, record_execution_receipt

    import nats

    async def run():
        tenant = str(uuid4())
        monkeypatch.setattr(sys.modules[__name__], "TENANT", tenant)
        name = "TASK_" + uuid4().hex
        monkeypatch.setenv("DECISION_SERVICE_SOR_ENABLED", "true")
        monkeypatch.setenv("DECISION_TASK_RELAY_ENABLED", "1")
        monkeypatch.setenv("DECISION_TASK_TENANT", tenant)
        monkeypatch.setenv("DECISION_TASK_STREAM", name)
        monkeypatch.setenv("NATS_URL", os.environ["TEST_NATS_URL"])
        async with AsyncExitStack() as cleanup:
            client = await nats.connect(os.environ["TEST_NATS_URL"], allow_reconnect=False)
            cleanup.push_async_callback(client.close)
            js = client.jetstream()
            topic = task_relay.subject(tenant)
            await js.add_stream(name=name, subjects=[topic], duplicate_window=120)
            cleanup.push_async_callback(js.delete_stream, name)
            sub = await js.pull_subscribe(topic, durable="local_consumer", stream=name)
            async with _live_platform(monkeypatch) as (admin, field, actors, specialty):
                delivery = await _prepared_task(monkeypatch, admin, field, actors, "broker")
                rid = delivery["execution_request_id"]

                async def outbox():
                    conn = await _connect()
                    try:
                        async with conn.transaction():
                            await conn.execute(
                                "SELECT set_config('app.current_tenant',$1,true)", tenant
                            )
                            return await conn.fetchrow(
                                """SELECT event_id,status,published_at FROM decision_outbox_events
                                   WHERE tenant_id=$1::uuid AND aggregate_id=$2
                                     AND event_type='EXECUTION_REQUEST_CREATED'""",
                                tenant,
                                rid,
                            )
                    finally:
                        await conn.close()

                assert not await task_relay.publish_one(js, OTHER, name)
                if scenario == "wrong_stream":
                    with pytest.raises(APIError):
                        await task_relay.publish_one(js, tenant, name + "_other")
                    assert (await outbox())["status"] == "pending"
                    assert (await js.stream_info(name)).state.messages == 0
                    return
                if scenario == "crash":

                    async def lose_ack(*args, **kwargs):
                        await js.publish(*args, **kwargs)
                        raise TimeoutError("broker committed, database did not")

                    with pytest.raises(TimeoutError):
                        await task_relay.publish_one(
                            SimpleNamespace(publish=lose_ack), tenant, name
                        )
                    assert (await outbox())["published_at"] is None
                if scenario == "race":
                    results = await asyncio.gather(
                        task_relay.publish_one(js, tenant, name),
                        task_relay.publish_one(js, tenant, name),
                    )
                    assert sorted(results) == [False, True]
                else:
                    assert await task_relay.run_batch() == 1
                saved = await outbox()
                assert saved["status"] == "published" and saved["published_at"]
                assert (await js.stream_info(name)).state.messages == 1
                (msg,) = await sub.fetch(1, timeout=2)
                assert msg.headers["Nats-Msg-Id"] == saved["event_id"]
                assert json.loads(msg.data) == {"tenant_id": tenant, "execution_request_id": rid}
                if scenario == "revoked":
                    await specialty("revoke")
                    assert (await claim_execution_request(**delivery))[
                        "reason"
                    ] == "task_evidence_or_authority_changed"
                    await msg.term()
                    return
                first = await claim_execution_request(**delivery)
                assert first["status"] == "ok" and first["plan_window_remaining_s"] > 0
                await msg.nak()
                (again,) = await sub.fetch(1, timeout=2)
                assert again.metadata.num_delivered == 2 and again.data == msg.data
                retry = await claim_execution_request(**delivery)
                assert (
                    retry["replay"] and retry["delivery_attempt_id"] == first["delivery_attempt_id"]
                )
                assert 0 < retry["plan_window_remaining_s"] <= first["plan_window_remaining_s"]
                delivery.pop("adapter_kind")
                receipt = await record_execution_receipt(
                    **delivery,
                    receipt_id=uuid4().hex,
                    receipt_status="accepted",
                    receipt_payload={"provider_task_id": "local-test-only"},
                )
                assert receipt["status"] == "ok"
                await again.ack_sync()
                assert (await sub.consumer_info()).num_ack_pending == 0
                assert not await task_relay.publish_one(js, tenant, name)

    _run(run())


@_requires_platform
def test_e01_e02_http_contract_from_plan_to_live_claim(monkeypatch):
    """Only the browser identity and the reviewed fixture are injected. Service traffic uses HTTP."""
    import socket

    import httpx
    import main as decisions
    import uvicorn
    from api import platform_runtime
    from api.routers.decision_review import router
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI

    async def run():
        token = uuid4().hex
        for key in ("DECISION_SERVICE_AUTH_TOKEN", "DECISION_SERVICE_TOKEN"):
            monkeypatch.setenv(key, token)
        monkeypatch.setenv("DECISION_SERVICE_SOR_ENABLED", "true")
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        monkeypatch.setenv("DECISION_SERVICE_URL", url)
        server = uvicorn.Server(uvicorn.Config(decisions.app, log_level="error", lifespan="off"))
        serve = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            async with _live_platform(monkeypatch) as (admin, field, actors, _grant):
                candidate, _gate = await _issue(monkeypatch, admin, field, actors, "http")
                _, (_, did, review, lineage) = await _versioned_plan(
                    field=field,
                    reviewer=actors[0],
                    issued=candidate,
                )
                bff = FastAPI()
                bff.include_router(router)
                bff.dependency_overrides[platform_runtime.get_current_user] = lambda: UserSchema(
                    user_id=actors[1],
                    tenant_id=TENANT,
                    role=UserRole.MANAGER,
                    name_ar="operator",
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=bff), base_url="http://platform"
                ) as browser:

                    async def post(path, **body):
                        response = await browser.post("/api/v1/" + path, json=body)
                        assert response.status_code == 200, (path, response.text)
                        return response.json()

                    async def history():
                        response = await browser.get(
                            "/api/v1/decisions/review-queue",
                            params={
                                "field_id": field,
                                "season_id": candidate["season_id"],
                            },
                        )
                        assert response.status_code == 200, response.text
                        (row,) = response.json()["items"]
                        assert (
                            row["review"]["decision_value_digest"] == row["decision_value_digest"]
                        )
                        return row

                    row = await history()
                    refs = row["decision_value"]["dispatch_evidence"]
                    target = row["decision_value"]["task_source"]["target_id"]
                    await post(
                        f"decisions/{did}/execution-plan",
                        review_id=review,
                        candidate_lineage_id=lineage,
                        operation_type="irrigation",
                        planned_end=refs["valid_until"],
                        idempotency_key=uuid4().hex,
                        required_resources=[{"target_id": target, "target_type": "task"}],
                    )
                    plan = (await history())["plan_history"]
                    pid = plan["execution_plan_id"]
                    grant = await post(
                        f"execution-plans/{pid}/authorize-dispatch",
                        decision_id=did,
                        review_id=review,
                        candidate_lineage_id=lineage,
                        expected_plan_digest=plan["plan_digest"],
                        expected_plan_state="planned",
                        authorization_reason="Verified the reviewed task, weather and resources",
                        idempotency_key=uuid4().hex,
                        **{k: v for k, v in refs.items() if k != "valid_until"},
                    )
                    aid = grant["dispatch_authorization_id"]
                    request = await post(
                        f"dispatch-authorizations/{aid}/execute",
                        decision_id=did,
                        execution_plan_id=pid,
                        dispatch_authorization_id=aid,
                        target_type="task",
                        target_id=target,
                        operation_type="irrigation",
                        command_payload={"field_id": field},
                        idempotency_key=f"human:{aid}",
                    )
                    rid = request["execution_request_id"]
                    assert request["state"] == "queued"
                    async with httpx.AsyncClient(base_url=url, trust_env=False) as worker:
                        response = await worker.post(
                            f"/v1/execution-requests/{rid}/claim",
                            headers={"X-Tenant-Id": TENANT, "Authorization": "Bearer " + token},
                            json={
                                "adapter_id": target,
                                "adapter_kind": "task",
                                "delivery_token": uuid4().hex,
                            },
                        )
                        assert response.status_code == 200, response.text
                        result = response.json()
                    (item,) = (await history())["plan_history"]["authorization"]["requests"]
                    assert item["delivery_attempt_id"] == result["delivery_attempt_id"]
                    assert item["execution_request_id"] == rid and result["accepted"]
        finally:
            server.should_exit = True
            try:
                await serve
            finally:
                sock.close()

    _run(run())


@_requires_platform
@pytest.mark.skipif(
    not os.getenv("TEST_NATS_URL", "").strip(), reason="requires disposable JetStream"
)
@pytest.mark.parametrize(
    "fault",
    [
        "lost_receipt",
        "lost_ack",
        "revoked_before_delivery",
        "publish_commit_race",
        "expired_before_claim",
        "expired_after_claim",
    ],
)
def test_human_task_inbox_recovery_after_revocation(monkeypatch, fault):
    """A real, separate provider stream stores at most one notice despite lost returns."""
    import task_recipient
    import task_relay
    from nats.js.api import ConsumerConfig, DiscardPolicy
    from persistence import claim_execution_request

    import nats

    async def run():
        tenant = str(uuid4())
        monkeypatch.setattr(sys.modules[__name__], "TENANT", tenant)
        name, inbox = "POINTER_" + uuid4().hex, "INBOX_" + uuid4().hex
        key = uuid4().hex
        for k, v in {
            "DECISION_SERVICE_SOR_ENABLED": "true",
            "DECISION_TASK_RECIPIENT_ENABLED": "1",
            "DECISION_TASK_TENANT": tenant,
            "DECISION_TASK_STREAM": name,
            "DECISION_TASK_INBOX": inbox,
            "DECISION_TASK_CONSUMER": "human",
            "DECISION_TASK_DELIVERY_KEY": key,
            "NATS_URL": os.environ["TEST_NATS_URL"],
        }.items():
            monkeypatch.setenv(k, v)
        recipient = task_recipient.Recipient(
            tenant,
            "human-provider",
            name,
            "human",
            inbox,
            key.encode(),
        )
        async with AsyncExitStack() as cleanup:
            client = await nats.connect(os.environ["TEST_NATS_URL"], allow_reconnect=False)
            cleanup.push_async_callback(client.close)
            js = client.jetstream()
            topic = task_relay.subject(tenant)
            await js.add_stream(name=name, subjects=[topic])
            cleanup.push_async_callback(js.delete_stream, name)
            await js.add_consumer(name, ConsumerConfig(durable_name="human", filter_subject=topic))
            await js.add_stream(
                name=inbox,
                subjects=[recipient.prefix + "*"],
                max_msgs_per_subject=1,
                discard=DiscardPolicy.NEW,
                discard_new_per_subject=True,
                deny_delete=True,
                deny_purge=True,
            )
            cleanup.push_async_callback(js.delete_stream, inbox)
            sub = await recipient.bind(js)
            async with _live_platform(monkeypatch) as (admin, field, actors, specialty):
                delivery = await _prepared_task(monkeypatch, admin, field, actors, "inbox")
                rid = delivery["execution_request_id"]

                async def attempts():
                    conn = await _connect()
                    try:
                        async with conn.transaction(readonly=True):
                            await conn.execute(
                                "SELECT set_config('app.current_tenant',$1,true)", tenant
                            )
                            return await conn.fetch(
                                """SELECT receipt_id, receipt_status, receipt_payload
                                   FROM decision_execution_delivery_attempts
                                   WHERE tenant_id=$1::uuid AND execution_request_id=$2""",
                                tenant,
                                rid,
                            )
                    finally:
                        await conn.close()

                if fault == "publish_commit_race":

                    async def publish_then_read(*args, **kwargs):
                        ack = await js.publish(*args, **kwargs)
                        (early,) = await sub.fetch(1, timeout=2)
                        outcome = await recipient.deliver(js, early)
                        assert outcome is task_recipient.DeliveryOutcome.DEFERRED
                        assert (await js.stream_info(inbox)).state.messages == 0
                        await early.nak()
                        return ack

                    # Publish inside the real relay transaction, before it changes the outbox row.
                    assert await task_relay.publish_one(
                        SimpleNamespace(publish=publish_then_read), tenant, name
                    )
                    assert await task_recipient.run_batch() == {
                        "accepted": 1,
                        "deferred": 0,
                        "rejected": 0,
                    }
                    assert (await sub.consumer_info()).num_ack_pending == 0
                    assert (await js.stream_info(inbox)).state.messages == 1
                    assert (await attempts())[0]["receipt_status"] == "accepted"
                    return

                assert await task_relay.publish_one(js, tenant, name)
                (msg,) = await sub.fetch(1, timeout=2)
                if fault == "expired_before_claim":
                    monkeypatch.setenv("DECISION_EXECUTION_REQUEST_MAX_AGE_S", "0.000001")
                    assert (
                        await recipient.deliver(js, msg) is task_recipient.DeliveryOutcome.REJECTED
                    )
                    assert not await attempts()
                    assert (await js.stream_info(inbox)).state.messages == 0
                    return
                if fault in {"revoked_before_delivery", "expired_after_claim"}:
                    import hmac

                    delivery["delivery_token"] = hmac.digest(
                        recipient.key, (recipient.prefix + rid).encode(), "sha256"
                    ).hex()
                    # Crash after a valid claim but before creating any provider notice.
                    first = await claim_execution_request(**delivery)
                    assert first["status"] == "ok" and first["plan_window_remaining_s"] > 0
                    if fault == "expired_after_claim":
                        monkeypatch.setenv("DECISION_EXECUTION_REQUEST_MAX_AGE_S", "0.000001")
                    else:
                        await specialty("revoke")
                    outcome = await recipient.deliver(js, msg)
                    assert outcome is task_recipient.DeliveryOutcome.DEFERRED
                    assert (await js.stream_info(inbox)).state.messages == 0
                    assert (await attempts())[0]["receipt_id"] is None
                    assert (await sub.consumer_info()).num_ack_pending == 1
                    return
                if fault == "lost_receipt":

                    async def unavailable(**kwargs):
                        raise TimeoutError("provider committed before the receipt store recovered")

                    with monkeypatch.context() as patch:
                        patch.setattr(task_recipient, "record_execution_receipt", unavailable)
                        with pytest.raises(TimeoutError):
                            await recipient.deliver(js, msg)
                    assert (await attempts())[0]["receipt_id"] is None
                else:
                    outcome = await recipient.deliver(js, msg)
                    assert outcome is task_recipient.DeliveryOutcome.ACCEPTED
                    assert (await attempts())[0]["receipt_id"]
                notice = await js.get_last_msg(inbox, recipient.prefix + rid)
                assert json.loads(notice.data)["field_id"] == field
                assert (await sub.consumer_info()).num_ack_pending == 1
                # The process restarts with the same credential, after the reviewer lost authority.
                await specialty("revoke")
                await msg.nak()
                assert await task_recipient.run_batch() == {
                    "accepted": 1,
                    "deferred": 0,
                    "rejected": 0,
                }
                assert (await sub.consumer_info()).num_ack_pending == 0
                assert (await js.stream_info(inbox)).state.messages == 1
                (receipt,) = await attempts()
                assert receipt["receipt_status"] == "accepted"
                assert json.loads(receipt["receipt_payload"]) == {
                    "provider_task_id": recipient.prefix + rid,
                    "stream": inbox,
                    "sequence": notice.seq,
                }

    _run(run())


@pytest.mark.skipif(
    not os.getenv("TEST_NATS_URL", "").strip(), reason="requires disposable JetStream"
)
def test_task_recipient_refuses_replaceable_or_cross_tenant_inbox():
    import task_recipient
    import task_relay
    from nats.js.api import ConsumerConfig

    import nats

    async def run():
        tenant = str(uuid4())
        name, inbox = "POINTER_" + uuid4().hex, "INBOX_" + uuid4().hex
        recipient = task_recipient.Recipient(
            tenant, "human-provider", name, "human", inbox, uuid4().hex.encode()
        )
        async with AsyncExitStack() as cleanup:
            client = await nats.connect(os.environ["TEST_NATS_URL"], allow_reconnect=False)
            cleanup.push_async_callback(client.close)
            js = client.jetstream()
            topic = task_relay.subject(tenant)
            other = task_relay.subject(str(uuid4()))
            await js.add_stream(name=name, subjects=[topic, other])
            cleanup.push_async_callback(js.delete_stream, name)
            await js.add_consumer(name, ConsumerConfig(durable_name="human", filter_subject=other))
            with pytest.raises(RuntimeError, match="tenant-scoped"):
                await recipient.bind(js)
            await js.delete_consumer(name, "human")
            await js.add_consumer(name, ConsumerConfig(durable_name="human", filter_subject=topic))
            await js.add_stream(name=inbox, subjects=[recipient.prefix + "*"])
            cleanup.push_async_callback(js.delete_stream, inbox)
            with pytest.raises(RuntimeError, match="immutable"):
                await recipient.bind(js)
            assert (await js.stream_info(inbox)).state.messages == 0

    _run(run())


@_requires_platform
@pytest.mark.skipif(
    not os.getenv("TEST_NATS_URL", "").strip(), reason="requires disposable JetStream"
)
@pytest.mark.parametrize("blocked", [25, 1000])
def test_human_task_inbox_reads_past_full_batch_of_refused_pointers(monkeypatch, blocked):
    """A valid task reaches the inbox even when refusals could fill MaxAckPending."""
    import task_recipient
    import task_relay
    from nats.js.api import ConsumerConfig, DiscardPolicy

    import nats

    async def run():
        tenant = str(uuid4())
        monkeypatch.setattr(sys.modules[__name__], "TENANT", tenant)
        name, inbox = "POINTER_" + uuid4().hex, "INBOX_" + uuid4().hex
        key = uuid4().hex
        for k, v in {
            "DECISION_SERVICE_SOR_ENABLED": "true",
            "DECISION_TASK_RECIPIENT_ENABLED": "1",
            "DECISION_TASK_TENANT": tenant,
            "DECISION_TASK_STREAM": name,
            "DECISION_TASK_INBOX": inbox,
            "DECISION_TASK_CONSUMER": "human",
            "DECISION_TASK_DELIVERY_KEY": key,
            "NATS_URL": os.environ["TEST_NATS_URL"],
        }.items():
            monkeypatch.setenv(k, v)
        recipient = task_recipient.Recipient(
            tenant, "human-provider", name, "human", inbox, key.encode()
        )
        async with AsyncExitStack() as cleanup:
            client = await nats.connect(os.environ["TEST_NATS_URL"], allow_reconnect=False)
            cleanup.push_async_callback(client.close)
            js = client.jetstream()
            topic = task_relay.subject(tenant)
            await js.add_stream(name=name, subjects=[topic])
            cleanup.push_async_callback(js.delete_stream, name)
            await js.add_consumer(
                name,
                ConsumerConfig(durable_name="human", filter_subject=topic, max_ack_pending=1000),
            )
            await js.add_stream(
                name=inbox,
                subjects=[recipient.prefix + "*"],
                max_msgs_per_subject=1,
                discard=DiscardPolicy.NEW,
                discard_new_per_subject=True,
                deny_delete=True,
                deny_purge=True,
            )
            cleanup.push_async_callback(js.delete_stream, inbox)
            async with _live_platform(monkeypatch) as (admin, field, actors, _specialty):
                for _ in range(blocked):
                    await js.publish(
                        topic,
                        json.dumps(
                            {
                                "tenant_id": tenant,
                                "execution_request_id": "exec_" + uuid4().hex[:20],
                            }
                        ).encode(),
                        headers={"Nats-Msg-Id": uuid4().hex},
                    )
                delivery = await _prepared_task(monkeypatch, admin, field, actors, "inbox")
                rid = delivery["execution_request_id"]
                assert await task_relay.publish_one(js, tenant, name)
                initial = await js.consumer_info(name, "human")
                assert initial.num_pending == blocked + 1
                assert initial.config.max_ack_pending == 1000

                runs = [await task_recipient.run_batch() for _ in range(blocked // 100 + 1)]
                final = await js.consumer_info(name, "human")
                assert sum(batch["accepted"] for batch in runs) == 1, (
                    f"valid tail still pending: {final.num_pending=}, {final.num_ack_pending=}, {runs=}"
                )
                assert sum(batch["rejected"] for batch in runs) == blocked
                assert not any(batch["deferred"] for batch in runs)
                state = (await js.stream_info(inbox)).state
                assert state.messages == 1
                saved = await js.get_last_msg(inbox, recipient.prefix + rid)
                assert json.loads(saved.data)["execution_request_id"] == rid
                consumer = await js.consumer_info(name, "human")
                assert consumer.num_pending == 0
                assert consumer.num_ack_pending == 0

    _run(run())


def test_task_pointer_for_another_target_survives_primary_lookup(monkeypatch):
    """One tenant subject can contain messages for multiple task targets."""
    import task_recipient as task

    async def run():
        conn = await _connect()
        try:
            await conn.execute(f"""
                CREATE TEMP VIEW decision_execution_requests AS SELECT
                    '{TENANT}'::uuid tenant_id, 'exec_00000000000000000001' execution_request_id,
                    'task' target_type, 'south' target_id, 'irrigation' operation_type,
                    'd' decision_id, 'a' dispatch_authorization_id, now() requested_at;
                CREATE TEMP VIEW decision_record AS SELECT
                    '{TENANT}'::uuid tenant_id, 'd' decision_id, 'f' field_id,
                    '{{"task_source":{{"target_id":"south","season_id":"s"}}}}'::jsonb decision_value;
                CREATE TEMP VIEW decision_outbox_events AS SELECT
                    '{TENANT}'::uuid tenant_id, 'exec_00000000000000000001' aggregate_id,
                    'e' event_id, 'EXECUTION_REQUEST_CREATED' event_type,
                    'decision_execution_requests' aggregate_type, 'published' status,
                    now() published_at,
                    '{{"target_type":"task","target_id":"south","dispatch_authorization_id":"a"}}'::jsonb payload;
            """)

            async def acquire():
                return conn

            monkeypatch.setattr(task, "acquire_connection", acquire)
            recipient = task.Recipient(TENANT, "north", "tasks", "worker", "inbox", b"k" * 32)
            msg = SimpleNamespace(
                subject=task.subject(TENANT),
                data=json.dumps(
                    {
                        "tenant_id": TENANT,
                        "execution_request_id": "exec_00000000000000000001",
                    }
                ).encode(),
                headers={"Nats-Msg-Id": "e"},
            )
            assert await recipient.deliver(None, msg) is task.DeliveryOutcome.DEFERRED
        finally:
            if not conn.is_closed():
                await conn.close()

    _run(run())
