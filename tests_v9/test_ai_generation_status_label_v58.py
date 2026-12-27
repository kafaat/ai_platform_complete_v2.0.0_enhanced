"""حارس P1-8 لوسم سبب جواب evidence-only في ردّ المستشار الزراعيّ."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist.ai_generation import GenResult
from services.ai_agronomist.main import AdvisorQuery

pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-000000000001"
UNCHECKED_TEXT = "unchecked model text"


@pytest.mark.parametrize(
    "enabled,policy_allows,model_result,expected,attempted",
    [
        (False, True, None, "not_attempted", 0),
        (True, False, None, "blocked_by_policy", 0),
        (True, True, None, "attempted_failed", 1),
        (
            True,
            True,
            GenResult(text=UNCHECKED_TEXT, model="fixture", provider="local"),
            "suppressed_ungrounded",
            1,
        ),
    ],
)
async def test_chat_reports_why_no_generated_answer_was_published(
    monkeypatch, enabled, policy_allows, model_result, expected, attempted
):
    policy = {
        "version": "v52",
        "policy_mode": "local_only",
        "allowed_tools": [],
        "external_llm_allowed": False,
        "ai_generation_allowed": policy_allows,
    }
    monkeypatch.setattr(
        runtime,
        "_fetch_canonical_field_state",
        AsyncMock(return_value={"ai_context_pack": {"ai_policy_envelope": policy}}),
    )
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"annotations": []}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    monkeypatch.setattr(runtime, "_generation_allowed", lambda _: enabled)
    monkeypatch.setattr(runtime.ai_generation, "resolve_generation", lambda _: None)
    generate = AsyncMock(return_value=model_result)
    monkeypatch.setattr(runtime.ai_generation, "generate", generate)
    monkeypatch.setattr(runtime.tool_loop, "run_tool_calls_in_thread", AsyncMock(return_value={}))
    monkeypatch.setattr(
        runtime, "_record_ai_advice_event", AsyncMock(return_value={"status": "recorded"})
    )

    response = await runtime.build_evidence_response(
        AdvisorQuery(question="ما قياسات الحقل؟"),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        save_agent_tool_audit=lambda _: None,
        save_pending_approval=lambda _: None,
    )

    assert generate.await_count == attempted
    assert response["mode"] == "evidence_only"
    assert response["generation_status"] == expected
    assert response["generation_surfaced"] is False
    assert response["generation_provider"] is None
    assert response["generation_model"] is None
    assert UNCHECKED_TEXT not in response["answer_ar"]


EXTERNAL_TEXT = {"policy_mode": "full_external", "external_llm_allowed": True}


@pytest.mark.parametrize(
    ("provider", "restrictions", "expected", "attempts"),
    [
        ("local", {"allowed_providers": ["vllm"]}, "provider_not_in_tenant_allowlist", 0),
        ("local", {"allowed_providers": [" TTS:EDGE_TTS "]}, None, 1),
        ("local", {"allowed_models": ["different"]}, "model_not_in_tenant_allowlist", 0),
        ("local", {"allowed_providers": ["ollama"], "allowed_models": ["fixture"]}, None, 1),
        # The mode allows external text; the list names only the tenant's own model.
        (
            "anthropic",
            {**EXTERNAL_TEXT, "allowed_providers": ["local"]},
            "provider_not_in_tenant_allowlist",
            0,
        ),
        ("anthropic", {**EXTERNAL_TEXT, "allowed_providers": ["claude"]}, None, 1),
    ],
)
async def test_chat_uses_owner_restrictions_before_contacting_the_provider(
    monkeypatch, provider, restrictions, expected, attempts
):
    await _chat_with(
        monkeypatch, provider, "http://sahool-ollama:11434", restrictions, expected, attempts
    )


@pytest.mark.parametrize(
    ("endpoint", "restrictions", "expected", "attempts"),
    [
        ("http://sahool-vllm-jais:8000/v1", {}, None, 1),
        ("https://gpu.example.com/v1", {}, "local_only_blocks_external_provider", 0),
        ("https://gpu.example.com/v1", EXTERNAL_TEXT, None, 1),
    ],
)
async def test_chat_judges_a_local_provider_by_its_host(
    monkeypatch, endpoint, restrictions, expected, attempts
):
    await _chat_with(monkeypatch, "vllm", endpoint, restrictions, expected, attempts)


async def _chat_with(monkeypatch, provider, endpoint, restrictions, expected, attempts):
    from types import SimpleNamespace

    monkeypatch.setattr(
        runtime,
        "_fetch_canonical_field_state",
        AsyncMock(
            return_value={
                "ai_context_pack": {
                    "ai_policy_envelope": {
                        "version": "v52",
                        "policy_mode": "local_only",
                        "allowed_tools": [],
                        "external_llm_allowed": False,
                        "ai_generation_allowed": True,
                        **restrictions,
                    }
                }
            }
        ),
    )
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"annotations": []}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    monkeypatch.setattr(runtime, "_generation_allowed", lambda _: True)
    monkeypatch.setattr(
        runtime.ai_generation,
        "resolve_generation",
        lambda _: SimpleNamespace(provider=provider, model="fixture", endpoint=endpoint),
    )
    generate = AsyncMock(return_value=None)
    monkeypatch.setattr(runtime.ai_generation, "generate", generate)
    monkeypatch.setattr(runtime.tool_loop, "run_tool_calls_in_thread", AsyncMock(return_value={}))
    monkeypatch.setattr(
        runtime, "_record_ai_advice_event", AsyncMock(return_value={"status": "recorded"})
    )
    response = await runtime.build_evidence_response(
        AdvisorQuery(question="ما قياسات الحقل؟"),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        save_agent_tool_audit=lambda _: None,
        save_pending_approval=lambda _: None,
    )
    assert generate.await_count == attempts
    if expected:
        assert response["generation_status"] == "blocked_by_policy"
        assert response["policy_envelope_decision"]["reason"] == expected
