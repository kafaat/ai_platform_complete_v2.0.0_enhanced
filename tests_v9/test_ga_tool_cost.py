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
    "limit,unit,expected,provider_ids",
    [
        ("0", "5", 0, True),
        ("4", "5", 0, True),
        ("12", "5", 2, True),
        ("12", "5", 2, False),
        ("bad", "5", 0, True),
        ("10", "0", 0, True),
        ("10", None, 0, True),
        (None, None, 3, True),
    ],
)
def test_tool_cap_across_rounds(monkeypatch, limit, unit, expected, provider_ids):
    _configure(monkeypatch, limit, unit)
    ticks = iter(range(0, 1000, 11))
    monkeypatch.setattr(gen, "perf_counter_ns", lambda: next(ticks))
    reads = []
    requests = []

    def fetch(name, args):
        # Configuration may reload while the first tool runs; never reprice a run.
        monkeypatch.setenv("AI_TOOL_CALL_MAX_MICROUSD", "123")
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
                        "id": str(n) if provider_ids else None,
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
    result = asyncio.run(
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
    else:
        assert result.tool_elapsed_ns == 11 * expected
        assert result.tool_cost_bound_microusd == (expected * 5 if unit else None)
        assert result.tool_calls_handled == expected
        ids = [r["tool_call_id"] for r in result.tool_calls]
        assert ids == [str(i + 1) if provider_ids else f"req-{i}" for i in range(expected)]
        replies = [
            m["tool_call_id"] for req in requests for m in req["messages"] if m["role"] == "tool"
        ]
        assert replies == ids


@pytest.mark.parametrize(
    ("late_reply", "id_mode"),
    [
        (False, "given"),
        (True, "given"),
        (False, "missing"),
        (False, "mixed"),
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
                        "id": {
                            "missing": None,
                            "duplicate": "same",
                            "mixed": None if i == 0 else f"req-{i - 1}",
                        }.get(id_mode, str(i)),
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
    assert result.tool_calls_handled == 2 and result.tool_cost_bound_microusd == 10
    assert result.tool_elapsed_ns > 0
    assert "tool_cost_bound_microusd" not in json.dumps(requests)
    ids = [r["tool_call_id"] for r in result.tool_calls]
    assert ids == {"missing": ["req-0", "req-1"], "mixed": ["req-3", "req-0"]}.get(
        id_mode, ["0", "1"]
    )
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


@pytest.mark.parametrize("drift", ["pin", "name", "missing", "reused_id"])
async def test_second_round_identity_failure_retains_only_first_receipt(monkeypatch, drift):
    _configure(monkeypatch, "12", "5")
    sent, reads, pins = [], [], []

    async def check(cfg):
        pins.append(cfg.model)
        return "digest_mismatch" if drift == "pin" and len(pins) == 2 else None

    def handler(req):
        sent.append(json.loads(req.content))
        n = len(sent)
        call = {
            "id": "1" if drift == "reused_id" else str(n),
            "type": "function",
            "function": {
                "name": "get_weather_history",
                "arguments": json.dumps({"field_id": f"f{n}", "days": 30}),
            },
        }
        reply = {
            "model": sent[-1]["model"],
            "choices": [
                {"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [call]}}
            ],
        }
        if n > 1 and drift != "reused_id":
            if drift == "missing":
                del reply["model"]
            else:
                reply["model"] = "wrong-model"
        return httpx.Response(200, json=reply)

    def fetch(name, args):
        reads.append(args["field_id"])
        return {"field_id": args["field_id"]}

    client = httpx.AsyncClient
    monkeypatch.setattr(gen, "_ollama_pin_failure", check)
    monkeypatch.setattr(
        gen.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)
    )
    result = await gen.generate(
        "سؤال",
        "سياق",
        allowed_capabilities=["can_read_field_data", "can_read_historical_imagery"],
        tenant_id="t",
        tool_fetcher=fetch,
        max_tool_rounds=3,
        allowed_tools={"get_weather_history"},
    )
    assert len(pins) == 2 and len(sent) == (1 if drift == "pin" else 2)
    assert reads == ["f1"]
    assert result and result.incomplete and result.stop_reason == "provider_error"
    assert not result.text and len(result.tool_calls) == 1
    assert result.tool_calls_handled == 1 and result.tool_cost_bound_microusd == 5
    assert result.tool_elapsed_ns > 0


async def test_pin_probe_expiring_cannot_start_a_provider_request(monkeypatch):
    _configure(monkeypatch, "12", "5")
    sent = []
    probes = []

    async def delayed_pin(cfg):
        probes.append(cfg.model)
        try:
            await asyncio.sleep(3)
        except asyncio.CancelledError:
            # The health check may complete as cancellation is delivered.
            return None
        return None

    def handler(request):
        sent.append(request)
        return httpx.Response(503)

    client = httpx.AsyncClient
    monkeypatch.setattr(gen, "_ollama_pin_failure", delayed_pin)
    monkeypatch.setattr(
        gen.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)
    )
    result = await gen.generate("سؤال", "سياق", timeout=0.3)
    assert len(probes) == 1
    assert result is None and not sent


async def test_pin_refusal_preserves_reason_without_provider_post(monkeypatch, caplog):
    _configure(monkeypatch, "12", "5")
    sent = []

    async def mismatch(cfg):
        return "digest_mismatch"

    def handler(request):
        sent.append(request)
        return httpx.Response(503)

    client = httpx.AsyncClient
    monkeypatch.setattr(gen, "_ollama_pin_failure", mismatch)
    monkeypatch.setattr(
        gen.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)
    )
    assert await gen.generate("سؤال", "سياق") is None
    assert not sent
    assert "digest_mismatch" in caplog.text


@pytest.mark.parametrize("key", ["timeout", "request_deadline"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), True, 10**400])
async def test_invalid_budget_stops_before_transport(monkeypatch, key, value):
    _configure(monkeypatch, "12", "5")
    entered = []

    def client(**kw):
        entered.append(kw)
        raise AssertionError("invalid budgets must not enter the provider")

    monkeypatch.setattr(gen.httpx, "AsyncClient", client)
    assert await gen.generate("سؤال", "سياق", **{key: value}) is None
    assert not entered
