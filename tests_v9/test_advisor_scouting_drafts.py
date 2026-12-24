"""Exercise scoped scouting approvals through the advisor and field owner routes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from services.ai_agronomist import agent_stores, main, scouting_drafts
from shared.contracts.remote_sensing import scouting_draft
from shared.contracts.remote_sensing.scouting_draft import (
    DRAFT_APPROVAL_CLAIM_PATH,
    DRAFT_APPROVAL_REQUEST_PATH,
    DRAFT_REVIEWER_CHECK_PATH,
    DraftApprovalClaim,
    DraftApprovalRequest,
    DraftReviewerCheck,
    DraftScope,
    SignedDraftApproval,
    field_owner_headers,
    verify_draft_grant,
    verify_draft_service,
)
from tests_v9.advisor_receipt_support import owner_verifies, with_receipt
from tests_v9.conftest import make_token
from tests_v9.redis_txn_double import RedisTxnDouble

pytestmark = pytest.mark.unit


@pytest.fixture()
def draft_workflow(monkeypatch):
    tenant_id, foreign_tenant = uuid4(), uuid4()
    request = DraftApprovalRequest(
        approval_id=f"apr_{uuid4().hex}",
        requested_by="requester",
        scope=DraftScope(
            tenant_id=tenant_id,
            field_id="field-a",
            season_id="season-a",
            anomaly_ref="urn:sahool:anomaly:witness-a",
            anomaly_version=1,
            snapshot_digest="a" * 64,
            geometry_version=3,
        ),
    )
    # Real auth-signed tokens: the advisor verifies the approver's token itself (F180 B3), and
    # Auth (mocked below) still answers the draft's revocation-aware check for the same token.
    credentials = {
        user: (role, tenant, f"Bearer {make_token(user_id=user, role=role, tenant_id=str(tenant))}")
        for user, role, tenant in (
            ("requester", "owner", tenant_id),
            ("reviewer", "agronomist", tenant_id),
            ("other-reviewer", "agronomist", tenant_id),
            ("legacy/reviewer", "agronomist", tenant_id),
            ("viewer", "viewer", tenant_id),
            ("foreign-reviewer", "agronomist", foreign_tenant),
        )
    }

    def identity_headers(user):
        role, tenant, token = credentials[user]
        return {
            "X-Tenant-Id": str(tenant),
            "X-User-Id": user,
            "X-User-Role": role,
            "Authorization": token,
        }

    identity_calls = []
    field_owner = SimpleNamespace(app=None, checks=[])

    def verify_identity(call):
        assert call.method == "GET" and str(call.url) == "http://auth.test/v1/auth/verify"
        identity_calls.append(call.headers["X-Original-Method"])
        for user, (role, tenant, token) in credentials.items():
            if call.headers.get("Authorization") == token:
                return httpx.Response(
                    200,
                    json={"valid": True, "tenant_id": str(tenant), "user_id": user, "role": role},
                )
        return httpx.Response(401)

    def identity_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(verify_identity), **kwargs)

    async def verify_reviewer(call):
        assert call.method == "POST" and call.url.path == DRAFT_REVIEWER_CHECK_PATH
        body = DraftReviewerCheck.model_validate_json(call.content)
        verify_draft_service(
            call.url.path,
            str(body.tenant_id),
            body,
            call.headers["X-Scouting-Draft-Assertion"],
            call.headers["X-Request-Id"],
        )
        field_owner.checks.append(body)
        if field_owner.app is not None:
            transport = httpx.ASGITransport(app=field_owner.app)
            return await transport.handle_async_request(call)
        return httpx.Response(
            200,
            json={
                "eligible": True,
                "tenant_id": str(body.tenant_id),
                "field_id": body.field_id,
                "reviewer_id": body.reviewer_id,
            },
        )

    def field_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(verify_reviewer), **kwargs)

    monkeypatch.setattr(
        scouting_draft,
        "httpx",
        SimpleNamespace(AsyncClient=identity_client, HTTPError=httpx.HTTPError),
    )
    monkeypatch.setattr(
        scouting_drafts,
        "httpx",
        SimpleNamespace(AsyncClient=field_client, HTTPError=httpx.HTTPError),
    )
    monkeypatch.setenv("SCOUTING_DRAFTS_ENABLED", "1")
    monkeypatch.setenv("SCOUTING_DRAFT_AUTH_URL", "http://auth.test")
    monkeypatch.setenv("SCOUTING_DRAFT_FIELD_OWNER_URL", "http://fields.test")
    monkeypatch.setenv("SCOUTING_DRAFT_SIGNING_KEY", secrets.token_urlsafe(48))
    redis = RedisTxnDouble()
    store = agent_stores.RedisApprovalStore(redis, ttl_s=30)
    audit = agent_stores.InMemoryAuditStore()
    monkeypatch.setattr(main, "_APPROVAL_STORE", store)
    monkeypatch.setattr(main, "_AUDIT_STORE", audit)

    client = TestClient(main.app)

    def owner_post(path, body, headers=None):
        tenant = body.scope.tenant_id if isinstance(body, DraftApprovalRequest) else body.tenant_id
        if headers is None:
            headers = field_owner_headers(path, str(tenant), body)
        return client.post(path, headers=headers, json=body.model_dump(mode="json"))

    def review(endpoint, user="reviewer", headers=None):
        body = (
            {"approval_id": request.approval_id}
            if endpoint == "resume"
            else {"approval": {"id": request.approval_id}}
        )
        if headers is None:
            headers = identity_headers(user)
        return client.post(f"/v1/approvals/{endpoint}", headers=headers, json=body)

    def claim(user="reviewer"):
        return owner_post(
            DRAFT_APPROVAL_CLAIM_PATH,
            DraftApprovalClaim(
                tenant_id=tenant_id, approval_id=request.approval_id, reviewer_id=user
            ),
        )

    return SimpleNamespace(
        client=client,
        request=request,
        owner_post=owner_post,
        review=review,
        claim=claim,
        identity_headers=identity_headers,
        identity_calls=identity_calls,
        store=store,
        audit=audit,
        redis=redis,
        field_owner=field_owner,
    )


def test_scouting_draft_approval_binds_owner_scope_and_separate_reviewer(draft_workflow):
    lab = draft_workflow
    prepared = lab.owner_post(DRAFT_APPROVAL_REQUEST_PATH, lab.request)
    assert prepared.status_code == 200, prepared.text
    assert prepared.json() == {
        "approval_id": lab.request.approval_id,
        "status": "pending",
        "replayed": False,
    }
    replay = lab.owner_post(DRAFT_APPROVAL_REQUEST_PATH, lab.request)
    assert replay.status_code == 200 and replay.json() == prepared.json() | {"replayed": True}

    listed = lab.client.get("/v1/approvals/pending", headers=lab.identity_headers("reviewer"))
    assert listed.status_code == 200, listed.text
    (pending,) = listed.json()["pending"]
    assert pending["id"] == lab.request.approval_id
    assert pending["scouting_draft"] == lab.request.model_dump(mode="json")
    assert "scouting_draft_seal" not in pending
    foreign = lab.client.get(
        "/v1/approvals/pending", headers=lab.identity_headers("foreign-reviewer")
    )
    assert foreign.status_code == 200 and foreign.json()["pending"] == []

    assert lab.claim().status_code == 409
    assert lab.review("approve", "requester").status_code == 403
    assert lab.review("approve", "viewer").status_code == 403
    assert lab.review("approve", "foreign-reviewer").status_code == 404

    approved = lab.client.post(
        "/v1/approvals/approve",
        headers=lab.identity_headers("reviewer"),
        json={
            "approval": {
                "id": lab.request.approval_id,
                "scouting_draft": {"scope": {"field_id": "different-field"}},
                "scouting_draft_seal": "b" * 64,
            }
        },
    )
    assert approved.status_code == 200, approved.text
    decision = approved.json()
    assert decision["status"] == "approved" and decision["executes_tool"] is False
    assert decision["approval"]["scouting_draft"] == lab.request.model_dump(mode="json")
    assert "scouting_draft_seal" not in decision["approval"]
    assert "owner_request" not in decision["resume"]
    assert lab.claim().status_code == 409
    assert lab.review("resume", "other-reviewer").status_code == 403

    resumed = lab.review("resume")
    assert resumed.status_code == 200 and resumed.json()["status"] == "resumed", resumed.text
    descriptor = resumed.json()["resume"]
    assert descriptor["status"] == "scouting_draft_ready_for_owner_persistence"
    assert descriptor["draft_only"] is True
    assert descriptor["owner_request"] == {
        "method": "POST",
        "path": f"/api/v1/field-tasks/scouting-drafts/{lab.request.approval_id}/persist",
        "body": {"input_hash": descriptor["input_hash"]},
    }
    resumed_again = lab.review("resume")
    assert resumed_again.status_code == 200 and resumed_again.json() == resumed.json() | {
        "replayed": True
    }
    assert lab.claim("other-reviewer").status_code == 403
    first = lab.claim()
    assert first.status_code == 200, first.text
    grant = verify_draft_grant(SignedDraftApproval.model_validate(first.json()))
    assert grant.request == lab.request and grant.reviewed_by == "reviewer"
    assert grant.decided_at <= grant.resumed_at <= datetime.now(UTC)
    assert lab.claim().json() == first.json()
    assert {"GET", "POST"} <= set(lab.identity_calls)


def test_a_scouting_grant_is_not_signed_before_both_audits_are_persisted(
    draft_workflow, monkeypatch
):
    """The claim is the handoff of a draft: it repairs a missing audit or answers 503."""
    lab = draft_workflow
    tenant = str(lab.request.scope.tenant_id)
    down = set()

    def save(record):
        if record["outcome"] in down:
            raise RuntimeError("redis down")
        lab.audit.append(record)

    monkeypatch.setattr(main, "_save_agent_tool_audit", save)

    def outcomes():
        return [r["outcome"] for r in lab.audit.recent(tenant_id=tenant)]

    assert lab.owner_post(DRAFT_APPROVAL_REQUEST_PATH, lab.request).status_code == 200
    assert lab.review("approve").status_code == 200
    down.add("resumed_for_scouting_draft")
    assert lab.review("resume").status_code == 503
    assert lab.store.get(lab.request.approval_id)["status"] == "resumed"
    refused = lab.claim()
    assert refused.status_code == 503
    assert refused.json()["detail"] == "approval_resumed_audit_unavailable"
    assert outcomes() == ["pending_approval", "approved"]

    # An approve audit that is gone as well (never written, or the trail was lost).
    lab.audit = agent_stores.InMemoryAuditStore()
    down.add("approved")
    refused = lab.claim()
    assert refused.json()["detail"] == "approval_decided_audit_unavailable"
    assert refused.status_code == 503 and outcomes() == []

    down.clear()
    for _ in range(2):
        assert lab.claim().status_code == 200
        assert outcomes() == ["approved", "resumed_for_scouting_draft"]
    assert lab.review("resume").status_code == 200 and len(outcomes()) == 2


def test_invalid_scouting_owner_and_wrong_human_leave_request_pending(draft_workflow):
    lab = draft_workflow
    assert lab.owner_post(DRAFT_APPROVAL_REQUEST_PATH, lab.request, headers={}).status_code == 403
    assert lab.store.get(lab.request.approval_id) is None
    assert lab.owner_post(DRAFT_APPROVAL_REQUEST_PATH, lab.request).status_code == 200
    tenant = str(lab.request.scope.tenant_id)
    previous_audit = lab.audit.recent(tenant_id=tenant)
    assert previous_audit, "the owner's request is audited under its tenant"

    different_scope = lab.request.scope.model_copy(update={"anomaly_version": 2})
    different_request = lab.request.model_copy(update={"scope": different_scope})
    assert lab.owner_post(DRAFT_APPROVAL_REQUEST_PATH, different_request).status_code == 409
    headers = lab.identity_headers("reviewer")
    headers.pop("Authorization")
    assert lab.client.get("/v1/approvals/pending", headers=headers).status_code == 401
    assert lab.review("approve", headers=headers).status_code == 401
    headers["Authorization"] = lab.identity_headers("other-reviewer")["Authorization"]
    assert lab.review("approve", headers=headers).status_code == 403
    assert lab.store.get(lab.request.approval_id)["status"] == "pending"
    assert lab.audit.recent(tenant_id=tenant) == previous_audit


def test_denied_and_legacy_requests_cannot_issue_scouting_grants(draft_workflow, monkeypatch):
    lab = draft_workflow
    assert lab.owner_post(DRAFT_APPROVAL_REQUEST_PATH, lab.request).status_code == 200
    denied = lab.review("deny")
    assert denied.status_code == 200, denied.text
    assert denied.json()["status"] == "denied" and denied.json()["executes_tool"] is False
    assert lab.review("resume").status_code == 409
    assert lab.claim().status_code == 409

    legacy_id = f"apr_{uuid4().hex}"
    lab.store.create(
        with_receipt(
            {
                "id": legacy_id,
                "status": "pending",
                "tenant_id": str(lab.request.scope.tenant_id),
                "requested_by": lab.request.requested_by,
                "tool": "create_scouting_task",
                "input_hash": "b" * 64,
                "params": {"field_id": lab.request.scope.field_id},
            }
        )
    )
    owner_verifies(monkeypatch)
    headers = lab.identity_headers("reviewer")
    queues = lab.client.get("/v1/approvals/pending", headers=headers).json()["pending"]
    assert any(record["id"] == legacy_id for record in queues)
    approved = lab.client.post(
        "/v1/approvals/approve", headers=headers, json={"approval": {"id": legacy_id}}
    )
    assert approved.status_code == 200, approved.text
    resumed = lab.client.post(
        "/v1/approvals/resume", headers=headers, json={"approval_id": legacy_id}
    )
    assert resumed.status_code == 200, resumed.text
    claim = lab.owner_post(
        DRAFT_APPROVAL_CLAIM_PATH,
        DraftApprovalClaim(
            tenant_id=lab.request.scope.tenant_id, approval_id=legacy_id, reviewer_id="reviewer"
        ),
    )
    assert claim.status_code == 404, claim.text


@pytest.fixture()
def field_owner(draft_workflow, monkeypatch):
    lab = draft_workflow
    fm_path = Path(__file__).resolve().parents[1] / "services/field-management-service"
    monkeypatch.syspath_prepend(str(fm_path))
    import fm_scouting_drafts as owner

    app = FastAPI()
    app.include_router(owner.router)
    app.include_router(owner.reviewer_router)
    lab.field_owner.app = app
    gateway_token = secrets.token_urlsafe(24)
    monkeypatch.setenv("FIELD_TASKS_SERVICE_TOKEN", gateway_token)

    scope = lab.request.scope
    identities = scope.model_dump(
        mode="json", include={"tenant_id", "field_id", "season_id", "anomaly_ref"}
    )
    record = {
        **identities,
        "aggregate_version": 1,
        "status": "detected",
        "payload": identities.copy(),
    }
    state = SimpleNamespace(
        record=record,
        geometry_version=scope.geometry_version,
        season_id=scope.season_id,
        receipt=None,
        lookups=[],
        persistence_calls=[],
        grant_active=True,
        unavailable=False,
        receipt_write_entered=None,
        receipt_write_release=None,
        lock_waiting=None,
    )
    request_locks = {}
    request_locks_guard = Lock()

    class OwnerRequestScope:
        def __init__(self):
            self.held_locks = []

    async def lock_request(context, caller, approval_id):
        # Exercise the route's sequencing here. The SQL lock itself is exercised by live PG.
        assert isinstance(context, OwnerRequestScope)
        assert caller.tenant_id == str(scope.tenant_id)
        with request_locks_guard:
            lock = request_locks.setdefault((caller.tenant_id, approval_id), Lock())
        if not lock.acquire(blocking=False):
            if state.lock_waiting is not None:
                state.lock_waiting.set()
            if not await asyncio.to_thread(lock.acquire, timeout=5):
                raise TimeoutError("owner lock timeout")
        context.held_locks.append(lock)

    @asynccontextmanager
    async def connection(_caller):
        if state.unavailable:
            raise OSError("storage unavailable")
        storage = OwnerRequestScope()
        try:
            yield storage
        finally:
            for lock in reversed(storage.held_locks):
                lock.release()

    async def require_actor(context, caller, _field_id, permission):
        assert isinstance(context, OwnerRequestScope)
        if not caller.can(permission):
            raise HTTPException(403, "permission_denied")
        if caller.role != "owner" and not state.grant_active:
            raise HTTPException(403, "verification_farm_grant_required")
        return {"geometry_version": state.geometry_version}

    async def find_request_receipt(context, caller, approval_id):
        assert isinstance(context, OwnerRequestScope)
        row = state.receipt
        if (
            row is not None
            and row["approval_id"] == approval_id
            and str(row["tenant_id"]) == caller.tenant_id
            and row["requested_by"] == caller.user_id
        ):
            return {
                name: row[name]
                for name in ("input_hash", "field_id", "anomaly_ref", "anomaly_version")
            }
        return None

    async def find_receipt(context, caller, approval_id):
        assert isinstance(context, OwnerRequestScope)
        row = state.receipt
        if (
            row is not None
            and row["approval_id"] == approval_id
            and str(row["tenant_id"]) == caller.tenant_id
            and row["reviewed_by"] == caller.user_id
        ):
            return row
        return None

    async def persist_receipt(context, caller, grant):
        assert isinstance(context, OwnerRequestScope) and context.held_locks
        if state.receipt_write_entered is not None:
            state.receipt_write_entered.set()
            if not await asyncio.to_thread(state.receipt_write_release.wait, 5):
                raise TimeoutError("receipt write was not released")
        state.persistence_calls.append((caller, grant))
        state.receipt = {
            **grant.request.scope.model_dump(),
            "approval_id": grant.request.approval_id,
            "requested_by": grant.request.requested_by,
            "reviewed_by": grant.reviewed_by,
            "input_hash": grant.input_hash,
            "draft_id": uuid4(),
            "created_at": datetime.now(UTC),
        }
        return state.receipt, False

    async def active_season(field, bearer):
        state.lookups.append(("season", field, bearer))
        return state.season_id

    async def anomaly_context(_client, tenant, ref):
        state.lookups.append(("anomaly", tenant, ref))
        return {
            "schema_version": "sahool.verification-context/v1",
            "persisted": True,
            "anomaly": state.record,
            "snapshot_digest": owner.verification_digest(state.record),
        }

    async def post_advisor(path, tenant, body):
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://advisor.test"
        ) as advisor:
            response = await advisor.post(
                path,
                headers=field_owner_headers(path, tenant, body),
                json=body.model_dump(mode="json"),
            )
        if response.status_code in {403, 404, 409}:
            raise owner._advisor_refusal(path, response)
        response.raise_for_status()
        return response.json()

    monkeypatch.setattr(owner, "caller_connection", connection)
    monkeypatch.setattr(owner, "_lock_draft_request", lock_request)
    monkeypatch.setattr(owner, "require_actor", require_actor)
    monkeypatch.setattr(owner, "_find_request_receipt", find_request_receipt)
    monkeypatch.setattr(owner, "_find_receipt", find_receipt)
    monkeypatch.setattr(owner, "_persist_receipt", persist_receipt)
    monkeypatch.setattr(owner, "_platform_active_season", active_season)
    monkeypatch.setattr(owner.VegetationVerificationClient, "context", anomaly_context)
    monkeypatch.setattr(owner, "_advisor_post", post_advisor)

    def owner_headers(user):
        return lab.identity_headers(user) | {"X-Field-Tasks-Token": gateway_token}

    endpoint = "/internal/field-tasks/scouting-drafts"
    client = TestClient(app)
    body = {"field_id": scope.field_id, "anomaly_ref": scope.anomaly_ref, "anomaly_version": 1}

    def prepare(key=None, user="requester", payload=None):
        return client.post(
            f"{endpoint}/requests",
            json=body if payload is None else payload,
            headers=owner_headers(user) | {"Idempotency-Key": key or str(uuid4())},
        )

    def persist(approval_id, input_hash, user="reviewer"):
        return client.post(
            f"{endpoint}/{approval_id}/persist",
            headers=owner_headers(user),
            json={"input_hash": input_hash},
        )

    return SimpleNamespace(lab=lab, state=state, prepare=prepare, persist=persist)


def _approve_and_resume(field_owner, approval_id):
    advisor = field_owner.lab.client
    headers = field_owner.lab.identity_headers("reviewer")
    approved = advisor.post(
        "/v1/approvals/approve", headers=headers, json={"approval": {"id": approval_id}}
    )
    assert approved.status_code == 200, approved.text
    resumed = advisor.post(
        "/v1/approvals/resume", headers=headers, json={"approval_id": approval_id}
    )
    assert resumed.status_code == 200, resumed.text
    return resumed.json()["resume"]["owner_request"]["body"]["input_hash"]


def test_field_owner_replays_its_receipt_without_repeating_persistence(field_owner):
    owner = field_owner
    replay_key = str(uuid4())
    prepared = owner.prepare(key=replay_key)
    assert prepared.status_code == 200, prepared.text
    approval_id = prepared.json()["approval_id"]
    input_hash = owner.lab.store.get(approval_id)["input_hash"]
    assert owner.prepare(key=replay_key).json() == prepared.json() | {"replayed": True}
    assert owner.persist(approval_id, input_hash).status_code == 409
    assert owner.state.receipt is None
    assert _approve_and_resume(owner, approval_id) == input_hash
    assert owner.state.receipt is None
    assert owner.persist(approval_id, input_hash, "other-reviewer").status_code == 403

    owner.state.grant_active = False
    denied = owner.persist(approval_id, input_hash)
    assert (
        denied.status_code == 403 and denied.json()["detail"] == "verification_farm_grant_required"
    )
    assert owner.state.receipt is None
    owner.state.grant_active = True

    first = owner.persist(approval_id, input_hash)
    assert first.status_code == 201, first.text
    receipt = first.json()
    assert receipt["status"] == "draft" and receipt["persisted"] and not receipt["replayed"]
    assert receipt["scope"]["anomaly_version"] == 1
    assert receipt["requested_by"] == "requester" and receipt["reviewed_by"] == "reviewer"
    assert {call[0] for call in owner.state.lookups} == {"season", "anomaly"}
    owner.lab.redis.tick(31)
    assert owner.lab.store.get(approval_id) is None
    mismatch = owner.persist(approval_id, "d" * 64)
    assert mismatch.status_code == 409
    assert mismatch.json()["detail"] == "scouting_draft_input_hash_mismatch"
    replay = owner.persist(approval_id, input_hash)
    assert replay.status_code == 200 and replay.json() == receipt | {"replayed": True}
    ((caller, grant),) = owner.state.persistence_calls
    assert caller.user_id == grant.reviewed_by == "reviewer"
    assert grant.input_hash == input_hash


def test_field_owner_rejects_mismatched_and_stale_owner_scope(field_owner):
    owner = field_owner
    assert owner.prepare(user="viewer").status_code == 403
    mismatched = owner.prepare(
        payload={
            "field_id": "another-field",
            "anomaly_ref": owner.lab.request.scope.anomaly_ref,
            "anomaly_version": 1,
        }
    )
    assert (
        mismatched.status_code == 409
        and mismatched.json()["detail"] == "scouting_draft_anomaly_scope_mismatch"
    )
    assert owner.prepare(key="short").status_code == 422

    key = str(uuid4())
    prepared = owner.prepare(key=key)
    assert prepared.status_code == 200, prepared.text
    approval_id = prepared.json()["approval_id"]
    input_hash = _approve_and_resume(owner, approval_id)
    owner.state.record["aggregate_version"] = 2
    older = owner.prepare(key=key)
    assert (
        older.status_code == 409
        and older.json()["detail"] == "scouting_draft_anomaly_version_changed"
    )
    payload = {
        "field_id": owner.lab.request.scope.field_id,
        "anomaly_ref": owner.lab.request.scope.anomaly_ref,
        "anomaly_version": 2,
    }
    reused = owner.prepare(key=key, payload=payload)
    assert (
        reused.status_code == 409
        and reused.json()["detail"] == "idempotency_key_reused_with_different_request"
    )
    newer_key = str(uuid4())
    newer = owner.prepare(key=newer_key, payload=payload)
    assert newer.status_code == 200 and newer.json()["approval_id"] != approval_id
    assert owner.prepare(key=newer_key, payload=payload).json() == newer.json() | {"replayed": True}
    stale = owner.persist(approval_id, input_hash)
    assert stale.status_code == 409 and stale.json()["detail"] == "scouting_draft_scope_changed"
    assert owner.state.receipt is None


def test_reused_key_with_another_body_keeps_one_approval_and_one_receipt(field_owner):
    owner = field_owner
    scope = owner.lab.request.scope
    key = str(uuid4())

    def approvals():
        return {name for name in owner.lab.redis.kv if name.startswith("sahool:agent:approval:")}

    def other_body():
        # The same key with another body: the anomaly moved to version 2.
        owner.state.record["aggregate_version"] = 2
        try:
            return owner.prepare(
                key=key,
                payload={
                    "field_id": scope.field_id,
                    "anomaly_ref": scope.anomaly_ref,
                    "anomaly_version": 2,
                },
            )
        finally:
            owner.state.record["aggregate_version"] = 1

    existing = approvals()
    prepared = owner.prepare(key=key)
    assert prepared.status_code == 200, prepared.text
    approval_id = prepared.json()["approval_id"]
    assert approvals() - existing == {f"sahool:agent:approval:{approval_id}"}
    stored = owner.lab.store.get(approval_id)

    refused = other_body()
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == "idempotency_key_reused_with_different_request"
    # Still one approval, and the stored one is untouched.
    assert approvals() - existing == {f"sahool:agent:approval:{approval_id}"}
    assert owner.lab.store.get(approval_id) == stored
    assert owner.prepare(key=key).json() == prepared.json() | {"replayed": True}

    input_hash = _approve_and_resume(owner, approval_id)
    first = owner.persist(approval_id, input_hash)
    assert first.status_code == 201, first.text
    receipt = first.json()
    assert receipt["approval_id"] == approval_id and receipt["scope"]["anomaly_version"] == 1

    # After the draft is stored, the reused key is still refused and adds nothing.
    assert other_body().status_code == 409
    assert approvals() - existing == {f"sahool:agent:approval:{approval_id}"}
    replay = owner.persist(approval_id, input_hash)
    assert replay.status_code == 200 and replay.json() == receipt | {"replayed": True}
    assert len(owner.state.persistence_calls) == 1

    owner.lab.redis.tick(31)
    assert approvals() == existing
    assert owner.prepare(key=key).json() == {
        "approval_id": approval_id,
        "status": "resumed",
        "replayed": True,
    }
    expired_reuse = other_body()
    assert expired_reuse.status_code == 409, expired_reuse.text
    assert expired_reuse.json()["detail"] == "idempotency_key_reused_with_different_request"
    assert approvals() == existing
    assert len(owner.state.persistence_calls) == 1


def test_legacy_owner_request_replays_its_original_approval_and_receipt(field_owner):
    owner = field_owner
    from fm_scouting_drafts import verification_digest

    key = str(uuid4())
    scope = owner.lab.request.scope.model_copy(
        update={"snapshot_digest": verification_digest(owner.state.record)}
    )
    legacy_binding = json.dumps(
        [
            "scouting-draft:approval-id:v2",
            str(scope.tenant_id),
            "requester",
            key,
            scouting_draft.draft_digest(scope),
        ],
        separators=(",", ":"),
    )
    legacy_id = "apr_" + hashlib.sha256(legacy_binding.encode()).hexdigest()[:32]
    original = DraftApprovalRequest(approval_id=legacy_id, requested_by="requester", scope=scope)
    accepted = owner.lab.owner_post(DRAFT_APPROVAL_REQUEST_PATH, original)
    assert accepted.status_code == 200, accepted.text
    approval_keys = {
        name for name in owner.lab.redis.kv if name.startswith("sahool:agent:approval:")
    }

    prepared = owner.prepare(key=key)
    assert prepared.status_code == 200, prepared.text
    assert prepared.json() == {"approval_id": legacy_id, "status": "pending", "replayed": True}
    assert {
        name for name in owner.lab.redis.kv if name.startswith("sahool:agent:approval:")
    } == approval_keys

    input_hash = _approve_and_resume(owner, legacy_id)
    persisted = owner.persist(legacy_id, input_hash)
    assert persisted.status_code == 201, persisted.text
    assert persisted.json()["approval_id"] == legacy_id
    owner.lab.redis.tick(31)
    replay = owner.prepare(key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json() == {"approval_id": legacy_id, "status": "resumed", "replayed": True}
    assert not any(name.startswith("sahool:agent:approval:") for name in owner.lab.redis.kv)
    assert len(owner.state.persistence_calls) == 1


def test_prepare_waits_for_receipt_commit_when_approval_expires(field_owner):
    owner = field_owner
    key = str(uuid4())
    initial = owner.prepare(key=key)
    assert initial.status_code == 200, initial.text
    approval_id = initial.json()["approval_id"]
    input_hash = _approve_and_resume(owner, approval_id)
    owner.state.receipt_write_entered = Event()
    owner.state.receipt_write_release = Event()
    owner.state.lock_waiting = Event()
    with ThreadPoolExecutor(max_workers=2) as jobs:
        save = jobs.submit(owner.persist, approval_id, input_hash)
        try:
            assert owner.state.receipt_write_entered.wait(5)
            owner.lab.redis.tick(31)
            assert owner.lab.store.get(approval_id) is None
            retry = jobs.submit(owner.prepare, key=key)
            assert owner.state.lock_waiting.wait(5)
            assert not retry.done()
        finally:
            owner.state.receipt_write_release.set()
        assert save.result(timeout=5).status_code == 201
        replay = retry.result(timeout=5)
    assert replay.status_code == 200, replay.text
    assert replay.json() == {"approval_id": approval_id, "status": "resumed", "replayed": True}
    assert owner.lab.store.get(approval_id) is None
    assert len(owner.state.persistence_calls) == 1


@pytest.mark.parametrize("drift", ["snapshot", "geometry", "season"])
def test_pending_key_reports_owner_scope_change(field_owner, drift):
    owner = field_owner
    key = str(uuid4())

    def approvals():
        return {name for name in owner.lab.redis.kv if name.startswith("sahool:agent:approval:")}

    existing = approvals()
    prepared = owner.prepare(key=key)
    assert prepared.status_code == 200, prepared.text
    approval_id = prepared.json()["approval_id"]
    stored = owner.lab.store.get(approval_id)
    original_record = owner.state.record
    original_geometry = owner.state.geometry_version
    original_season = owner.state.season_id

    # The submitted body is the same. Only context obtained from its owners moves.
    if drift == "snapshot":
        owner.state.record = original_record | {"status": "triaged"}
    elif drift == "geometry":
        owner.state.geometry_version = (original_geometry or 0) + 1
    else:
        owner.state.season_id = "new-season"
        season = {"season_id": owner.state.season_id}
        owner.state.record = (
            original_record | season | {"payload": original_record["payload"] | season}
        )

    moved = owner.prepare(key=key)
    assert moved.status_code == 409, moved.text
    assert moved.json()["detail"] == "scouting_draft_scope_changed"
    assert approvals() - existing == {f"sahool:agent:approval:{approval_id}"}
    assert owner.lab.store.get(approval_id) == stored
    assert owner.state.receipt is None and not owner.state.persistence_calls

    fresh = owner.prepare()
    assert fresh.status_code == 200 and fresh.json()["approval_id"] != approval_id
    owner.state.record = original_record
    owner.state.geometry_version = original_geometry
    owner.state.season_id = original_season
    assert owner.prepare(key=key).json() == prepared.json() | {"replayed": True}


@pytest.mark.parametrize(
    ("path", "payload", "detail"),
    [
        (
            DRAFT_APPROVAL_REQUEST_PATH,
            b"unavailable",
            "idempotency_key_reused_with_different_request",
        ),
        (
            DRAFT_APPROVAL_REQUEST_PATH,
            b'{"detail":"private owner context"}',
            "idempotency_key_reused_with_different_request",
        ),
        (
            DRAFT_APPROVAL_CLAIM_PATH,
            b'{"detail":"scouting_draft_scope_changed"}',
            "scouting_draft_approval_refused",
        ),
    ],
)
def test_field_owner_filters_advisor_refusal_details(field_owner, path, payload, detail):
    import fm_scouting_drafts as owner_module

    refusal = owner_module._advisor_refusal(path, httpx.Response(409, content=payload))
    assert refusal.status_code == 409 and refusal.detail == detail


def _stored_draft(owner, key, user="requester"):
    """Request, approve, resume and store one draft; return its approval id and receipt."""
    prepared = owner.prepare(key=key, user=user)
    assert prepared.status_code == 200, prepared.text
    approval_id = prepared.json()["approval_id"]
    stored = owner.persist(approval_id, _approve_and_resume(owner, approval_id))
    assert stored.status_code == 201, stored.text
    return approval_id, stored.json()


def test_a_stored_draft_answers_its_key_after_the_approval_expired(field_owner, monkeypatch):
    import fm_scouting_drafts as owner_module

    owner = field_owner
    scope = owner.lab.request.scope
    key = str(uuid4())
    approval_id, receipt = _stored_draft(owner, key)

    # The approval expires in Redis; the owner's receipt does not.
    owner.lab.redis.tick(31)
    assert owner.lab.store.get(approval_id) is None
    approvals = [name for name in owner.lab.redis.kv if name.startswith("sahool:agent:approval:")]
    lookups = list(owner.state.lookups)

    replay = owner.prepare(key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json() == {"approval_id": approval_id, "status": "resumed", "replayed": True}
    # Answered from the receipt: no new approval, and no owner lookup was repeated.
    assert [
        name for name in owner.lab.redis.kv if name.startswith("sahool:agent:approval:")
    ] == approvals
    assert owner.lab.store.get(approval_id) is None
    assert owner.state.lookups == lookups

    # Upstream state has moved on and the owner services may be unavailable.
    owner.state.record["aggregate_version"] = 2
    owner.state.record["status"] = "verification_requested"

    async def unexpected_scope_read(*args, **kwargs):
        pytest.fail("a stored draft must not re-read its past season or anomaly")

    monkeypatch.setattr(owner_module, "_platform_active_season", unexpected_scope_read)
    monkeypatch.setattr(owner_module.VegetationVerificationClient, "context", unexpected_scope_read)
    assert owner.prepare(key=key).json()["status"] == "resumed"

    other_body = owner.prepare(
        key=key,
        payload={
            "field_id": scope.field_id,
            "anomaly_ref": scope.anomaly_ref,
            "anomaly_version": 2,
        },
    )
    assert other_body.status_code == 409
    assert other_body.json()["detail"] == "idempotency_key_reused_with_different_request"
    assert owner.lab.store.get(approval_id) is None
    assert len(owner.state.persistence_calls) == 1
    again = owner.persist(approval_id, owner.state.receipt["input_hash"])
    assert again.status_code == 200 and again.json() == receipt | {"replayed": True}


@pytest.fixture(
    params=["memory", pytest.param("redis_real", marks=pytest.mark.integration)],
)
def expiring_approvals(request, field_owner, monkeypatch, tmp_path):
    """The draft routes with a call that lets their approval expire: (owner, expire)."""
    lab = field_owner.lab
    if request.param == "memory":  # the audit in memory, the approvals in the double
        yield field_owner, lambda _approval_id: lab.redis.tick(31)
        return
    from tests_v9.test_agent_audit_tenant_partition_evd03 import _redis_server

    with _redis_server(tmp_path) as client:
        lab.store = agent_stores.RedisApprovalStore(client, ttl_s=30)
        lab.audit = agent_stores.RedisAuditStore(client)
        monkeypatch.setattr(main, "_APPROVAL_STORE", lab.store)
        monkeypatch.setattr(main, "_AUDIT_STORE", lab.audit)
        yield field_owner, lambda aid: client.delete(agent_stores._APPROVAL_KEY + aid)


@pytest.mark.parametrize("steps", [["approve"], ["deny"], ["approve", "resume"]], ids="-".join)
def test_a_reused_key_after_expiry_audits_the_second_decision_too(expiring_approvals, steps):
    """The same Idempotency-Key names the same approval id again. The second decision, on a newer
    anomaly, was taken for a retry of the first: the draft was handed off with no audit."""
    owner, expire = expiring_approvals
    lab, scope, key = owner.lab, owner.lab.request.scope, str(uuid4())
    outcome = {"approve": "approved", "deny": "denied", "resume": "resumed_for_scouting_draft"}

    def decide(version, reviewer, todo):
        owner.state.record["aggregate_version"] = version
        body = {"field_id": scope.field_id, "anomaly_ref": scope.anomaly_ref}
        prepared = owner.prepare(key=key, payload=body | {"anomaly_version": version})
        assert prepared.status_code == 200, prepared.text
        approval_id = prepared.json()["approval_id"]
        for step in todo:
            sent = {"approval": {"id": approval_id}, "approval_id": approval_id}
            for _ in range(2):  # and one true retry
                answer = lab.client.post(
                    f"/v1/approvals/{step}", headers=lab.identity_headers(reviewer), json=sent
                )
                assert answer.status_code == 200, answer.text
        return approval_id, lab.store.get(approval_id)["input_hash"]

    def audited():
        records = lab.audit.recent(tenant_id=str(scope.tenant_id))
        return [
            (r["outcome"], r["user_id"], r["input_hash"])
            for r in records
            if r["outcome"] != "pending_approval"
        ]

    approval_id, first_hash = decide(1, "reviewer", steps)
    expected = [(outcome[step], "reviewer", first_hash) for step in steps]
    assert audited() == expected
    expire(approval_id)
    assert lab.store.get(approval_id) is None

    second = steps if steps == ["deny"] else ["approve", "resume"]
    again, second_hash = decide(2, "other-reviewer", second)
    assert again == approval_id and second_hash != first_hash
    if second != ["deny"]:
        stored = owner.persist(approval_id, second_hash, user="other-reviewer")
        assert stored.status_code == 201, stored.text
    assert audited() == expected + [
        (outcome[step], "other-reviewer", second_hash) for step in second
    ]


def test_a_stored_draft_is_replayed_only_to_its_requester_with_field_access(field_owner):
    owner = field_owner
    key = str(uuid4())
    # Here the requester is an agronomist, so the farm grant decides its field access.
    approval_id, _ = _stored_draft(owner, key, user="other-reviewer")
    owner.lab.redis.tick(31)

    # The same key from another user names another approval, so it finds no receipt and
    # goes through the normal request path.
    other = owner.prepare(key=key)
    assert other.status_code == 200, other.text
    assert other.json()["approval_id"] != approval_id and other.json()["replayed"] is False

    owner.state.grant_active = False
    denied = owner.prepare(key=key, user="other-reviewer")
    assert denied.status_code == 403
    assert denied.json()["detail"] == "verification_farm_grant_required"
    owner.state.grant_active = True
    assert owner.prepare(key=key, user="other-reviewer").json() == {
        "approval_id": approval_id,
        "status": "resumed",
        "replayed": True,
    }

    # A reviewer may read the canonical receipt, but the requester projection is scoped separately.
    import fm_scouting_drafts as owner_module
    from fm_gateway import Caller

    scope = owner.lab.request.scope
    body = owner_module.ScoutingDraftRequest(
        field_id=scope.field_id, anomaly_ref=scope.anomaly_ref, anomaly_version=1
    )
    reviewer = Caller(str(scope.tenant_id), "reviewer", "agronomist")

    async def reviewer_view():
        async with owner_module._draft_connection(reviewer) as conn:
            assert await owner_module._find_receipt(conn, reviewer, approval_id) is not None
            assert await owner_module._stored_draft(conn, reviewer, approval_id, body) is None

    asyncio.run(reviewer_view())


def test_v305_and_v306_keep_separate_reviewer_and_requester_read_policies():
    migrations = Path(__file__).resolve().parents[1] / "migrations"
    v305 = (migrations / "v305_advisor_scouting_drafts.sql").read_text(encoding="utf-8")
    v306 = (migrations / "v306_scouting_draft_replay_receipts.sql").read_text(encoding="utf-8")
    user = "NULLIF(current_setting('app.current_user_id', true), '')"
    assert (
        "CREATE POLICY scouting_draft_actor_read ON scouting_task_drafts AS RESTRICTIVE FOR SELECT "
        f"USING (reviewed_by = {user})"
    ) in " ".join(v305.split())
    assert (
        "CREATE POLICY scouting_draft_replay_requester ON scouting_draft_replay_receipts "
        f"AS RESTRICTIVE FOR SELECT USING (requested_by = {user})"
    ) in " ".join(v306.split())


def test_one_key_names_one_approval_whatever_the_scope(field_owner):
    import fm_scouting_drafts as owner_module

    caller = SimpleNamespace(tenant_id="tenant-1", user_id="requester")
    first = owner_module._approval_id(caller, "key-0000000000000001")
    assert first == owner_module._approval_id(caller, "key-0000000000000001")
    assert first != owner_module._approval_id(caller, "key-0000000000000002")
    other_user = SimpleNamespace(tenant_id="tenant-1", user_id="another")
    other_tenant = SimpleNamespace(tenant_id="tenant-2", user_id="requester")
    assert first != owner_module._approval_id(other_user, "key-0000000000000001")
    assert first != owner_module._approval_id(other_tenant, "key-0000000000000001")


def test_authenticated_malformed_reviewer_is_rejected_before_claiming(field_owner, monkeypatch):
    import fm_scouting_drafts as owner_module

    async def unexpected_claim(*args, **kwargs):
        pytest.fail("a malformed reviewer must not claim an advisor approval")

    monkeypatch.setattr(owner_module, "_advisor_post", unexpected_claim)
    field_owner.state.unavailable = True
    response = field_owner.persist(field_owner.lab.request.approval_id, "a" * 64, "legacy/reviewer")
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "scouting_draft_invalid_reviewer"
    assert field_owner.lab.identity_calls == ["POST"]
    assert field_owner.state.receipt is None and not field_owner.state.persistence_calls


def test_field_owner_distinguishes_unavailable_storage_from_unknown_approval(field_owner):
    owner = field_owner
    approval_id = f"apr_{uuid4().hex}"
    assert owner.persist(approval_id, "a" * 64).status_code == 404
    owner.state.unavailable = True
    unavailable = owner.persist(approval_id, "a" * 64)
    assert unavailable.status_code == 503
    assert unavailable.json()["detail"] == "scouting_draft_storage_unavailable"
    assert owner.state.receipt is None


def test_advisor_checks_current_field_grant_before_listing_and_reviewing_drafts(field_owner):
    owner = field_owner
    lab = owner.lab
    prepared = [owner.prepare(), owner.prepare()]
    assert all(response.status_code == 200 for response in prepared)
    ids = {response.json()["approval_id"] for response in prepared}
    target = next(iter(ids))

    def pending(user):
        return lab.client.get("/v1/approvals/pending", headers=lab.identity_headers(user))

    def review(endpoint):
        payload = {"approval_id": target} if endpoint == "resume" else {"approval": {"id": target}}
        return lab.client.post(
            f"/v1/approvals/{endpoint}", headers=lab.identity_headers("reviewer"), json=payload
        )

    reads = lab.field_owner.checks
    ready = pending("reviewer")
    assert ready.status_code == 200 and {row["id"] for row in ready.json()["pending"]} == ids
    assert len(reads) == 1 and reads[0].field_id == lab.request.scope.field_id

    owner.state.grant_active = False
    hidden = pending("reviewer")
    assert hidden.status_code == 200 and hidden.json()["pending"] == []
    requester_view = pending("requester")
    assert (
        requester_view.status_code == 200
        and {row["id"] for row in requester_view.json()["pending"]} == ids
    )
    assert review("approve").status_code == 403
    assert review("deny").status_code == 403
    assert lab.store.get(target)["status"] == "pending"

    owner.state.grant_active = True
    owner.state.unavailable = True
    assert pending("reviewer").status_code == 503
    owner.state.unavailable = False
    assert review("approve").status_code == 200
    owner.state.grant_active = False
    assert review("resume").status_code == 403
    assert lab.store.get(target)["status"] == "approved"


def test_scoped_intake_refuses_a_process_local_approval_store(draft_workflow, monkeypatch):
    store = agent_stores.InMemoryApprovalStore()
    monkeypatch.setattr(main, "_APPROVAL_STORE", store)
    result = draft_workflow.owner_post(DRAFT_APPROVAL_REQUEST_PATH, draft_workflow.request)
    assert (
        result.status_code == 503
        and result.json()["detail"] == "scouting_draft_approval_store_unavailable"
    )
    assert store.list_pending() == []
