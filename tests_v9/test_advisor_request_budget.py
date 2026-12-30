"""Exercise advisory deadlines at the dependency, provider and event owner boundaries."""

from __future__ import annotations

import asyncio
import json
from threading import Event

import httpx
import pytest
from fastapi import HTTPException

from services.ai_agronomist import advisor_request, main, tool_loop
from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist.advisor_metrics import AdvisorMetrics
from services.ai_agronomist.advisor_request import AdvisorQuery
from services.ai_agronomist.agent_stores import (
    AdvisorReplayCapacityFull,
    AdvisorReservationLost,
    ApprovalWriteUnconfirmedError,
)
from services.ai_agronomist.approval_receipts import HeldApprovals

pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-000000000001"
FIELD = "budget-field-1"
_SAVED_EVENT = {
    "persisted": True,
    "entity_id": FIELD,
    "receipt_id": "3c5aab34-9478-492c-841c-fe4a4072e9dd",
    "event_type": "ai.suggestion.generated",
}


@pytest.fixture
def set_transport(monkeypatch):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(runtime, "AGENT_TOKEN", "budget-fixture-token")
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", "k" * 32)
    monkeypatch.setenv("SAHOOL_ADVISOR_ENGINE_PROPOSALS", "0")
    monkeypatch.setattr(runtime, "_ADVISOR_REQUEST_TIMEOUT_SECONDS", 6.0, raising=False)
    monkeypatch.setattr(runtime, "_EXTENDED_AUDIT_TIMEOUT_SECONDS", 0.3, raising=False)

    def install(handler):
        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw)
        )

    return install


@pytest.fixture
def short_budget(monkeypatch, set_transport):
    """For a dependency that hangs. Elsewhere a slow runner must not use up the budget."""
    monkeypatch.setattr(runtime, "_ADVISOR_REQUEST_TIMEOUT_SECONDS", 1.2)


_FIELD_STATE = {
    "projection_mode": "read_only",
    "canonical_field_state": {"schema_version": "canonical_field_state.v1", "field_id": FIELD},
    "ai_context_pack": {
        "field_id": FIELD,
        "tenant_id": TENANT,
        "ai_policy_envelope": {
            "contract": "sahool.ai_policy_envelope",
            "contract_version": 2,
            "version": "v52",
            "tenant_id": TENANT,
            "policy_mode": "local_only",
            "allowed_tools": [],
            "external_llm_allowed": False,
            "external_tts_allowed": False,
            "ai_generation_allowed": True,
        },
    },
}


async def _query(**options):
    return await runtime.build_evidence_response(
        AdvisorQuery(question="ما قياسات الحقل؟", field_id=FIELD),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        save_agent_tool_audit=lambda _: None,
        save_pending_approval=lambda _: None,
        **options,
    )


@pytest.mark.usefixtures("short_budget")
async def test_canonical_read_is_cancelled_before_dispatching_other_hops(set_transport):
    paths = []

    async def handler(request):
        paths.append(request.url.path)
        await asyncio.Future()

    set_transport(handler)
    with pytest.raises(HTTPException) as failure:
        await asyncio.wait_for(_query(), timeout=2.5)
    assert failure.value.status_code == 502
    assert failure.value.detail["dependency"] == "canonical-field-state"
    assert paths == [f"/internal/fields/{FIELD}/state"]


@pytest.mark.parametrize("mismatch", [{"entity_id": "owner-1"}, {"tenant_id": "other"}])
async def test_foreign_owner_receipt_is_not_an_audit_success(set_transport, mismatch):
    def handler(request):
        if request.url.path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(200, json=_FIELD_STATE)
        if request.url.path == "/internal/events/ai-advice":
            return httpx.Response(200, json={**_SAVED_EVENT, **mismatch})
        return httpx.Response(200, json={"annotations": [], "edges": []})

    set_transport(handler)
    result = await _query()
    event = result["audit_event"]
    assert event["status"] == "unconfirmed" and event["persisted"] is False
    assert event["reason"] == "owner_receipt_scope_mismatch"
    assert "receipt_id" not in event and not result["pending_approvals"]


async def test_keyed_request_marks_its_effects_before_the_platform_advice_event(set_transport):
    steps = []

    async def handler(request):
        path = request.url.path
        steps.append(path)
        if path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(200, json=_FIELD_STATE)
        if path == "/internal/events/ai-advice":
            return httpx.Response(200, json=_SAVED_EVENT)
        return httpx.Response(200, json={"annotations": [], "edges": []})

    set_transport(handler)
    answer = await asyncio.wait_for(
        _query(before_owner_write=lambda: steps.append("effects-phase")), timeout=5
    )
    assert answer["audit_event"]["status"] == "recorded"
    assert steps.count("effects-phase") == steps.count("/internal/events/ai-advice") == 1
    assert steps[-2:] == ["effects-phase", "/internal/events/ai-advice"]


@pytest.mark.parametrize("audit_available", [True, False])
async def test_chat_reports_failed_tool_audit_separate_from_advice_receipt(
    monkeypatch, set_transport, audit_available
):
    seen = []
    source = _FIELD_STATE["ai_context_pack"]
    state = {
        **_FIELD_STATE,
        "ai_context_pack": {
            **source,
            "ai_policy_envelope": {
                **source["ai_policy_envelope"],
                "allowed_tools": ["get_field_state"],
            },
        },
    }

    async def handler(request):
        if request.url.path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(200, json=state)
        if request.url.path == "/internal/events/ai-advice":
            return httpx.Response(200, json=_SAVED_EVENT)
        return httpx.Response(200, json={"annotations": [], "edges": []})

    def save_audit(record):
        if not audit_available:
            raise RuntimeError("tool audit store unavailable")
        seen.append(record)

    monkeypatch.setattr(main, "_save_agent_tool_audit", save_audit)
    monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
    set_transport(handler)
    result = await main._build_evidence_response(
        AdvisorQuery(
            question="ما قياسات الحقل؟",
            field_id=FIELD,
            tool_calls=[{"tool": "get_field_state", "params": {"field_id": FIELD}}],
        ),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        x_user_id="farmer-1",
    )

    assert result["audit_event"]["status"] == "recorded"
    assert result["tool_calls"][0]["outcome"] == "executed"
    assert len(seen) == int(audit_available)
    for item in (result, result["tool_calls"][0], result["harness"]["tool_calls"][0]):
        assert item.get("tool_audit_unconfirmed", False) is not audit_available
    limitations = result["advisory"]["limitations"]
    assert ("tool_audit_unconfirmed" in limitations) is not audit_available


@pytest.mark.parametrize("owner_confirmed", [True, False])
def test_held_approval_reports_failed_audit_after_owner_settlement(owner_confirmed):
    stored = []

    def unavailable_audit(_record):
        raise RuntimeError("tool audit store unavailable")

    held = HeldApprovals(save_audit=unavailable_audit, save_approval=stored.append)
    answer = tool_loop.run_tool_calls(
        [{"tool": "save_detected_boundary", "params": {"field_id": FIELD, "proposal_id": "p1"}}],
        allowed_capabilities=["can_manage_field_boundaries"],
        fetcher=None,
        tenant_id=TENANT,
        actor="fixture-user",
        timestamp="2026-12-11T12:00:00Z",
        approval_saver=held.approval,
        audit_saver=held.audit,
    )
    assert "tool_audit_unconfirmed" not in answer["tool_calls"][0]
    calls, pending, _ = held.settle(
        answer["tool_calls"],
        answer["pending_approvals"],
        {"status": "recorded", "receipt_id": "00000000-0000-0000-0000-000000000057"}
        if owner_confirmed
        else {"status": "unconfirmed"},
        field_id=FIELD,
    )
    assert calls[0]["tool_audit_unconfirmed"] is True
    assert len(pending) == len(stored) == int(owner_confirmed)
    assert calls[0]["outcome"] == ("pending_approval" if owner_confirmed else "failed")


async def test_refused_effects_phase_stops_the_platform_advice_event(set_transport):
    paths = []

    async def handler(request):
        paths.append(request.url.path)
        if request.url.path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(200, json=_FIELD_STATE)
        return httpx.Response(200, json={"annotations": [], "edges": []})

    def reservation_lost():
        raise RuntimeError("reservation is no longer held")

    set_transport(handler)
    with pytest.raises(RuntimeError, match="no longer held"):
        await asyncio.wait_for(_query(before_owner_write=reservation_lost), timeout=5)
    assert "/internal/events/ai-advice" not in paths


@pytest.mark.usefixtures("short_budget")
async def test_dependency_failure_happens_before_the_effects_phase(set_transport):
    gate_calls = []

    async def handler(request):
        await asyncio.Future()

    set_transport(handler)
    with pytest.raises(HTTPException) as failure:
        await asyncio.wait_for(
            _query(before_owner_write=lambda: gate_calls.append("effects-phase")), timeout=2.5
        )
    assert failure.value.status_code == 502
    assert not gate_calls


@pytest.mark.usefixtures("short_budget")
@pytest.mark.parametrize("slow_path", ["/v1/search", "/v1/chat/completions"])
async def test_slow_dependency_uses_remaining_work_budget_and_still_gets_owner_audit(
    monkeypatch, set_transport, slow_path
):
    monkeypatch.setenv("AI_GENERATION_ENABLED", "true")
    monkeypatch.setenv("AI_PROVIDER", "local")
    monkeypatch.delenv("OLLAMA_REQUIRED_GENERATION_DIGEST", raising=False)
    monkeypatch.setattr(runtime, "_generation_allowed", lambda _: True)
    paths = []

    async def handler(request):
        path = request.url.path
        paths.append(path)
        if path == slow_path:
            await asyncio.Future()
        if path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(
                200,
                json={
                    "canonical_field_state": {
                        "schema_version": "canonical_field_state.v1",
                        "field_id": FIELD,
                    },
                    "ai_context_pack": {
                        "field_id": FIELD,
                        "tenant_id": TENANT,
                        "ai_policy_envelope": {
                            "contract": "sahool.ai_policy_envelope",
                            "contract_version": 2,
                            "version": "v52",
                            "tenant_id": TENANT,
                            "policy_mode": "local_only",
                            "allowed_tools": [],
                            "external_llm_allowed": False,
                            "external_tts_allowed": False,
                            "ai_generation_allowed": True,
                        },
                    },
                },
            )
        if path == "/v1/search":
            await asyncio.sleep(0.08)
            return httpx.Response(200, json={"annotations": []})
        if path == "/internal/events/ai-advice":
            return httpx.Response(200, json=_SAVED_EVENT)
        pytest.fail(f"unexpected request {path}")

    set_transport(handler)
    answer = await asyncio.wait_for(_query(), timeout=2.5)
    assert answer["mode"] == "evidence_only"
    assert answer["audit_event"]["status"] == "recorded"
    assert paths[:2] == [f"/internal/fields/{FIELD}/state", "/v1/search"]
    assert paths[-1] == "/internal/events/ai-advice"
    if slow_path == "/v1/search":
        assert paths[2:] == ["/internal/events/ai-advice"]
        assert answer["generation_status"] == "request_deadline_exceeded"
        assert answer["generation_attempted_provider"] is None
    else:
        assert paths[2:] == ["/v1/chat/completions", "/internal/events/ai-advice"]
        assert answer["generation_status"] == "attempted_failed"


@pytest.mark.usefixtures("short_budget")
@pytest.mark.parametrize("graph_uses_budget", [False, True])
async def test_both_references_absent_keep_verified_field_and_reserve_owner_time(
    monkeypatch, set_transport, graph_uses_budget
):
    """Two transport failures, or KG using all work time: neither spends the receipt."""
    monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
    paths = []
    owner = {
        **_FIELD_STATE,
        "ai_context_pack": {
            **_FIELD_STATE["ai_context_pack"],
            "crop_knowledge": {"status": "reference_only", "crop_id": "wheat"},
        },
    }

    async def handler(request):
        path = request.url.path
        paths.append(path)
        if path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(200, json=owner)
        if path == "/v1/edges":
            if graph_uses_budget:
                await asyncio.Future()
            raise httpx.ReadTimeout("sensitive upstream text")
        if path == "/v1/search":
            raise httpx.ConnectTimeout("sensitive upstream text")
        assert path == "/internal/events/ai-advice"
        return httpx.Response(
            200, json={"persisted": True, "entity_id": FIELD, "tenant_id": TENANT}
        )

    set_transport(handler)
    result = await asyncio.wait_for(_query(), timeout=2.5)
    expected = [f"/internal/fields/{FIELD}/state", "/v1/edges"]
    if not graph_uses_budget:
        expected.append("/v1/search")
    assert paths == [*expected, "/internal/events/ai-advice"]
    assert result["audit_event"]["status"] == "recorded"
    assert result["field_id"] == FIELD
    assert result["confidence"] is None
    annotations = result["annotations"]
    assert annotations["canonical_field_state"]["field_id"] == FIELD
    assert annotations["knowledge_graph"] == annotations["rag"] == []
    assert annotations["graph_retrieval_expansion"]["knowledge_graph_available"] is False
    assert annotations["rag_retrieval"]["transport_reason"] == "advisory_dependency_timeout"
    assert "sensitive upstream text" not in repr(result)


async def test_rag_tenant_signing_denial_never_becomes_transport_fallback(
    monkeypatch, set_transport
):
    monkeypatch.setenv("RAG_RETRIEVAL_TENANT_ASSERTION_KEY", "short")
    paths = []

    async def handler(request):
        paths.append(request.url.path)
        return httpx.Response(200, json=_FIELD_STATE)

    set_transport(handler)
    with pytest.raises(HTTPException) as denied:
        await _query()
    assert denied.value.status_code == 502
    assert denied.value.detail["dependency"] == "rag-retrieval"
    assert paths == [f"/internal/fields/{FIELD}/state"]


async def test_owner_tenant_conflict_stops_before_optional_references(set_transport):
    paths = []

    async def handler(request):
        paths.append(request.url.path)
        return httpx.Response(
            200,
            json={
                **_FIELD_STATE,
                "canonical_field_state": {
                    **_FIELD_STATE["canonical_field_state"],
                    "tenant_id": "another-tenant",
                },
            },
        )

    set_transport(handler)
    with pytest.raises(HTTPException) as denied:
        await _query()
    assert denied.value.status_code == 502
    assert denied.value.detail["dependency"] == "canonical-field-state"
    assert "another-tenant" not in repr(denied.value.detail)
    assert paths == [f"/internal/fields/{FIELD}/state"]


@pytest.mark.parametrize("key,other", [("field_id", "other-field"), ("tenant_id", "other-tenant")])
async def test_internal_pack_conflicts_stop_before_references(
    monkeypatch, set_transport, key, other
):
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "trusted-fixture")
    paths = []

    async def handler(request):
        paths.append(request.url.path)
        return httpx.Response(200, json={"annotations": []})

    set_transport(handler)
    request = AdvisorQuery(
        question="ما قياسات الحقل؟",
        field_id=FIELD,
        current_field_state={
            "field_id": FIELD,
            "ai_context_pack": {**_FIELD_STATE["ai_context_pack"], key: other},
        },
    )
    with pytest.raises(HTTPException) as denied:
        await runtime.build_evidence_response(
            request,
            endpoint_mode="chat",
            x_tenant_id=TENANT,
            x_agent_token="trusted-fixture",
            save_agent_tool_audit=lambda _: None,
            save_pending_approval=lambda _: None,
        )
    assert denied.value.status_code == 403
    assert denied.value.detail == "current_field_state_scope_mismatch"
    assert not paths


async def test_audit_uses_remaining_request_budget_and_does_not_retry(set_transport):
    calls = []

    async def handler(request):
        calls.append(request.url.path)
        await asyncio.Future()

    set_transport(handler)
    receipt = await asyncio.wait_for(
        runtime._record_ai_advice_event(
            tenant_id=TENANT,
            field_id=FIELD,
            question="ما قياسات الحقل؟",
            evidence_ids=[],
            confidence=None,
            selected_imagery_date=None,
            endpoint_mode="chat",
            deadline=asyncio.get_running_loop().time() + 0.05,
        ),
        timeout=5,
    )
    assert receipt == {"status": "unconfirmed", "reason": "TimeoutError"}
    assert calls == ["/internal/events/ai-advice"]


@pytest.mark.parametrize("stop_mode", ["deadline", "cancel"])
async def test_worker_settles_started_approval_and_stops_admitting_work(monkeypatch, stop_mode):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    finished = asyncio.Event()
    release = Event()
    approvals, audits = [], []
    settled = []
    run_tools = tool_loop.run_tool_calls

    def retain_worker_receipt(*args, **kwargs):
        receipt = run_tools(*args, **kwargs)
        settled.append(receipt)
        loop.call_soon_threadsafe(finished.set)
        return receipt

    monkeypatch.setattr(tool_loop, "run_tool_calls", retain_worker_receipt)

    def save_approval(approval):
        approvals.append(approval)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=2.0)

    deadline = loop.time() + (0.25 if stop_mode == "deadline" else 5.0)
    worker = asyncio.create_task(
        tool_loop.run_tool_calls_in_thread(
            [
                {
                    "id": f"save-{i}",
                    "tool": "save_detected_boundary",
                    "params": {"field_id": FIELD, "proposal_id": f"proposal-{i}"},
                }
                for i in (1, 2)
            ],
            deadline=deadline,
            allowed_capabilities=["can_manage_field_boundaries"],
            fetcher=None,
            tenant_id=TENANT,
            actor="fixture-user",
            timestamp="2026-12-11T12:00:00Z",
            approval_saver=save_approval,
            audit_saver=audits.append,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=1.0)
        if stop_mode == "deadline":
            await asyncio.sleep(max(0.0, deadline - loop.time()) + 0.02)
            assert not worker.done()
        else:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
    finally:
        release.set()
    await asyncio.wait_for(finished.wait(), timeout=1.0)
    (result,) = settled
    if stop_mode == "deadline":
        assert await asyncio.wait_for(worker, timeout=1.0) is result
    assert result["truncated"] is True
    assert [item["tool_call_id"] for item in result["tool_calls"]] == ["save-1"]
    assert result["pending_approvals"] == approvals and len(approvals) == 1
    assert len(audits) == 1 and audits[0]["outcome"] == "pending_approval"


class RecordingReplayStore:
    """Observe the replay boundary without depending on the Redis implementation."""

    def __init__(self):
        self.opened = []
        self.completed = []
        self.released = []

    def binding(self, *_):
        return "request-key", "digest"

    def claim(self, *_):
        return None, "reservation-token"

    def begin_effects(self, *claim):
        self.opened.append(claim)

    def complete(self, *args, settlement_confirmed):
        self.completed.append((args, settlement_confirmed))

    def release(self, *claim):
        self.released.append(claim)


@pytest.fixture
def keyed_replay(monkeypatch):
    replay = RecordingReplayStore()

    async def reauthorize(**_):
        return None

    monkeypatch.setattr(advisor_request, "authorize_advisor_replay", reauthorize)
    monkeypatch.setattr(main, "_ADVISOR_REQUEST_STORE", replay)
    return replay


async def _keyed_query():
    return await main._build_evidence_response(
        AdvisorQuery(question="ما قياسات الحقل؟", field_id=FIELD),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        x_user_id="farmer-1",
        replay_keys=["advice-once"],
    )


@pytest.mark.parametrize(
    ("code", "receipt", "settled"),
    [
        (200, {"persisted": True}, True),
        (200, {"persisted": False}, True),
        (200, {"ok": True}, False),
        (200, {"persisted": True, "soil_sampling_plans": {"stored": 0, "error": "timeout"}}, False),
        (403, {}, True),
        (502, {}, False),
        (503, {}, False),
    ],
)
async def test_platform_receipt_controls_replay_settlement(
    keyed_replay, set_transport, code, receipt, settled
):
    async def handler(request):
        if request.url.path == f"/internal/fields/{FIELD}/state":
            assert request.url.params["projection_read_only"] == "true"
            assert request.url.params["engine_proposals"] == "true"
            return httpx.Response(200, json=_FIELD_STATE)
        if request.url.path == "/internal/events/ai-advice":
            assert len(keyed_replay.opened) == 1
            return httpx.Response(code, json=receipt)
        return httpx.Response(200, json={"annotations": [], "edges": []})

    set_transport(handler)
    result = await _keyed_query()

    assert result["status"] == "ok"
    assert keyed_replay.completed == [
        (("request-key", "digest", "reservation-token", result), settled)
    ]
    assert not keyed_replay.released


async def test_metrics_count_http_requests_but_not_replay_as_fresh_evaluation(
    keyed_replay, monkeypatch
):
    policy_marker = "private-ledger-marker"
    evaluation = {
        "answer_ar": policy_marker,
        "generation_status": "attempted_failed",
        "generation_attempted_model": policy_marker,
        "rag_available": False,
        "audit_event": {"status": "recorded", "entity_id": policy_marker},
        "tool_audit_unconfirmed": True,
        "pending_approvals": [{"id": policy_marker}],
    }

    async def evaluate(_request, **_):
        return evaluation

    monkeypatch.setattr(main, "_METRICS", AdvisorMetrics())
    monkeypatch.setattr(main, "_build_evidence_response_runtime", evaluate)
    monkeypatch.setenv("SAHOOL_ENV", "development")
    monkeypatch.delenv("AI_AGRONOMIST_TENANT_ASSERTION_KEY", raising=False)
    monkeypatch.delenv("AI_AGRONOMIST_TENANT_ASSERTION_PREVIOUS_KEY", raising=False)
    headers = {"X-Tenant-Id": TENANT, "X-User-Id": "farmer-1", "Idempotency-Key": "metrics-1"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://advisor"
    ) as client:
        body = {"question": "ما قياسات الحقل؟", "field_id": FIELD}
        response = await client.post("/v1/chat", json=body, headers=headers)
        assert response.status_code == 200 and response.json() == evaluation
        monkeypatch.setattr(keyed_replay, "claim", lambda *_: (evaluation, None))
        replay = await client.post("/v1/chat", json=body, headers=headers)
        assert replay.status_code == 200 and replay.json() == evaluation
        invalid = await client.post("/v1/chat", json={}, headers=headers)
        assert invalid.status_code == 422
        metrics = await client.get("/metrics")

    prefix = "sahool_ai_agronomist_"
    assert f'{prefix}requests_total{{endpoint="chat",status_class="2xx"}} 2' in metrics.text
    assert f'{prefix}requests_total{{endpoint="chat",status_class="4xx"}} 1' in metrics.text
    assert f'{prefix}request_duration_seconds_bucket{{endpoint="chat",le="+Inf"}} 3' in metrics.text
    for stage, outcome in (
        ("generation", "attempted_failed"),
        ("rag", "unavailable"),
        ("owner_audit", "recorded"),
        ("tool_audit", "unconfirmed"),
        ("approval", "pending"),
    ):
        assert (
            f'{prefix}evaluation_outcomes_total{{endpoint="chat",stage="{stage}",outcome="{outcome}"}} 1'
            in metrics.text
        )
    assert policy_marker not in metrics.text and TENANT not in metrics.text


async def test_skipped_platform_event_does_not_open_the_effects_gate(
    keyed_replay, set_transport, monkeypatch
):
    async def handler(request):
        if request.url.path == "/internal/events/ai-advice":
            pytest.fail("the owner should not get an advice event")
        return httpx.Response(200, json={"annotations": [], "edges": []})

    set_transport(handler)
    monkeypatch.delenv("PLATFORM_TENANT_ASSERTION_KEY", raising=False)
    monkeypatch.setattr(runtime, "_fetch_canonical_field_state", _mock_field_state)

    result = await _keyed_query()

    assert result["audit_event"]["status"] == "skipped"
    assert not keyed_replay.opened
    assert keyed_replay.completed[0][1] is True


async def _mock_field_state(*_, **__):
    return _FIELD_STATE


async def test_suppressed_approval_error_keeps_the_request_unsettled(keyed_replay, monkeypatch):
    entered = []

    def uncertain_save(record):
        entered.append(record)
        raise ApprovalWriteUnconfirmedError(record["id"])

    async def run_with_lost_receipt(_request, *, save_pending_approval, **_):
        try:
            await asyncio.to_thread(save_pending_approval, {"id": "approval-1"})
        except ApprovalWriteUnconfirmedError:
            # Generation can return evidence without the tool result when it falls back.
            return {"status": "ok", "audit_event": {"status": "recorded"}, "tool_calls": []}
        pytest.fail("an unconfirmed approval must raise")

    monkeypatch.setattr(main, "_save_pending_approval", uncertain_save)
    monkeypatch.setattr(main, "_build_evidence_response_runtime", run_with_lost_receipt)

    result = await _keyed_query()

    assert entered and result["tool_calls"] == []
    assert keyed_replay.completed == [
        (("request-key", "digest", "reservation-token", result), False)
    ]
    assert not keyed_replay.released


async def test_keyed_completion_with_a_write_still_in_flight_is_unsettled(
    keyed_replay, monkeypatch
):
    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    tasks = []

    def save(_):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=2.0)

    async def run_with_background_write(_request, *, save_agent_tool_audit, **_):
        tasks.append(asyncio.create_task(asyncio.to_thread(save_agent_tool_audit, {})))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        return {"status": "ok", "audit_event": {"status": "recorded"}}

    monkeypatch.setattr(main, "_save_agent_tool_audit", save)
    monkeypatch.setattr(main, "_build_evidence_response_runtime", run_with_background_write)

    try:
        result = await _keyed_query()
        assert keyed_replay.completed == [
            (("request-key", "digest", "reservation-token", result), False)
        ]
    finally:
        release.set()
        await asyncio.gather(*tasks)


async def test_late_worker_cannot_open_effects_after_pre_effect_failure(keyed_replay, monkeypatch):
    worker_started = asyncio.Event()
    release_worker = Event()
    loop = asyncio.get_running_loop()
    tasks = []
    writes = []

    async def fail_before_write(_request, *, save_agent_tool_audit, **_):
        def late_write():
            loop.call_soon_threadsafe(worker_started.set)
            assert release_worker.wait(timeout=2.0)
            save_agent_tool_audit({})

        tasks.append(asyncio.create_task(asyncio.to_thread(late_write)))
        await asyncio.wait_for(worker_started.wait(), timeout=1.0)
        raise HTTPException(502, "dependency_unavailable")

    monkeypatch.setattr(main, "_save_agent_tool_audit", writes.append)
    monkeypatch.setattr(main, "_build_evidence_response_runtime", fail_before_write)
    try:
        with pytest.raises(HTTPException) as failure:
            await _keyed_query()
        assert failure.value.status_code == 502
        assert keyed_replay.released == [("request-key", "digest", "reservation-token")]
    finally:
        release_worker.set()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)

    assert len(outcomes) == 1 and isinstance(outcomes[0], AdvisorReservationLost)
    assert not writes and not keyed_replay.opened


async def test_replay_capacity_refusal_does_not_run_the_advisor(keyed_replay, monkeypatch):
    def refuse(*_):
        raise AdvisorReplayCapacityFull("capacity fixture")

    async def run(*_, **__):
        pytest.fail("a request without a reservation must not run")

    monkeypatch.setattr(keyed_replay, "claim", refuse)
    monkeypatch.setattr(main, "_build_evidence_response_runtime", run)

    with pytest.raises(HTTPException) as failure:
        await _keyed_query()

    assert failure.value.status_code == 503
    assert failure.value.detail == "advisor_idempotency_capacity_exhausted"


@pytest.mark.parametrize(
    "owner_payload",
    [
        {"engine_proposals": {"status": "disabled"}},
        {key: value for key, value in _FIELD_STATE.items() if key != "projection_mode"},
        {**_FIELD_STATE, "projection_mode": "persisted"},
    ],
)
async def test_keyed_context_requires_owner_read_only_receipt(
    keyed_replay, set_transport, owner_payload
):
    paths = []

    async def handler(request):
        paths.append(request.url.path)
        assert request.url.path == f"/internal/fields/{FIELD}/state"
        assert request.url.params["projection_read_only"] == "true"
        assert request.url.params["engine_proposals"] == "true"
        return httpx.Response(200, json=owner_payload)

    set_transport(handler)

    with pytest.raises(HTTPException) as unavailable:
        await _keyed_query()

    assert unavailable.value.status_code == 503
    assert unavailable.value.detail == "advisor_read_only_projection_unavailable"
    assert paths == [f"/internal/fields/{FIELD}/state"]
    assert not keyed_replay.opened and not keyed_replay.completed
    assert keyed_replay.released == [("request-key", "digest", "reservation-token")]


async def test_unconfirmed_effects_transition_blocks_owner_write(
    keyed_replay, set_transport, monkeypatch
):
    def unconfirmed(*_):
        raise RuntimeError("effects commit acknowledgement unavailable")

    async def handler(request):
        if request.url.path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(200, json=_FIELD_STATE)
        if request.url.path == "/internal/events/ai-advice":
            pytest.fail("the owner write cannot start without a confirmed reservation")
        return httpx.Response(200, json={"annotations": [], "edges": []})

    set_transport(handler)
    monkeypatch.setattr(keyed_replay, "begin_effects", unconfirmed)

    with pytest.raises(HTTPException) as unavailable:
        await _keyed_query()

    assert unavailable.value.status_code == 503
    assert unavailable.value.detail == "advisor_idempotency_store_unavailable"
    assert keyed_replay.released == [("request-key", "digest", "reservation-token")]
    assert not keyed_replay.completed


async def test_the_results_of_one_answer_are_bounded_together(monkeypatch, set_transport):
    """An answer above 256 KiB is not kept for a retry, so its results share one limit."""
    from services.ai_agronomist import tool_governance

    source = _FIELD_STATE["ai_context_pack"]
    envelope = {**source["ai_policy_envelope"], "allowed_tools": ["get_field_state"]}
    state = {**_FIELD_STATE, "ai_context_pack": {**source, "ai_policy_envelope": envelope}}

    def handler(request):
        if request.url.path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(200, json=state)
        return httpx.Response(200, json={"annotations": [], "edges": []})

    monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
    monkeypatch.setattr(
        runtime,
        "_build_agent_tool_fetcher",
        lambda **_kw: lambda _tool, _params: {"field_state": {"text": "wheat " * 8_500}},
    )
    set_transport(handler)
    answer = await runtime.build_evidence_response(
        AdvisorQuery(
            question="ما قياسات الحقل؟",
            field_id=FIELD,
            tool_calls=[
                {"tool": "get_field_state", "params": {"field_id": FIELD, "part": i}}
                for i in range(4)
            ],
        ),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        save_agent_tool_audit=lambda _: None,
        save_pending_approval=lambda _: None,
    )
    sizes = [len(json.dumps(r, ensure_ascii=False).encode()) for r in answer["tool_calls"]]
    assert len(sizes) == 4 and max(sizes) > 50_000
    assert sum(sizes) <= tool_governance._MAX_ANSWER_BYTES


async def test_the_plan_s_owner_gets_it_before_the_answer_is_cut(monkeypatch, set_transport):
    """Soil-service stores the points of a plan; the answer's shared limit drops their positions."""
    source = _FIELD_STATE["ai_context_pack"]
    envelope = {**source["ai_policy_envelope"], "allowed_tools": ["plan_soil_sampling"]}
    state = {**_FIELD_STATE, "ai_context_pack": {**source, "ai_policy_envelope": envelope}}
    handed = []

    def handler(request):
        if request.url.path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(200, json=state)
        if request.url.path == "/internal/events/ai-advice":
            handed.extend(json.loads(request.content)["soil_sampling_plans"])
            return httpx.Response(200, json=_SAVED_EVENT)
        return httpx.Response(200, json={"annotations": [], "edges": []})

    def plan(_tool, params):
        return {
            "field_id": FIELD,
            "soil_sampling_plan": {"plan_id": f"ssp-{params['samples_per_zone']}"},
            "sample_points": [
                {
                    "sample_id": f"ss-{i}",
                    "zone_id": "pz-low-1",
                    "point": {"type": "Point", "coordinates": [44.0 + i / 1e4, 16.0]},
                    "location_id": "core " * 50,
                }
                for i in range(150)
            ],
        }

    monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
    monkeypatch.setattr(runtime, "_build_agent_tool_fetcher", lambda **_kw: plan)
    set_transport(handler)
    answer = await runtime.build_evidence_response(
        AdvisorQuery(
            question="ما قياسات الحقل؟",
            field_id=FIELD,
            tool_calls=[
                {
                    "tool": "plan_soil_sampling",
                    "params": {
                        "field_id": FIELD,
                        "zones": [{"zone_id": "z"}],
                        "samples_per_zone": i,
                    },
                }
                for i in (1, 2, 3)
            ],
        ),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        save_agent_tool_audit=lambda _: None,
        save_pending_approval=lambda _: None,
    )
    shown = [call["data"]["sample_points"] for call in answer["tool_calls"]]
    assert any("point" not in points[0] for points in shown), "the answer itself was cut"
    assert len(handed) == 3
    assert all(len(p["sample_points"]) == 150 and p["sample_points"][9]["point"] for p in handed)
