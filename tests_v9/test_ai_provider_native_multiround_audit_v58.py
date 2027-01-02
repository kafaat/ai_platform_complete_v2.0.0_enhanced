"""V58 hardening guards: native multi-round tool loop + production audit fields."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.ai_agronomist import ai_generation as G  # noqa: E402
from services.ai_agronomist import tool_loop  # noqa: E402


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self, **kwargs):
        return self._payload


class _MultiRoundClient:
    calls = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, endpoint, headers=None, json=None):
        self.__class__.calls.append(json)
        n = len(self.__class__.calls)
        if n == 1:
            return _Resp(
                {
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "tc-1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_field_state",
                                            "arguments": '{"field_id":"field-1"}',
                                        },
                                    }
                                ],
                            },
                        }
                    ]
                }
            )
        if n == 2:
            # نموذج حقيقي قد يطلب أداة ثانية بعد رؤية نتيجة الأولى.
            return _Resp(
                {
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "tc-2",
                                        "type": "function",
                                        "function": {
                                            "name": "get_weather_history",
                                            "arguments": '{"field_id":"field-1","days":30}',
                                        },
                                    }
                                ],
                            },
                        }
                    ]
                }
            )
        return _Resp({"choices": [{"message": {"content": "جواب نهائي بعد جولتين."}}]})


@pytest.mark.asyncio
async def test_generate_supports_provider_native_multi_round_tool_loop(monkeypatch):
    monkeypatch.setenv("AI_GENERATION_ENABLED", "1")
    monkeypatch.setenv("AI_PROVIDER", "openrouter")
    monkeypatch.setenv("AI_MODEL", "deepseek/deepseek-chat")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    _MultiRoundClient.calls = []
    monkeypatch.setattr(G.httpx, "AsyncClient", _MultiRoundClient)

    def fetcher(name, params):
        return {"tool": name, "field_id": params.get("field_id"), "ok": True}

    gen = await G.generate(
        "افحص الحقل ثم الطقس",
        "context",
        policy={"data_sharing_level": "redacted_external"},
        allowed_capabilities=["can_read_field_data", "can_read_historical_imagery"],
        tool_fetcher=fetcher,
        tenant_id="tenant-1",
        timestamp="2026-07-01T00:00:00Z",
        max_tool_rounds=3,
    )

    assert gen is not None
    assert gen.text == "جواب نهائي بعد جولتين."
    assert gen.tool_rounds == 2
    assert [r["tool"] for r in gen.tool_calls] == ["get_field_state", "get_weather_history"]
    assert len(_MultiRoundClient.calls) == 3
    assert _MultiRoundClient.calls[1]["messages"][3]["role"] == "tool"
    assert _MultiRoundClient.calls[2]["messages"][3]["role"] == "tool"


@pytest.mark.parametrize(
    ("blocked_request", "needs_approval"), [(2, False), (3, False), (2, True), (None, True)]
)
@pytest.mark.asyncio
async def test_provider_calls_share_a_deadline_without_losing_tool_receipts(
    monkeypatch, blocked_request, needs_approval
):
    monkeypatch.setenv("AI_GENERATION_ENABLED", "1")
    monkeypatch.setenv("AI_PROVIDER", "openrouter")
    monkeypatch.setenv("AI_MODEL", "deepseek/deepseek-chat")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    saved_approvals = []
    saved_audits = []

    class SlowClient(_MultiRoundClient):
        calls = []

        async def post(self, endpoint, headers=None, json=None):
            response = await super().post(endpoint, headers=headers, json=json)
            if len(self.calls) == 1 and needs_approval:
                response.json()["choices"][0]["message"]["tool_calls"][0]["function"] = {
                    "name": "save_detected_boundary",
                    "arguments": '{"field_id":"field-1","proposal_id":"proposal-1"}',
                }
            if len(self.calls) == blocked_request:
                await asyncio.Future()
            if len(self.calls) >= 2:
                return _Resp({}, status_code=503)
            return response

    monkeypatch.setattr(G.httpx, "AsyncClient", SlowClient)
    gen = await asyncio.wait_for(
        G.generate(
            "افحص الحقل",
            "context",
            policy={"data_sharing_level": "redacted_external"},
            allowed_capabilities=["can_read_field_data", "can_manage_field_boundaries"],
            tool_fetcher=lambda _name, _params: {"ok": True},
            tenant_id="tenant-1",
            audit_saver=saved_audits.append,
            approval_saver=saved_approvals.append,
            timeout=0.2,
        ),
        timeout=1.5,
    )
    assert gen is not None and gen.incomplete and not gen.text
    assert gen.stop_reason == ("deadline_exceeded" if blocked_request else "provider_error")
    (call,) = gen.tool_calls
    assert call["tool"] == ("save_detected_boundary" if needs_approval else "get_field_state")
    assert call["outcome"] == ("pending_approval" if needs_approval else "executed")
    assert len(saved_audits) == 1
    assert gen.pending_approvals == saved_approvals
    assert len(saved_approvals) == int(needs_approval)
    assert len(SlowClient.calls) == (blocked_request or 3)


@pytest.mark.asyncio
async def test_two_successful_provider_calls_cannot_each_use_the_full_budget(monkeypatch):
    monkeypatch.setenv("AI_GENERATION_ENABLED", "true")
    monkeypatch.setenv("AI_PROVIDER", "local")

    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)

    class SlowSuccess(_MultiRoundClient):
        calls = []

        async def post(self, endpoint, headers=None, json=None):
            nonlocal now
            response = await super().post(endpoint, headers=headers, json=json)
            response.json()["model"] = json["model"]
            if len(self.calls) == 2:
                response = _Resp({"choices": [{"message": {"content": "جواب بعد قراءة الحقل."}}]})

            ready = loop.create_future()

            def deliver():
                if not ready.cancelled():
                    ready.set_result(response)

            # Put the response and the real asyncio deadline on the same clock.
            now += 20
            loop.call_at(now, deliver)
            return await ready

    monkeypatch.setattr(G.httpx, "AsyncClient", SlowSuccess)
    gen = await G.generate(
        "افحص الحقل",
        "context",
        allowed_capabilities=["can_read_field_data"],
        tool_fetcher=lambda _name, _params: {"ok": True},
        tenant_id="tenant-1",
        timeout=35,
    )
    assert len(SlowSuccess.calls) == 2
    assert gen is not None and gen.stop_reason == "deadline_exceeded"
    assert not gen.text and gen.tool_calls[0]["outcome"] == "executed"


def test_tool_audit_contains_production_traceability_fields():
    saved = []
    out = tool_loop.run_tool_calls(
        [
            {
                "id": "tc-1",
                "tool": "get_field_state",
                "params": {"field_id": "field-1", "api_key": "secret"},
            }
        ],
        allowed_capabilities=["can_read_field_data"],
        fetcher=lambda name, params: {"field_id": params["field_id"], "state": "ok"},
        tenant_id="tenant-1",
        actor="user-1",
        timestamp="2026-07-01T00:00:00Z",
        audit_saver=saved.append,
        provider="openrouter",
        model="deepseek/deepseek-chat",
    )

    assert out["tool_calls"][0]["outcome"] == "executed"
    audit = saved[0]
    assert audit["tenant_id"] == "tenant-1"
    assert audit["actor"] == "user-1"
    assert audit["field_id"] == "field-1"
    assert audit["provider"] == "openrouter"
    assert audit["model"] == "deepseek/deepseek-chat"
    assert audit["input_hash"] and len(audit["input_hash"]) == 64
    assert audit["params"]["api_key"] == "[redacted]"
    assert "state" in audit["result_summary"] or "keys" in audit["result_summary"]
