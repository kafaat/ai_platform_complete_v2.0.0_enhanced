"""The 12 platform writers extracted after v346 under one non-bypass login.

Each test owns a tenant in a rolled-back transaction. Workers cannot claim rows
from other tests, publish to NATS, or reach a deployed backend.
"""

from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from api import phase_runtime_store as store
from api import phase_runtime_workers as workers
from api import platform_runtime
from api.routers import decision_policies, documents, field_intelligence, recommendations
from core import workflow_engine as workflow
from test_owner_commands_live_pg import _transaction

from shared.autonomous_farm_os_phase9 import flatten_feature_record

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@asynccontextmanager
async def scoped():
    async with _transaction() as db:
        assert not await db.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        )
        tenant = uuid4()
        await store._set_rls_tenant(db, tenant)
        yield db, tenant


async def test_owner_routes_and_outbox_remain_in_one_scoped_transaction(monkeypatch):
    async with scoped() as (db, tenant):
        user = SimpleNamespace(tenant_id=str(tenant), user_id=str(uuid4()), farm_scope_loaded=False)

        @asynccontextmanager
        async def connection(actor):
            assert actor is user
            async with db.transaction():
                yield db

        for module in (platform_runtime, decision_policies, documents):
            monkeypatch.setattr(module, "tenant_connection", connection)
        monkeypatch.setattr(platform_runtime, "_DB_POOL", object())
        monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
        field = str(uuid4())
        policy = await decision_policies.create_policy(
            decision_policies.PolicyCreateRequest(name="test", effect={"auto_block": True}), user
        )
        assert policy["effect"] == {"auto_block": True}
        document = await documents.register_document(
            documents.DocumentRequest(category="report", title="field"), None, user
        )
        assert (
            await db.fetchval("SELECT title FROM documents WHERE doc_id=$1", document["doc_id"])
            == "field"
        )
        snapshot = await field_intelligence._persist_evidence_snapshot(
            user,
            field,
            {
                "confidence": 0.85,
                "evidence_graph": {
                    "summary": {"evidence_count": 1},
                    "nodes": [{"source": "station", "token": "remove"}],
                },
            },
        )
        graph = await db.fetchval(
            "SELECT evidence_graph::text FROM field_evidence_snapshots WHERE id=$1", snapshot
        )
        assert "station" in graph and "remove" not in graph

        async def rejected(conn, *args, **kwargs):
            assert conn is db and kwargs["critical"]
            return False

        monkeypatch.setattr(recommendations, "_emit_domain_event", rejected)
        rec = str(uuid4())
        with pytest.raises(RuntimeError, match="recommendation_event_not_stored"):
            async with db.transaction():
                await recommendations._persist_recommendation_on_connection(
                    db, user, SimpleNamespace(field_id=field), {"rec_id": rec, "delivered": True}
                )
        assert not await db.fetchval("SELECT COUNT(*) FROM recommendations WHERE rec_id=$1", rec)
        await recommendations.decisions.issue(
            db,
            tenant=str(tenant),
            rec_id=rec,
            farm_id=None,
            field_id=field,
            crop=None,
            delivered=True,
            reason_ar=None,
            recommendation={"weather": True},
            cross_reference={},
            provenance={},
            issued_at=None,
            transaction_time=True,
        )
        assert await db.fetchval("SELECT issued_at=now() FROM recommendations WHERE rec_id=$1", rec)
        await store._set_rls_tenant(db, uuid4())
        assert not await db.fetchval("SELECT count(*) FROM recommendations WHERE rec_id=$1", rec)
        assert not await db.fetchval(
            "SELECT count(*) FROM documents WHERE doc_id=$1", document["doc_id"]
        )


async def test_window_and_tenant_are_part_of_candidate_identity():
    async with scoped() as (db, tenant):
        when = datetime.now(UTC)

        def feature(owner, observed):
            return flatten_feature_record(
                entity_type="field",
                entity_id="f",
                feature_set="irrigation",
                source_state_id="s",
                features={"temp": 28},
                lineage={"tenant_id": str(owner), "event_time": observed.isoformat()},
            )

        first = feature(tenant, when)
        later = feature(tenant, when + timedelta(days=1))
        foreign = feature(uuid4(), when)
        assert len({r["feature_id"] for r in (first, later, foreign)}) == 3
        for row in (first, first, later):
            await store.feature_candidates.store(
                db, tenant=tenant, record=row, event_time=datetime.fromisoformat(row["event_time"])
            )
        with pytest.raises(ValueError, match="feature_tenant_mismatch"):
            await store.feature_candidates.store(db, tenant=tenant, record=foreign, event_time=when)
        with pytest.raises(ValueError, match="feature_identity_conflict"):
            await store.feature_candidates.store(
                db, tenant=tenant, record={**first, "entity_id": "other"}, event_time=when
            )
        assert (
            await db.fetchval(
                "SELECT count(*) FROM field_feature_store_candidate WHERE tenant_id=$1", tenant
            )
            == 2
        )

        async def snapshot(payload):
            await store.evidence_commands.capture_features(
                db,
                tenant=tenant,
                feature_set_id="irrigation",
                as_of=when,
                snapshot={"snapshot_id": "snap", "row_count": 1, "rows": [payload]},
            )

        await snapshot(first)
        await snapshot(first)
        with pytest.raises(ValueError, match="snapshot_identity_conflict"):
            await snapshot(later)


async def test_model_registry_replay_and_worker_dispatch_are_scoped(monkeypatch):
    async with scoped() as (db, tenant):
        models = store.model_commands
        model = {"model_id": str(uuid4()), "name": str(uuid4()), "task": "yield", "version": "1"}
        await models.register(db, model)
        await models.register(db, model)
        with pytest.raises(ValueError, match="model_version_identity_conflict"):
            await models.register(db, {**model, "model_id": str(uuid4())})
        promotion = {
            "promotion_id": "p",
            "alias": "test",
            "decision": "promote",
            "target_model_id": model["model_id"],
        }
        await models.request_promotion(db, tenant, promotion)
        with pytest.raises(ValueError, match="promotion_identity_conflict"):
            await models.request_promotion(
                db, tenant, {**promotion, "target_model_id": "different"}
            )
        rollback = {
            "rollback_id": "r",
            "alias": "test",
            "to_model_id": "previous",
            "from_model_id": model["model_id"],
            "reason": "quality",
        }
        await models.plan_rollback(db, tenant, rollback)
        await models.plan_rollback(db, tenant, rollback)
        with pytest.raises(ValueError, match="rollback_identity_conflict"):
            await models.plan_rollback(db, tenant, {**rollback, "to_model_id": "other"})
        monkeypatch.setenv("MODEL_SERVING_ENABLED", "false")
        monkeypatch.setenv("MODEL_SERVING_ROLLBACK_ENABLED", "false")
        pool = SimpleNamespace(acquire=lambda: nullcontext(db))
        assert await workers.run_model_registry_once(pool) == 2
        assert await workers.run_model_registry_once(pool) == 0
        assert (
            await db.fetchval(
                "SELECT status FROM model_rollback_history_runtime WHERE tenant_id=$1", tenant
            )
            == "blocked"
        )
        assert (
            await db.fetchval(
                "SELECT status FROM model_promotion_history_runtime WHERE tenant_id=$1", tenant
            )
            == "blocked"
        )
        await db.execute(
            "UPDATE model_serving_aliases_runtime SET status='active' WHERE tenant_id=$1", tenant
        )
        await models.request_promotion(db, tenant, promotion)
        assert (
            await db.fetchval(
                "SELECT status FROM model_serving_aliases_runtime WHERE tenant_id=$1", tenant
            )
            == "active"
        )


async def test_plugin_reclaim_uses_token_and_never_reopens_cancelled_run():
    async with scoped() as (db, tenant):
        await db.execute(
            """INSERT INTO marketplace_plugin_execution_runs
            (tenant_id,app_id,installation_id,execution_id,action,decision,required_permission,idempotency_key,payload_digest,sandbox_policy)
            VALUES ($1,'a','i','exec','run','allow','p','exec','digest','{}'::jsonb)""",
            tenant,
        )
        plugins = workers.plugins
        (first,) = await plugins.claim_batch(db, "one", -1, 1, [])
        await plugins.reclaim_expired(db)
        (retry,) = await plugins.claim_batch(db, "two", 60, 1, [])
        assert not await plugins.finalize_claim(db, first, "queued")
        assert await plugins.finalize_claim(db, retry, "queued")
        await plugins.release_unsent(db, retry, "queued")
        (last,) = await plugins.claim_batch(db, "three", 60, 1, [])
        assert await plugins.finalize_claim(db, last, "cancelled")
        await plugins.release_unsent(db, retry, "queued")
        assert not await plugins.claim_batch(db, "four", 60, 1, [])
        with pytest.raises(ValueError, match="queue_requires_owner_command"):
            await workers.reclaim_expired(db, table="marketplace_plugin_execution_runs")


async def test_stale_workflow_save_cannot_steal_another_workers_claim():
    async with scoped() as (db, tenant):
        commands = workflow.workflow_commands
        state = workflow.WorkflowState(workflow_id=str(uuid4()), tenant_id=str(tenant)).to_dict()
        await commands.save(db, state, "old", -1)
        await commands.claim(db, state["workflow_id"], str(tenant), "new", 60)
        with pytest.raises(workflow.WorkflowLeasedError):
            await commands.save(db, {**state, "status": "completed"}, "old", 60)
        held = await db.fetchrow(
            "SELECT status,lease_owner FROM workflow_state WHERE workflow_id=$1",
            state["workflow_id"],
        )
        assert tuple(held) == ("running", "new")


async def test_cycle_refuses_mixed_tenants_before_the_first_database_call(monkeypatch):
    from api import phase9_autonomous_farm_os as phase9
    from fastapi import HTTPException

    tenant = str(uuid4())
    other = str(uuid4())
    request = SimpleNamespace(
        headers={"x-tenant-id": tenant}, app=SimpleNamespace(state=SimpleNamespace())
    )
    with pytest.raises(HTTPException, match="phase9_tenant_mismatch"):
        await store.persist_phase9_plan(request, {"tenant_id": other})
    monkeypatch.setattr(
        phase9,
        "run_phase9_autonomy_cycle",
        lambda **kw: {
            "execution_plan": {"tenant_id": tenant},
            "feature_store_batch": [{"tenant_id": other}],
        },
    )
    with pytest.raises(HTTPException, match="feature_tenant_mismatch"):
        await phase9.run_cycle(phase9.CycleRequest(canonical_runtime={}), request)
