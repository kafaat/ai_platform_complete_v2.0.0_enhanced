"""Bound estimated native tool spend without calling a provider."""

import asyncio
import json

import httpx
import pytest

from services.ai_agronomist import ai_generation as gen

pytestmark = pytest.mark.unit


def _configure(monkeypatch, limit, unit):
    for k, v in {
        "AI_PROVIDER": "local",
        "LOCAL_LLM_MODEL": None,
        "AI_MODEL": None,
        "AI_MODELS": None,
        "AI_GENERATION_ENABLED": "1",
        "OLLAMA_REQUIRED_GENERATION_DIGEST": None,
        "OLLAMA_BASE_URL": None,
        "AI_TOOL_RUN_LIMIT_MICROUSD": limit,
        "AI_TOOL_CALL_MAX_MICROUSD": unit,
    }.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)


@pytest.mark.parametrize(
    "limit,unit,expected",
    [
        ("0", "5", 0),
        ("4", "5", 0),
        ("12", "5", 2),
        ("bad", "5", 0),
        ("10", "0", 0),
        ("10", None, 0),
        (None, None, 3),
    ],
)
def test_tool_cap_across_rounds(monkeypatch, limit, unit, expected):
    _configure(monkeypatch, limit, unit)
    reads = []
    requests = []

    def fetch(name, args):
        reads.append(args["field_id"])
        return {"field_id": args["field_id"], "weather_history": {"available": True}}

    def handler(request):
        requests.append(json.loads(request.content))
        n = len(requests)
        message = {"content": "ok"}
        if n <= 3:
            message = {
                "content": None,
                "tool_calls": [
                    {
                        "id": str(n),
                        "type": "function",
                        "function": {
                            "name": "get_weather_history",
                            "arguments": json.dumps({"field_id": f"f{n}", "days": 30}),
                        },
                    }
                ],
            }
        return httpx.Response(
            200,
            json={
                "model": requests[-1]["model"],
                "choices": [
                    {"message": message, "finish_reason": "tool_calls" if n <= 3 else "stop"}
                ],
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        gen.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)
    )
    asyncio.run(
        gen.generate(
            "سؤال",
            "سياق",
            allowed_capabilities=["can_read_field_data", "can_read_historical_imagery"],
            tool_fetcher=fetch,
            tenant_id="t",
            max_tool_rounds=3,
            allowed_tools={"get_weather_history"},
        )
    )
    assert requests
    assert reads == [f"f{i + 1}" for i in range(expected)]
    if expected == 0:
        assert not requests[0].get("tools")


@pytest.mark.parametrize(
    ("late_reply", "id_mode"),
    [
        (False, "given"),
        (True, "given"),
        (False, "missing"),
        (False, "duplicate"),
        (False, "fallback"),
    ],
)
def test_parallel_batch_pairs_only_admitted_calls_and_keeps_receipts(
    monkeypatch, late_reply, id_mode
):
    _configure(monkeypatch, "12", "5")
    reads = []
    requests = []

    def fetch(name, args):
        reads.append(args["field_id"])
        return {"field_id": args["field_id"]}

    async def handler(request):
        requests.append(json.loads(request.content))
        message = {"content": "ok"}
        if id_mode == "fallback" and len(requests) == 2:
            return httpx.Response(400)
        if len(requests) == 1 or (id_mode == "fallback" and len(requests) == 3):
            message = {
                "content": None,
                "tool_calls": [
                    {
                        "id": {"missing": None, "duplicate": "same"}.get(id_mode, str(i)),
                        "type": "function",
                        "function": {
                            "name": "get_weather_history",
                            "arguments": json.dumps({"field_id": f"f{i}", "days": 30}),
                        },
                    }
                    for i in range(1 if id_mode == "fallback" else 4)
                ],
            }
        elif late_reply:
            # A transport may finish a response while handling deadline cancellation.
            try:
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                pass
        return httpx.Response(
            200,
            json={
                "model": requests[-1]["model"],
                "choices": [
                    {
                        "message": message,
                        "finish_reason": "tool_calls" if len(requests) == 1 else "stop",
                    }
                ],
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        gen.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)
    )
    result = asyncio.run(
        gen.generate(
            "سؤال",
            "سياق",
            allowed_capabilities=["can_read_field_data", "can_read_historical_imagery"],
            tool_fetcher=fetch,
            tenant_id="t",
            max_tool_rounds=3,
            allowed_tools={"get_weather_history"},
            timeout=0.3 if late_reply else 2,
        )
    )
    if id_mode == "fallback":
        assert reads == ["f0"] and len(requests) == 3
        assert "tools" not in requests[2]
        assert result and result.incomplete and len(result.tool_calls) == 1
        return
    if id_mode == "duplicate":
        assert not reads and len(requests) == 1 and result is None
        return
    assert reads == ["f0", "f1"]
    assert result and result.tool_calls_truncated
    ids = [r["tool_call_id"] for r in result.tool_calls]
    assert ids == (["req-0", "req-1"] if id_mode == "missing" else ["0", "1"])
    assert len(requests) == 2 and not requests[1].get("tools")
    if late_reply:
        assert result.incomplete and result.stop_reason == "deadline_exceeded"
        assert not result.text
    else:
        assert result.text == "ok"
    messages = requests[1]["messages"]
    calls = next(m["tool_calls"] for m in messages if m["role"] == "assistant")
    replies = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
    assert [c["id"] for c in calls] == replies == ids


@pytest.mark.parametrize("bad_round", [1, 2])
@pytest.mark.parametrize("bad_model", [None, "unexpected-model"])
def test_tool_model_identity_guard_precedes_reads(monkeypatch, bad_round, bad_model):
    _configure(monkeypatch, None, None)
    reads = []
    requests = []

    def fetch(name, args):
        reads.append(args["field_id"])
        return {"field_id": args["field_id"]}

    def handler(request):
        requests.append(json.loads(request.content))
        n = len(requests)
        data = {
            "model": requests[-1]["model"],
            "choices": [
                {
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": str(n),
                                "type": "function",
                                "function": {
                                    "name": "get_weather_history",
                                    "arguments": json.dumps({"field_id": f"f{n}", "days": 30}),
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }
        if n == bad_round:
            if bad_model is None:
                del data["model"]
            else:
                data["model"] = bad_model
        return httpx.Response(200, json=data)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        gen.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)
    )
    asyncio.run(
        gen.generate(
            "سؤال",
            "سياق",
            allowed_capabilities=["can_read_field_data", "can_read_historical_imagery"],
            tool_fetcher=fetch,
            tenant_id="t",
            max_tool_rounds=3,
            allowed_tools={"get_weather_history"},
        )
    )
    assert len(requests) == bad_round
    assert reads == (["f1"] if bad_round == 2 else [])
