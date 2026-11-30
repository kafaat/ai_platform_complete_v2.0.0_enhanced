"""Regression tests for remaining AI/RAG, confidence, projection & sync gaps."""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
for p in (str(ROOT), str(PLATFORM)):
    if p not in sys.path:
        sys.path.insert(0, p)


def test_agent_stores_forbids_inmemory_in_production_without_opt_in(monkeypatch):
    from services.ai_agronomist import agent_stores as S

    monkeypatch.setenv("SAHOOL_ENV", "production")
    monkeypatch.delenv("SAHOOL_AGENT_STORE_BACKEND", raising=False)
    monkeypatch.delenv("SAHOOL_ALLOW_INMEMORY_AGENT_STORE", raising=False)
    with pytest.raises(RuntimeError, match="in-memory agent store is forbidden in production"):
        S.build_approval_store()

    monkeypatch.setenv("SAHOOL_ALLOW_INMEMORY_AGENT_STORE", "true")
    assert isinstance(S.build_approval_store(), S.InMemoryApprovalStore)


def test_rag_rerank_does_not_swamp_rrf_ranking():
    from core.rag.production_qdrant import (
        HybridQdrantRetriever,
        KnowledgeChunk,
        RetrievedAnnotation,
        weighted_rrf_scores,
    )

    # Real default-weight (0.7/0.3) dense-only adjacent ranks:
    # s_A = 0.7/61 ≈ 0.0114754, s_B = 0.7/62 ≈ 0.0112903 (gap ≈ 0.0001851).
    rrf, _, _ = weighted_rrf_scores({"c1": 0.95, "c2": 0.80}, {})
    retriever = HybridQdrantRetriever.__new__(HybridQdrantRetriever)
    top_rrf = RetrievedAnnotation(
        chunk=KnowledgeChunk(
            chunk_id="c1",
            tenant_id="t1",
            text="FAO-56 crop evapotranspiration schedule",
            source_type="manual",
            document_id="doc1",
            chunk_index=0,
            total_chunks=1,
            metadata={"evidence_level": "reference"},
        ),
        dense_score=0.95,
        bm25_score=None,
        fused_score=rrf["c1"],
        dense_rank=1,
    )
    second_rrf_multi_hit = RetrievedAnnotation(
        chunk=KnowledgeChunk(
            chunk_id="c2",
            tenant_id="t1",
            text="wheat irrigation salinity barley nitrogen",
            source_type="manual",
            document_id="doc2",
            chunk_index=0,
            total_chunks=1,
            metadata={"evidence_level": "reference"},
        ),
        dense_score=0.80,
        bm25_score=None,
        fused_score=rrf["c2"],
        dense_rank=2,
    )
    ranked = retriever._rerank(
        "wheat irrigation salinity barley nitrogen", [second_rrf_multi_hit, top_rrf]
    )
    assert [r.chunk.chunk_id for r in ranked] == ["c1", "c2"]
    assert ranked[0].rerank_score >= ranked[1].rerank_score

    # Exact fused_score ties are broken by higher lexical overlap.
    tie_low = RetrievedAnnotation(
        chunk=KnowledgeChunk(
            chunk_id="t_a",
            tenant_id="t1",
            text="generic field note",
            source_type="manual",
            document_id="doc3",
            chunk_index=0,
            total_chunks=1,
            metadata={"evidence_level": "reference"},
        ),
        dense_score=0.70,
        bm25_score=None,
        fused_score=rrf["c2"],
    )
    tie_high = RetrievedAnnotation(
        chunk=KnowledgeChunk(
            chunk_id="t_b",
            tenant_id="t1",
            text="wheat irrigation schedule",
            source_type="manual",
            document_id="doc4",
            chunk_index=0,
            total_chunks=1,
            metadata={"evidence_level": "reference"},
        ),
        dense_score=0.70,
        bm25_score=None,
        fused_score=rrf["c2"],
    )
    tied = retriever._rerank("wheat irrigation", [tie_low, tie_high])
    assert [r.chunk.chunk_id for r in tied] == ["t_b", "t_a"]


def test_decision_confidence_caps_single_source_high_level():
    from api.decision_confidence import fuse_decision_confidence

    single = fuse_decision_confidence({"weather": {"value": 1.0}})
    assert single["confidence"] == 1.0
    assert single["level"] == "medium"
    assert single["provenance"]["coverage_capped"] is True
    assert single["provenance"]["coverage_ratio"] == 0.2

    multi = fuse_decision_confidence({"sensor": {"value": 0.9}, "evidence": {"value": 0.85}})
    assert multi["level"] == "high"
    assert multi["provenance"]["coverage_capped"] is False
    assert multi["provenance"]["coverage_ratio"] == 0.55


def test_field_state_projection_forwards_observed_at_for_stale_downgrade():
    import json

    from api.field_state_projection import _compose_agronomic

    old_date = (datetime.now(UTC) - timedelta(days=30)).date()
    ec_date = (datetime.now(UTC) - timedelta(days=12)).date()
    res = _compose_agronomic(
        field_id="f1",
        tenant_id="t1",
        ndvi_mean=0.65,
        soil_ec=1.2,
        ndvi_observed_at=old_date,
        soil_ec_observed_at=ec_date,
    )
    assert res is not None
    assert any(c.get("type") == "stale_observation" for c in res["contradictions"])
    assert res["confidence"] == "low"

    # Durable JSONB write/read round-trip preserves exact signal observation timestamps.
    persisted = json.loads(json.dumps(res))
    by_source = {row["source"]: row["observed_at"] for row in persisted["signal_observations"]}
    assert by_source["ndvi"].startswith(old_date.isoformat())
    assert by_source["soil_ec"].startswith(ec_date.isoformat())


@pytest.mark.asyncio
async def test_sync_router_reports_queue_full_operations_explicitly(monkeypatch):
    from api.routers import sync as sync_router
    from core.offline_first import OfflineQueue, OperationKind, PendingOperation, SyncStatus

    small_queue = OfflineQueue(max_per_tenant=1)
    small_queue.enqueue(
        PendingOperation(
            op_id="existing-1",
            tenant_id="t1",
            user_id="u1",
            kind=OperationKind.OBSERVATION_CREATE,
            payload={"field_id": "f1", "observable_id": "ndvi", "value": 0.5},
            created_at=datetime.now(UTC).isoformat(),
            status=SyncStatus.QUEUED,
        )
    )
    monkeypatch.setattr(sync_router, "_OFFLINE_QUEUE", small_queue)
    monkeypatch.setattr(sync_router.api_main, "_DB_POOL", None)

    user = sync_router.UserSchema(
        user_id="u1",
        tenant_id="t1",
        name_ar="مزارع",
        role=sync_router.api_main.UserRole.OWNER,
    )
    overflow_id = "11111111-1111-4111-8111-111111111111"
    req = sync_router.SyncBatchRequest(
        operations=[
            {
                "op_id": overflow_id,
                "kind": "observation_create",
                "payload": {"field_id": "f1", "observable_id": "ndvi", "value": 0.6},
            }
        ]
    )
    res = await sync_router.sync(req=req, user=user)
    assert res["failed"] == 1
    assert res["queue_full"] == 1
    assert res["queued"] == 1
    assert res["op_status"][overflow_id] == "queue_full"
    assert res["op_status"]["existing-1"] == "queued"
    assert "امتلاء" in res["reason_ar"]

    # Re-sending an op_id that is already QUEUED while the queue is full returns
    # its real batch status rather than a false queue_full rejection.
    existing_uuid = "22222222-2222-4222-8222-222222222222"
    small_queue.reset("t1")
    small_queue.enqueue(
        PendingOperation(
            op_id=existing_uuid,
            tenant_id="t1",
            user_id="u1",
            kind=OperationKind.OBSERVATION_CREATE,
            payload={"field_id": "f1", "observable_id": "ndvi", "value": 0.5},
            created_at=datetime.now(UTC).isoformat(),
            status=SyncStatus.QUEUED,
        )
    )
    resend_req = sync_router.SyncBatchRequest(
        operations=[
            {
                "op_id": existing_uuid,
                "kind": "observation_create",
                "payload": {"field_id": "f1", "observable_id": "ndvi", "value": 0.5},
            }
        ]
    )
    resend_res = await sync_router.sync(req=resend_req, user=user)
    assert resend_res["failed"] == 0
    assert resend_res["queue_full"] == 0
    assert resend_res["op_status"][existing_uuid] == "queued"

    # Draining the existing op (marking SYNCED) frees capacity for a new submission.
    small_queue.mark_status("t1", existing_uuid, SyncStatus.SYNCED)
    after_drain = await sync_router.sync(req=req, user=user)
    assert after_drain["failed"] == 0
    assert after_drain["queue_full"] == 0
    assert after_drain["op_status"][overflow_id] == "queued"


@pytest.mark.asyncio
async def test_sync_replay_of_synced_op_does_not_stall_full_queue(monkeypatch):
    from contextlib import asynccontextmanager

    from api import offline_pending_db, offline_sync_db
    from api.routers import sync as sync_router
    from core.offline_first import OfflineQueue, OperationKind, PendingOperation, SyncStatus

    synced_1 = "33333333-3333-4333-8333-333333333331"
    synced_2 = "33333333-3333-4333-8333-333333333332"
    new_op_id = "33333333-3333-4333-8333-333333333333"
    cold_replay_id = "33333333-3333-4333-8333-333333333334"

    q = OfflineQueue(max_per_tenant=2)
    for oid in (synced_1, synced_2):
        q.enqueue(
            PendingOperation(
                op_id=oid,
                tenant_id="t1",
                user_id="u1",
                kind=OperationKind.OBSERVATION_CREATE,
                payload={"field_id": "f1", "observable_id": "ndvi", "value": 0.5},
                created_at=datetime.now(UTC).isoformat(),
                status=SyncStatus.SYNCED,
            )
        )

    durable_states: dict[str, str] = {
        synced_1: "processed",
        synced_2: "processed",
        cold_replay_id: "processed",
    }

    class _FakeTx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    class _FakeConn:
        def transaction(self):
            return _FakeTx()

    @asynccontextmanager
    async def _fake_tenant_conn(_user):
        yield _FakeConn()

    async def _fake_enqueue(_conn, *, op, tenant_id):
        durable_states.setdefault(op.op_id, "pending")
        return True

    async def _fake_claim(_conn, *, op_id):
        if durable_states.get(op_id) == "pending":
            durable_states[op_id] = "processing"
            return True
        return False

    async def _fake_get_status(_conn, *, op_id):
        return durable_states.get(op_id)

    async def _fake_persist(_conn, *, op, tenant_id):
        return True

    async def _fake_mark_processed(_conn, *, op_id):
        durable_states[op_id] = "processed"
        return True

    monkeypatch.setattr(sync_router, "_OFFLINE_QUEUE", q)
    monkeypatch.setattr(sync_router.api_main, "_DB_POOL", object())
    monkeypatch.setattr(sync_router, "tenant_connection", _fake_tenant_conn)
    monkeypatch.setattr(offline_pending_db, "enqueue_pending", _fake_enqueue)
    monkeypatch.setattr(offline_pending_db, "claim_pending", _fake_claim)
    monkeypatch.setattr(offline_pending_db, "get_pending_status", _fake_get_status)
    monkeypatch.setattr(offline_pending_db, "mark_processed", _fake_mark_processed)
    monkeypatch.setattr(offline_sync_db, "persist_synced_operation", _fake_persist)

    user = sync_router.UserSchema(
        user_id="u1",
        tenant_id="t1",
        name_ar="مزارع",
        role=sync_router.api_main.UserRole.OWNER,
    )

    # 1) Re-sending the last already-synced op on a full queue resolves to "synced"
    #    without re-enqueuing it as QUEUED.
    replay_res = await sync_router.sync(
        req=sync_router.SyncBatchRequest(
            operations=[
                {
                    "op_id": synced_2,
                    "kind": "observation_create",
                    "payload": {"field_id": "f1", "observable_id": "ndvi", "value": 0.5},
                }
            ]
        ),
        user=user,
    )
    assert replay_res["op_status"][synced_2] == "synced"
    assert replay_res["queued"] == 0
    assert replay_res["queue_full"] == 0

    # 2) A subsequent 1-op request for a new op drains and syncs the new op cleanly.
    new_res = await sync_router.sync(
        req=sync_router.SyncBatchRequest(
            operations=[
                {
                    "op_id": new_op_id,
                    "kind": "observation_create",
                    "payload": {"field_id": "f1", "observable_id": "ndvi", "value": 0.7},
                }
            ]
        ),
        user=user,
    )
    assert new_res["synced"] == 1
    assert new_res["op_status"][new_op_id] == "synced"
    assert new_res["queued"] == 0

    # 3) Cold replay (unknown in memory, already "processed" in durable DB):
    #    dropped from active QUEUED state instead of stalling subsequent FIFO ops.
    cold_res = await sync_router.sync(
        req=sync_router.SyncBatchRequest(
            operations=[
                {
                    "op_id": cold_replay_id,
                    "kind": "observation_create",
                    "payload": {"field_id": "f1", "observable_id": "ndvi", "value": 0.4},
                }
            ]
        ),
        user=user,
    )
    assert cold_res["op_status"][cold_replay_id] == "synced"
    assert cold_res["queued"] == 0
    assert q.total_pending("t1") == 0


def test_compose_ai_agronomist_forwards_sahool_env():
    import yaml

    compose = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    env = compose["services"]["sahool-ai-agronomist"]["environment"]
    assert "SAHOOL_ENV" in env
    assert "${SAHOOL_ENV" in str(env["SAHOOL_ENV"])
    assert "SAHOOL_ALLOW_INMEMORY_AGENT_STORE" in env
    assert "${SAHOOL_ALLOW_INMEMORY_AGENT_STORE" in str(env["SAHOOL_ALLOW_INMEMORY_AGENT_STORE"])
