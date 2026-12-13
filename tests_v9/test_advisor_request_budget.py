"""Exercise advisory deadlines at the dependency, provider and event owner boundaries."""

from __future__ import annotations

import asyncio
from threading import Event

import httpx
import pytest
from fastapi import HTTPException

from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist import tool_loop
from services.ai_agronomist.main import AdvisorQuery

pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-000000000001"
FIELD = "budget-field-1"


@pytest.fixture
def set_transport(monkeypatch):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(runtime, "AGENT_TOKEN", "budget-fixture-token")
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", "k" * 32)
    monkeypatch.setenv("SAHOOL_ADVISOR_ENGINE_PROPOSALS", "0")
    monkeypatch.setattr(runtime, "_ADVISOR_REQUEST_TIMEOUT_SECONDS", 0.6, raising=False)
    monkeypatch.setattr(runtime, "_EXTENDED_AUDIT_TIMEOUT_SECONDS", 0.3, raising=False)

    def install(handler):
        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw)
        )

    return install


_FIELD_STATE = {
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


async def test_canonical_read_is_cancelled_before_dispatching_other_hops(set_transport):
    paths = []

    async def handler(request):
        paths.append(request.url.path)
        await asyncio.Future()

    set_transport(handler)
    with pytest.raises(HTTPException) as failure:
        await asyncio.wait_for(_query(), timeout=1.5)
    assert failure.value.status_code == 502
    assert failure.value.detail["dependency"] == "canonical-field-state"
    assert paths == [f"/internal/fields/{FIELD}/state"]


async def test_keyed_request_marks_its_effects_before_the_platform_advice_event(set_transport):
    steps = []

    async def handler(request):
        path = request.url.path
        steps.append(path)
        if path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(200, json=_FIELD_STATE)
        if path == "/internal/events/ai-advice":
            return httpx.Response(200, json={"persisted": True, "entity_id": "owner-1"})
        return httpx.Response(200, json={"annotations": [], "edges": []})

    set_transport(handler)
    answer = await asyncio.wait_for(
        _query(before_owner_write=lambda: steps.append("effects-phase")), timeout=1.5
    )
    assert answer["audit_event"]["status"] == "recorded"
    assert steps.count("effects-phase") == steps.count("/internal/events/ai-advice") == 1
    assert steps[-2:] == ["effects-phase", "/internal/events/ai-advice"]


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
        await asyncio.wait_for(_query(before_owner_write=reservation_lost), timeout=1.5)
    assert "/internal/events/ai-advice" not in paths


async def test_dependency_failure_happens_before_the_effects_phase(set_transport):
    gate_calls = []

    async def handler(request):
        await asyncio.Future()

    set_transport(handler)
    with pytest.raises(HTTPException) as failure:
        await asyncio.wait_for(
            _query(before_owner_write=lambda: gate_calls.append("effects-phase")), timeout=1.5
        )
    assert failure.value.status_code == 502
    assert not gate_calls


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
            return httpx.Response(200, json={"persisted": True, "entity_id": "owner-1"})
        pytest.fail(f"unexpected request {path}")

    set_transport(handler)
    answer = await asyncio.wait_for(_query(), timeout=1.5)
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
        timeout=1.5,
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
