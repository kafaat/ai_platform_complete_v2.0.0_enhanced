"""Registry replay identity and concurrent insert contracts on real PostgreSQL.

Apply the original decision migrations before running this module. A restricted
DATABASE_URL also enables the RLS checks; no query/response doubles are used.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

DB = os.getenv("DATABASE_URL", "").strip()
REQUIRED = os.getenv("REGISTRY_REPLAY_CERTIFICATION_REQUIRED") == "1"
if REQUIRED and not DB:
    pytest.fail("registry replay certification requires DATABASE_URL", pytrace=False)
pytestmark = pytest.mark.skipif(not DB, reason="requires migrated PostgreSQL")

CASES = {
    "activation_receipt": {
        "function": "record_model_registry_activation_receipt",
        "resource_arg": "command_id",
        "resource_column": "activation_command_id",
        "actor_arg": "recorded_by",
        "table": "decision_model_registry_activation_receipts",
        "id_column": "activation_receipt_id",
        "event": "MODEL_REGISTRY_ACTIVATION_RECEIPT_RECORDED",
    },
    "rollback_command": {
        "function": "create_model_registry_rollback_command",
        "resource_arg": "receipt_id",
        "resource_column": "activation_receipt_id",
        "actor_arg": "requested_by",
        "table": "decision_model_registry_rollback_commands",
        "id_column": "rollback_command_id",
        "event": "MODEL_REGISTRY_ROLLBACK_COMMAND_CREATED",
    },
    "rollback_receipt": {
        "function": "record_model_registry_rollback_receipt",
        "resource_arg": "command_id",
        "resource_column": "rollback_command_id",
        "actor_arg": "recorded_by",
        "table": "decision_model_registry_rollback_receipts",
        "id_column": "rollback_receipt_id",
        "event": "MODEL_REGISTRY_ROLLBACK_RECEIPT_RECORDED",
    },
}


def run(coro):
    async def managed():
        import persistence

        try:
            return await coro
        finally:
            await persistence.close_pools()

    return asyncio.run(managed())


async def connect():
    import asyncpg

    return await asyncpg.connect(DB, statement_cache_size=0)


async def insert(conn, table, values):
    # Table and column names below are fixed test fixtures, never request inputs.
    columns = list(values)
    arguments = ",".join(f"${index + 1}" for index in range(len(columns)))
    await conn.execute(
        f"INSERT INTO {table} ({','.join(columns)}) VALUES ({arguments})", *values.values()
    )


@pytest.fixture(autouse=True)
def owner_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISION_MODEL_RELEASES_FILE", str(tmp_path / "registry-owner.json"))


def seed_owner(tenant, candidate, previous):
    """Give exactly the prepared tenant and command an independently readable release."""
    from model_governance import Release

    release = Release(
        owner_reference="registry-replay-test",
        feature_set_id=None,
        evaluation={
            "dataset_fingerprint": "d" * 64,
            "dataset_count": 1,
            "evaluator_version": "fixture",
            "baseline_metrics": {"accuracy": 0.5},
            "candidate_metrics": {"accuracy": 0.8},
            "candidate_artifact_uri": "memory://candidate",
            "candidate_artifact_digest": candidate,
            "artifact_format": "fixture",
        },
        holdout={
            "tested_independent_fields": 2,
            "tested_independent_seasons": 2,
            "dataset_frozen_at": "2026-01-01T00:00:00Z",
            "evaluation_completed_at": "2026-01-02T00:00:00Z",
        },
        policy={
            "policy_version": "fixture",
            "primary_metric": "accuracy",
            "min_improvement": 0.1,
            "max_regression": 0.0,
            "lower_is_better": False,
            "guardrail_metrics": [],
        },
        target_environment="staging",
        registry_alias="local-test",
        previous_artifact_uri="memory://previous",
        previous_artifact_digest=previous,
    )
    catalog = Path(os.environ["DECISION_MODEL_RELEASES_FILE"])
    catalog.write_text(json.dumps({tenant: {"registry-contract-fixture": release.model_dump()}}))
    catalog.chmod(0o600)
    return release


async def prepare(case, *, claim_activation=True, claim_rollback=True):
    import persistence
    from main import (
        ModelRegistryActivationReceiptIn,
        ModelRegistryRollbackIn,
        ModelRegistryRollbackReceiptIn,
    )

    tenant = str(uuid4())
    prefix = "registry_contract_" + uuid4().hex
    ids = {
        name: prefix + "_" + name for name in ("eval", "promotion", "request", "review", "command")
    }
    candidate, previous = "a" * 64, "b" * 64
    release = seed_owner(tenant, candidate, previous)
    conn = await connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
            common = {
                "tenant_id": tenant,
                "model_id": "registry-contract-fixture",
                "candidate_artifact_uri": "memory://candidate",
                "candidate_artifact_digest": candidate,
                "idempotency_key": ids["eval"],
                "request_hash": candidate,
            }
            await insert(
                conn,
                "decision_model_evaluation_runs",
                {
                    **common,
                    "evaluation_run_id": ids["eval"],
                    "dataset_fingerprint": "d" * 64,
                    "dataset_count": 1,
                    "evaluator_version": "fixture",
                    "baseline_metrics": json.dumps(release.evaluation.baseline_metrics),
                    "candidate_metrics": json.dumps(release.evaluation.candidate_metrics),
                    "metadata": json.dumps({"holdout": release.holdout}),
                    "artifact_format": "fixture",
                    "evaluated_by": "evaluator",
                },
            )
            await insert(
                conn,
                "decision_model_promotion_decisions",
                {
                    **common,
                    "promotion_decision_id": ids["promotion"],
                    "evaluation_run_id": ids["eval"],
                    "policy_version": "fixture",
                    "policy_snapshot": json.dumps(
                        {
                            **release.policy.model_dump(exclude={"policy_version"}),
                            "release_fingerprint": release.fingerprint(),
                        }
                    ),
                    "metric_deltas": "{}",
                    "decision_state": "promotion_eligible",
                    "decision_reason": "fixture",
                    "decided_by": "decider",
                },
            )
            await insert(
                conn,
                "decision_model_activation_requests",
                {
                    **common,
                    "activation_request_id": ids["request"],
                    "promotion_decision_id": ids["promotion"],
                    "evaluation_run_id": ids["eval"],
                    "target_environment": "staging",
                    "requested_by": "requester",
                },
            )
            await insert(
                conn,
                "decision_model_activation_reviews",
                {
                    "activation_review_id": ids["review"],
                    "tenant_id": tenant,
                    "activation_request_id": ids["request"],
                    "review_decision": "approved",
                    "review_reason": "fixture",
                    "registry_alias": "local-test",
                    "previous_artifact_uri": "memory://previous",
                    "previous_artifact_digest": previous,
                    "reviewed_by": "independent-reviewer",
                    "idempotency_key": ids["review"],
                    "request_hash": candidate,
                },
            )
            await insert(
                conn,
                "decision_model_registry_activation_commands",
                {
                    "activation_command_id": ids["command"],
                    "tenant_id": tenant,
                    "activation_review_id": ids["review"],
                    "activation_request_id": ids["request"],
                    "model_id": "registry-contract-fixture",
                    "target_environment": "staging",
                    "registry_alias": "local-test",
                    "candidate_artifact_uri": "memory://candidate",
                    "candidate_artifact_digest": candidate,
                    "previous_artifact_uri": "memory://previous",
                    "previous_artifact_digest": previous,
                    "created_by": "independent-reviewer",
                },
            )
    finally:
        await conn.close()

    actor, adapter, token = "registry-operator", "test-adapter", "fixture-delivery-proof"
    if claim_activation:
        claimed = await persistence.claim_model_registry_activation_command(
            tenant_id=tenant, command_id=ids["command"], adapter_id=adapter, delivery_token=token
        )
        assert claimed["status"] == "ok", claimed
    activation = ModelRegistryActivationReceiptIn(
        adapter_id=adapter,
        delivery_token=token,
        receipt_state="activated",
        active_artifact_uri="memory://candidate",
        active_artifact_digest=candidate,
        registry_version="fixture",
        idempotency_key=prefix + "_receipt",
    )
    state = SimpleNamespace(tenant=tenant, actor=actor, target=ids["command"], payload=activation)
    if case == "activation_receipt":
        return state
    receipt = await persistence.record_model_registry_activation_receipt(
        tenant_id=tenant, command_id=ids["command"], recorded_by=actor, payload=activation
    )
    rollback = ModelRegistryRollbackIn(
        reason="fixture rollback", idempotency_key=prefix + "_rollback"
    )
    state.target, state.payload = receipt["activation_receipt_id"], rollback
    if case == "rollback_command":
        return state
    command = await persistence.create_model_registry_rollback_command(
        tenant_id=tenant, receipt_id=state.target, requested_by=actor, payload=rollback
    )
    state.target = command["rollback_command_id"]
    if claim_rollback:
        await persistence.claim_model_registry_rollback_command(
            tenant_id=tenant, command_id=state.target, adapter_id=adapter, delivery_token=token
        )
    state.payload = ModelRegistryRollbackReceiptIn(
        adapter_id=adapter,
        delivery_token=token,
        receipt_state="rolled_back",
        active_artifact_uri="memory://previous",
        active_artifact_digest=previous,
        registry_version="fixture",
        idempotency_key=prefix + "_rollback_receipt",
    )
    return state


async def submit(case, state, *, target=None, actor=None, payload=None, tenant=None):
    import persistence

    spec = CASES[case]
    return await getattr(persistence, spec["function"])(
        tenant_id=tenant or state.tenant,
        payload=payload or state.payload,
        **{spec["resource_arg"]: target or state.target, spec["actor_arg"]: actor or state.actor},
    )


async def assert_single_row_and_event(case, state, result):
    spec = CASES[case]
    conn = await connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", state.tenant)
            ids = await conn.fetch(
                f"SELECT {spec['id_column']} FROM {spec['table']} WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                state.tenant,
                state.payload.idempotency_key,
            )
            events = await conn.fetch(
                "SELECT aggregate_id FROM decision_outbox_events WHERE tenant_id=$1::uuid AND event_type=$2 AND aggregate_id=$3",
                state.tenant,
                spec["event"],
                result[spec["id_column"]],
            )
            assert [row[spec["id_column"]] for row in ids] == [result[spec["id_column"]]]
            assert [row["aggregate_id"] for row in events] == [result[spec["id_column"]]]
    finally:
        await conn.close()


@pytest.mark.parametrize("case", CASES)
def test_first_and_replay_have_the_same_persisted_proof(case):
    async def exercise():
        state = await prepare(case)
        first = await submit(case, state)
        replay = await submit(case, state)
        assert first["status"] == replay["status"] == "ok"
        assert first["replay"] is False and replay["replay"] is True
        assert {k: v for k, v in first.items() if k != "replay"} == {
            k: v for k, v in replay.items() if k != "replay"
        }
        assert first[CASES[case]["resource_column"]] == state.target
        assert first[CASES[case]["actor_arg"]] == state.actor
        await assert_single_row_and_event(case, state, first)

    run(exercise())


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("mismatch", ["resource", "actor", "body"])
def test_same_key_cannot_be_rebound(case, mismatch):
    async def exercise():
        state = await prepare(case)
        first = await submit(case, state)
        changes = (
            {"target": state.target + "_other"}
            if mismatch == "resource"
            else {"actor": "other-operator"}
        )
        if mismatch == "body":
            field = "reason" if case == "rollback_command" else "registry_version"
            changes = {"payload": state.payload.model_copy(update={field: "changed"})}
        result = await submit(case, state, **changes)
        assert result == {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
        await assert_single_row_and_event(case, state, first)

    run(exercise())


@pytest.mark.parametrize("case", CASES)
def test_second_key_for_the_same_terminal_resource_is_a_conflict(case):
    async def exercise():
        state = await prepare(case)
        first = await submit(case, state)
        second = await submit(
            case,
            state,
            payload=state.payload.model_copy(update={"idempotency_key": "different-key"}),
        )
        assert second["status"] == "conflict"
        await assert_single_row_and_event(case, state, first)

    run(exercise())


@pytest.mark.parametrize("case", CASES)
def test_foreign_tenant_cannot_replay_or_read_the_original_row(case):
    async def exercise():
        state = await prepare(case)
        first = await submit(case, state)
        foreign = str(uuid4())
        assert await submit(case, state, tenant=foreign) == {"status": "not_found"}
        conn = await connect()
        try:
            role = await conn.fetchrow(
                "SELECT rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
            if role["rolsuper"] or role["rolbypassrls"]:
                if REQUIRED:
                    pytest.fail("registry replay certification requires NOSUPERUSER NOBYPASSRLS")
                pytest.skip("RLS proof requires a NOSUPERUSER NOBYPASSRLS connection")
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", foreign)
                assert (
                    await conn.fetchval(
                        f"SELECT count(*) FROM {CASES[case]['table']} WHERE tenant_id=$1::uuid",
                        state.tenant,
                    )
                    == 0
                )
        finally:
            await conn.close()
        await assert_single_row_and_event(case, state, first)

    run(exercise())


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("other_actor", [False, True])
def test_concurrent_inserts_return_one_proof_or_an_identity_conflict(case, other_actor):
    async def exercise():
        state = await prepare(case)
        table = CASES[case]["table"]
        blocker = await connect()
        tasks = []
        try:
            async with blocker.transaction():
                await blocker.execute(f"LOCK TABLE {table} IN SHARE MODE")
                tasks = [
                    asyncio.create_task(submit(case, state)),
                    asyncio.create_task(
                        submit(case, state, actor="other-operator" if other_actor else state.actor)
                    ),
                ]
                # Both callers miss the initial replay lookup before either can insert.
                async with asyncio.timeout(10):
                    while True:
                        await blocker.execute("SELECT pg_stat_clear_snapshot()")
                        waiting = await blocker.fetchval(
                            "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                            "AND usename=current_user AND wait_event_type='Lock' AND query LIKE $1",
                            "%INSERT INTO " + table + "%",
                        )
                        if waiting == 2:
                            break
                        await asyncio.sleep(0.01)
            results = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await blocker.close()
        winners = [r for r in results if r.get("replay") is False]
        assert len(winners) == 1
        first = winners[0]
        other = next(r for r in results if r is not first)
        if other_actor:
            assert other == {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
        else:
            assert other["replay"] is True
            assert {k: v for k, v in first.items() if k != "replay"} == {
                k: v for k, v in other.items() if k != "replay"
            }
        await assert_single_row_and_event(case, state, first)

    run(exercise())


@pytest.mark.parametrize("kind", ["activation", "rollback"])
@pytest.mark.parametrize("mismatch", [None, "adapter", "token"])
def test_concurrent_claims_replay_only_the_matching_adapter_proof(kind, mismatch):
    async def exercise():
        import persistence

        state = await prepare(
            "activation_receipt" if kind == "activation" else "rollback_receipt",
            claim_activation=kind != "activation",
            claim_rollback=False,
        )
        table = f"decision_model_registry_{kind}_claims"
        claim = getattr(persistence, f"claim_model_registry_{kind}_command")
        first = {"adapter_id": "test-adapter", "delivery_token": "fixture-delivery-proof"}
        second = dict(first)
        if mismatch:
            second["adapter_id" if mismatch == "adapter" else "delivery_token"] = "other-proof"
        blocker = await connect()
        tasks = []
        try:
            async with blocker.transaction():
                await blocker.execute(f"LOCK TABLE {table} IN SHARE MODE")
                tasks = [
                    asyncio.create_task(
                        claim(tenant_id=state.tenant, command_id=state.target, **proof)
                    )
                    for proof in (first, second)
                ]
                async with asyncio.timeout(10):
                    while True:
                        await blocker.execute("SELECT pg_stat_clear_snapshot()")
                        waiting = await blocker.fetchval(
                            "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                            "AND usename=current_user AND wait_event_type='Lock' AND query LIKE $1",
                            "%INSERT INTO " + table + "%",
                        )
                        if waiting == 2:
                            break
                        await asyncio.sleep(0.01)
            results = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await blocker.close()
        winners = [result for result in results if result.get("replay") is False]
        assert len(winners) == 1
        winner = winners[0]
        other = next(result for result in results if result is not winner)
        if mismatch:
            assert other["status"] == "conflict"
        else:
            assert other["replay"] is True
            assert {k: v for k, v in winner.items() if k != "replay"} == {
                k: v for k, v in other.items() if k != "replay"
            }
        conn = await connect()
        try:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", state.tenant)
                assert (
                    await conn.fetchval(
                        f"SELECT count(*) FROM {table} WHERE tenant_id=$1::uuid AND {kind}_command_id=$2",
                        state.tenant,
                        state.target,
                    )
                    == 1
                )
                assert (
                    await conn.fetchval(
                        "SELECT count(*) FROM decision_outbox_events WHERE tenant_id=$1::uuid AND aggregate_id=$2",
                        state.tenant,
                        winner[f"{kind}_claim_id"],
                    )
                    == 1
                )
        finally:
            await conn.close()

    run(exercise())
