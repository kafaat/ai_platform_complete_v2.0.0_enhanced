"""SAFE-01: a tool call whose arguments are not one JSON object is refused, never run with ``{}``.

The provider-native extractor turned arguments that failed ``json.loads`` (or parsed to an
array, string, number or null) into ``{}``. A tool with no required parameter then ran on
arguments the model never sent. The call is now marked, and the governed loop refuses it with
``tool_arguments_malformed``: nothing executes, a refusal receipt goes back to the provider and
to the audit, and the generation goes on with that receipt.

Absent, null and blank arguments are how some providers write "no arguments". They count as
``{}`` only for a tool that requires none, and only when the provider finished its answer: a
cut-off answer can lose arguments the model was about to send. For the same reason no call from an
unfinished answer runs at all, even when its arguments parse (``tool_call_response_incomplete``).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.ai_agronomist import ai_generation as G  # noqa: E402
from services.ai_agronomist import tool_governance, tool_loop  # noqa: E402

NO_REQUIRED = "generate_productivity_zones"  # every parameter optional
WITH_REQUIRED = "get_field_state"  # requires field_id
CAPS = ["can_read_field_data", "can_read_historical_imagery"]

# Provider argument text that is not one JSON object.
MALFORMED_TEXT = {
    "invalid_json": "{invalid-json",
    "json_array": "[1, 2]",
    "json_string": '"field-1"',
    "json_number": "5",
    # Python's parser takes these, and they are not JSON: no store or provider reads them back.
    "nan": '{"zone_count": NaN}',
    "infinity": '{"field_id": "f-1", "zone_count": Infinity}',
    "negative_infinity": '{"field_id": "f-1", "zones": [{"rate": -Infinity}]}',
    # JSON that names one argument twice: which one the model meant is not known.
    "duplicate_key": '{"field_id": "f-1", "zone_count": 4, "zone_count": 9}',
    "duplicate_nested_key": '{"field_id": "f-1", "zones": [{"rate": 1, "rate": 2}]}',
}
# Values that are not text and not an object (some providers send decoded JSON).
MALFORMED_RAW = {"number": 5, "list": [1], "bool": True, "false": False, "empty_list": []}
# What providers send for a call without arguments. ``ABSENT``: no ``arguments`` key at all.
ABSENT = object()
NO_ARGUMENTS = {
    "absent": ABSENT,
    "none": None,
    "json_null": "null",
    "empty_string": "",
    "blank": " \n\t ",
}


def _openai_data(name, arguments, finish_reason="tool_calls"):
    function = {"name": name} if arguments is ABSENT else {"name": name, "arguments": arguments}
    choice = {"message": {"tool_calls": [{"id": "tc-1", "function": function}]}}
    if finish_reason is not ABSENT:
        choice["finish_reason"] = finish_reason
    return {"choices": [choice]}


def _messages_data(name, value, stop_reason="tool_use"):
    block = {"type": "tool_use", "id": "a1", "name": name}
    if value is not ABSENT:
        block["input"] = value
    data = {"content": [block]}
    return data if stop_reason is ABSENT else {**data, "stop_reason": stop_reason}


def _messages_cfg():
    return G.GenConfig("anthropic", "u", {}, "m", "messages")


def _openai_cfg():
    return G.GenConfig("openrouter", "u", {}, "m", "openai_chat")


@pytest.mark.parametrize("tool", [NO_REQUIRED, WITH_REQUIRED])
@pytest.mark.parametrize(
    "arguments",
    [*MALFORMED_TEXT.values(), *MALFORMED_RAW.values()],
    ids=[*MALFORMED_TEXT, *MALFORMED_RAW],
)
def test_extractor_marks_malformed_openai_arguments(tool, arguments):
    (call,) = G._extract_provider_tool_calls(_openai_cfg(), _openai_data(tool, arguments))
    assert call[tool_governance.ARGUMENTS_MALFORMED_MARKER] is True
    assert call["params"] == {}


_NO_ARGUMENTS = pytest.mark.parametrize("arguments", NO_ARGUMENTS.values(), ids=[*NO_ARGUMENTS])
# Known cut-offs, words no provider here documents as complete, and no reason at all.
INCOMPLETE = ["length", "max_tokens", "MAX_TOKENS", "content_filter", "refusal", "error"]
INCOMPLETE += ["model_length", "insufficient_system_resource", "pause_turn", "", None, 1, ABSENT]


@_NO_ARGUMENTS
@pytest.mark.parametrize("finish_reason", ["tool_calls", "stop"])
def test_no_arguments_is_an_empty_object_for_a_tool_that_requires_none(arguments, finish_reason):
    data = _openai_data(NO_REQUIRED, arguments, finish_reason)
    calls = G._extract_provider_tool_calls(_openai_cfg(), data)
    assert calls == [{"id": "tc-1", "tool": NO_REQUIRED, "params": {}}]
    fetched, audits = [], []
    out = _run(calls, fetched, audits)
    assert out["tool_calls"][0]["outcome"] == "executed"
    assert fetched == [(NO_REQUIRED, {})]


@_NO_ARGUMENTS
@pytest.mark.parametrize("finish_reason", INCOMPLETE)
def test_no_arguments_in_a_cut_off_answer_is_refused(arguments, finish_reason):
    data = _openai_data(NO_REQUIRED, arguments, finish_reason)
    fetched, audits = [], []
    out = _run(G._extract_provider_tool_calls(_openai_cfg(), data), fetched, audits)
    _assert_refused(out, fetched, audits, NO_REQUIRED, reason=UNFINISHED)


# Arguments that parse. In a cut-off answer they are only what had arrived.
WELL_FORMED = {"empty": {}, "some": {"zone_count": 4}, "required": {"field_id": "f-9"}}


@pytest.mark.parametrize("params", WELL_FORMED.values(), ids=[*WELL_FORMED])
@pytest.mark.parametrize("finish_reason", INCOMPLETE)
def test_a_call_from_an_unfinished_answer_never_runs_whatever_its_arguments(params, finish_reason):
    tool = WITH_REQUIRED if "field_id" in params else NO_REQUIRED
    for cfg, data in (
        (_openai_cfg(), _openai_data(tool, json.dumps(params), finish_reason)),
        (_openai_cfg(), _openai_data(tool, params, finish_reason)),
        (_messages_cfg(), _messages_data(tool, params, finish_reason)),
    ):
        fetched, audits = [], []
        out = _run(G._extract_provider_tool_calls(cfg, data), fetched, audits)
        _assert_refused(out, fetched, audits, tool, reason=UNFINISHED)


@pytest.mark.parametrize("reason", ["tool_use", "end_turn", "Tool_Use"])
def test_a_finished_messages_answer_still_runs_its_calls(reason):
    data = _messages_data(NO_REQUIRED, {"zone_count": 4}, reason)
    fetched, audits = [], []
    _run(G._extract_provider_tool_calls(_messages_cfg(), data), fetched, audits)
    assert fetched == [(NO_REQUIRED, {"zone_count": 4})]


@pytest.mark.parametrize(
    ("cfg", "data"),
    [
        (_messages_cfg(), _messages_data(NO_REQUIRED, {}, "stop")),
        (_openai_cfg(), _openai_data(NO_REQUIRED, "{}", "tool_use")),
    ],
    ids=["openai_word_in_messages", "messages_word_in_openai"],
)
def test_each_provider_format_has_its_own_complete_reasons(cfg, data):
    fetched, audits = [], []
    out = _run(G._extract_provider_tool_calls(cfg, data), fetched, audits)
    _assert_refused(out, fetched, audits, NO_REQUIRED, reason=UNFINISHED)


def _nested(depth):
    value = {}
    for _ in range(depth):
        value = {"a": [value]}
    return value


@pytest.mark.parametrize("text", ["[" * 200_000, '{"a":' * 200_000], ids=["array", "object"])
def test_text_nested_beyond_the_parser_is_refused_with_an_audit(text):
    # json.loads raises RecursionError, which is no ValueError: every call of the answer vanished.
    fetched, audits = [], []
    calls = G._extract_provider_tool_calls(_openai_cfg(), _openai_data(NO_REQUIRED, text))
    _assert_refused(_run(calls, fetched, audits), fetched, audits, NO_REQUIRED)


@pytest.mark.parametrize("depth", [17, 300])
def test_arguments_nested_deeper_than_any_tool_takes_are_refused_in_every_format(depth):
    params = {"zone_count": 4, "x": _nested(depth)}
    for calls in (
        G._extract_provider_tool_calls(_openai_cfg(), _openai_data(NO_REQUIRED, params)),
        G._extract_provider_tool_calls(_messages_cfg(), _messages_data(NO_REQUIRED, params)),
        [{"id": "e1", "tool": NO_REQUIRED, "params": params}],
    ):
        fetched, audits = [], []
        _assert_refused(_run(calls, fetched, audits), fetched, audits, NO_REQUIRED)


def test_a_multipolygon_in_a_list_of_zones_is_not_too_deep():
    ring = [[44.0, 15.0], [44.1, 15.0], [44.1, 15.1], [44.0, 15.0]]
    params = {"zones": [{"geometry": {"type": "MultiPolygon", "coordinates": [[ring]]}}]}
    fetched, audits = [], []
    _run([{"id": "e1", "tool": NO_REQUIRED, "params": params}], fetched, audits)
    assert fetched == [(NO_REQUIRED, params)]


@_NO_ARGUMENTS
@pytest.mark.parametrize("tool", [WITH_REQUIRED, "no_such_tool"])
def test_no_arguments_is_refused_for_a_tool_that_requires_some_or_is_unknown(tool, arguments):
    fetched, audits = [], []
    calls = G._extract_provider_tool_calls(_openai_cfg(), _openai_data(tool, arguments))
    _assert_refused(_run(calls, fetched, audits), fetched, audits, tool)


@pytest.mark.parametrize("arguments", MALFORMED_TEXT.values(), ids=[*MALFORMED_TEXT])
def test_malformed_text_is_refused_whatever_the_finish_reason(arguments):
    for finish_reason in ("tool_calls", "stop", None, *INCOMPLETE):
        data = _openai_data(NO_REQUIRED, arguments, finish_reason)
        (call,) = G._extract_provider_tool_calls(_openai_cfg(), data)
        assert call["arguments_malformed"] is True, finish_reason


@pytest.mark.parametrize(
    "value", [ABSENT, None, "", "  "], ids=["absent", "none", "empty", "blank"]
)
@pytest.mark.parametrize(
    ("tool", "stop_reason", "accepted"),
    [
        (NO_REQUIRED, "tool_use", True),
        (NO_REQUIRED, "max_tokens", False),
        (WITH_REQUIRED, "tool_use", False),
    ],
)
def test_the_messages_format_follows_the_same_rule(value, tool, stop_reason, accepted):
    data = _messages_data(tool, value, stop_reason)
    (call,) = G._extract_provider_tool_calls(_messages_cfg(), data)
    assert call["params"] == {} and ("arguments_malformed" not in call) is accepted


def test_a_tool_accepts_no_arguments_exactly_when_its_provider_schema_requires_none():
    from shared.ai.tool_registry import TOOLS
    from shared.ai.tool_schema import _param_schema

    schemas = {tool.name: _param_schema(tool.params) for tool in TOOLS}
    accepted = {name for name in schemas if tool_governance.accepts_no_arguments(name)}
    assert accepted == {name for name, schema in schemas.items() if not schema.get("required")}
    assert NO_REQUIRED in accepted and WITH_REQUIRED not in accepted


@pytest.mark.parametrize(
    ("arguments", "params"),
    [('{"field_id":"f"}', {"field_id": "f"}), ("{}", {}), ({"field_id": "f"}, {"field_id": "f"})],
)
def test_extractor_keeps_well_formed_arguments_unmarked(arguments, params):
    (call,) = G._extract_provider_tool_calls(_openai_cfg(), _openai_data(WITH_REQUIRED, arguments))
    assert call == {"id": "tc-1", "tool": WITH_REQUIRED, "params": params}


@pytest.mark.parametrize(
    "value", [[], "x", '{"field_id":"f"}', 5], ids=["list", "str", "json_text", "number"]
)
def test_extractor_marks_malformed_messages_input(value):
    data = _messages_data(NO_REQUIRED, value)
    (call,) = G._extract_provider_tool_calls(_messages_cfg(), data)
    assert call["arguments_malformed"] is True and call["params"] == {}


def _run(calls, fetched, audits):
    return tool_loop.run_tool_calls(
        calls,
        allowed_capabilities=CAPS,
        fetcher=lambda name, params: fetched.append((name, params)) or {"ok": True},
        tenant_id="tenant-1",
        actor="user-1",
        timestamp="2026-12-23T00:00:00Z",
        audit_saver=audits.append,
    )


UNFINISHED = "tool_call_response_incomplete"


def _assert_refused(out, fetched, audits, tool, reason="tool_arguments_malformed"):
    assert fetched == [], "a malformed call must not reach the tool"
    (result,) = out["tool_calls"]
    assert result["tool"] == tool
    assert result["outcome"] == "malformed_tool_call"
    assert result["reason"] == reason
    assert out["pending_approvals"] == []
    (audit,) = audits
    assert audit["outcome"] == "malformed_tool_call"
    assert audit["result"]["reason"] == reason
    assert audit["tenant_id"] == "tenant-1"


@pytest.mark.parametrize("tool", [NO_REQUIRED, WITH_REQUIRED])
@pytest.mark.parametrize(
    "arguments",
    [*MALFORMED_TEXT.values(), *MALFORMED_RAW.values()],
    ids=[*MALFORMED_TEXT, *MALFORMED_RAW],
)
def test_loop_refuses_a_marked_provider_call_without_running_it(tool, arguments):
    calls = G._extract_provider_tool_calls(_openai_cfg(), _openai_data(tool, arguments))
    fetched, audits = [], []
    _assert_refused(_run(calls, fetched, audits), fetched, audits, tool)


@pytest.mark.parametrize("tool", [NO_REQUIRED, WITH_REQUIRED])
@pytest.mark.parametrize(
    "params", [None, "x", [], 5, ""], ids=["none", "str", "list", "num", "empty"]
)
def test_loop_refuses_explicit_non_object_params(tool, params):
    fetched, audits = [], []
    out = _run([{"id": "e1", "tool": tool, "params": params}], fetched, audits)
    _assert_refused(out, fetched, audits, tool)


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")], ids=str)
def test_a_number_that_json_cannot_carry_is_refused_in_decoded_arguments_too(number):
    """Arguments that arrive as an object, and ``1e999``, which the parser reads as infinity."""
    params = {"field_id": "f-1", "zones": [{"rate": number}]}
    text = '{"field_id": "f-1", "zones": [{"rate": 1e999}]}'
    batches = [
        [{"tool": NO_REQUIRED, "params": params}],
        G._extract_provider_tool_calls(_messages_cfg(), _messages_data(NO_REQUIRED, params)),
        G._extract_provider_tool_calls(_openai_cfg(), _openai_data(NO_REQUIRED, params)),
        G._extract_provider_tool_calls(_openai_cfg(), _openai_data(NO_REQUIRED, text)),
    ]
    for calls in batches:
        fetched, audits = [], []
        _assert_refused(_run(calls, fetched, audits), fetched, audits, NO_REQUIRED)


def test_explicit_call_without_params_key_still_runs_a_tool_without_required_params():
    # ``params?`` stays optional in the explicit contract: an absent key means no arguments.
    fetched, audits = [], []
    out = _run([{"id": "e1", "tool": NO_REQUIRED}], fetched, audits)
    assert out["tool_calls"][0]["outcome"] == "executed"
    assert fetched == [(NO_REQUIRED, {})]


def test_well_formed_empty_object_still_runs_a_tool_without_required_params():
    calls = G._extract_provider_tool_calls(_openai_cfg(), _openai_data(NO_REQUIRED, "{}"))
    fetched, audits = [], []
    out = _run(calls, fetched, audits)
    assert out["tool_calls"][0]["outcome"] == "executed"
    assert fetched == [(NO_REQUIRED, {})]


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self, **kwargs):
        return self._payload


class _MalformedThenAnswer:
    calls: list = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, endpoint, headers=None, json=None):
        self.__class__.calls.append(json)
        if len(self.__class__.calls) == 1:
            return _Resp(_openai_data(NO_REQUIRED, "{not json"))
        return _Resp(
            {"choices": [{"message": {"content": "تعذّر تشغيل الأداة؛ الجواب بلا نتيجتها."}}]}
        )


@pytest.mark.asyncio
async def test_generation_returns_the_refusal_to_the_provider_and_continues(monkeypatch):
    monkeypatch.setenv("AI_GENERATION_ENABLED", "1")
    monkeypatch.setenv("AI_PROVIDER", "openrouter")
    monkeypatch.setenv("AI_MODEL", "provider/model")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    _MalformedThenAnswer.calls = []
    monkeypatch.setattr(G.httpx, "AsyncClient", _MalformedThenAnswer)
    fetched, audits = [], []

    gen = await G.generate(
        "قسّم الحقل",
        "context",
        policy={"data_sharing_level": "redacted_external"},
        allowed_capabilities=CAPS,
        tool_fetcher=lambda name, params: fetched.append(name) or {"ok": True},
        tenant_id="tenant-1",
        audit_saver=audits.append,
        timestamp="2026-12-23T00:00:00Z",
    )

    assert fetched == []
    assert gen is not None and gen.text.startswith("تعذّر")
    (result,) = gen.tool_calls
    assert result["outcome"] == "malformed_tool_call"
    assert result["reason"] == "tool_arguments_malformed"
    assert [a["outcome"] for a in audits] == ["malformed_tool_call"]
    tool_messages = [m for m in _MalformedThenAnswer.calls[1]["messages"] if m["role"] == "tool"]
    assert len(tool_messages) == 1 and "tool_arguments_malformed" in tool_messages[0]["content"]


@pytest.mark.asyncio
async def test_a_messages_call_cut_off_at_max_tokens_is_refused_end_to_end(monkeypatch):
    """Review B4: ``stop_reason: max_tokens`` with ``input: {}`` ran the tool."""
    monkeypatch.setenv("AI_GENERATION_ENABLED", "1")
    monkeypatch.setenv("AI_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_MODEL", "claude-sonnet-4-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    answers = [
        _messages_data(NO_REQUIRED, {}, "max_tokens"),
        {"stop_reason": "end_turn", "content": [{"type": "text", "text": "بلا نتيجة الأداة"}]},
    ]

    class Client(_MalformedThenAnswer):
        async def post(self, endpoint, headers=None, json=None):
            return _Resp(answers.pop(0))

    monkeypatch.setattr(G.httpx, "AsyncClient", Client)
    fetched, audits = [], []
    gen = await _generate(fetched, audits)
    assert fetched == [] and answers == []
    assert gen.tool_calls[0]["reason"] == UNFINISHED
    assert [a["result"]["reason"] for a in audits] == [UNFINISHED]


@pytest.mark.asyncio
async def test_an_answer_nested_beyond_the_parser_leaves_an_audit(monkeypatch):
    monkeypatch.setenv("AI_GENERATION_ENABLED", "1")
    monkeypatch.setenv("AI_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_MODEL", "claude-sonnet-4-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    class TooDeep(_Resp):
        def json(self, **kwargs):
            return json.loads('{"content":' + "[" * 200_000)

    class Client(_MalformedThenAnswer):
        async def post(self, endpoint, headers=None, json=None):
            return TooDeep(None)

    monkeypatch.setattr(G.httpx, "AsyncClient", Client)
    fetched, audits = [], []
    assert await _generate(fetched, audits) is None and fetched == []
    (audit,) = audits
    assert audit["outcome"] == "malformed_tool_call" and audit["tenant_id"] == "tenant-1"


async def _generate(fetched, audits):
    return await G.generate(
        "قسّم الحقل",
        "context",
        policy={"data_sharing_level": "redacted_external"},
        allowed_capabilities=CAPS,
        tool_fetcher=lambda name, params: fetched.append(name) or {"ok": True},
        tenant_id="tenant-1",
        audit_saver=audits.append,
        timestamp="2026-12-23T00:00:00Z",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")], ids=str)
async def test_decoded_nonfinite_messages_input_returns_serializable_refusal(monkeypatch, number):
    monkeypatch.setenv("AI_GENERATION_ENABLED", "1")
    monkeypatch.setenv("AI_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_MODEL", "claude-sonnet-4-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    answers = [
        _messages_data(NO_REQUIRED, {"zones": [{"rate": number}]}),
        {"stop_reason": "end_turn", "content": [{"type": "text", "text": "بلا نتيجة الأداة"}]},
    ]
    sent = []

    class Client(_MalformedThenAnswer):
        async def post(self, endpoint, headers=None, json=None):
            # Real httpx rejects NaN/Infinity when serializing request JSON.
            G.httpx.Request("POST", "https://example.invalid", json=json)
            sent.append(json)
            return _Resp(answers.pop(0))

    monkeypatch.setattr(G.httpx, "AsyncClient", Client)
    fetched, audits = [], []
    gen = await _generate(fetched, audits)
    assert fetched == [] and answers == []
    assert gen is not None and gen.text == "بلا نتيجة الأداة"
    assert gen.tool_calls[0]["reason"] == "tool_arguments_malformed"
    assert [a["result"]["reason"] for a in audits] == ["tool_arguments_malformed"]
    assert len(sent) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        b'{"stop_reason":"tool_use","content":[{"type":"tool_use","id":"a1","name":"generate_productivity_zones","input":{"zone_count":2,"zone_count":9}}]}',
        b'{"stop_reason":"end_turn","stop_reason":"tool_use","content":[{"type":"tool_use","id":"a1","name":"generate_productivity_zones","input":{}}]}',
        b'{"stop_reason":"tool_use","content":[{"type":"tool_use","id":"a1","name":"generate_productivity_zones","input":{},"input":{}}]}',
    ],
    ids=["nested-argument", "ambiguous-stop", "duplicate-input"],
)
async def test_raw_messages_duplicate_keys_fail_closed_and_leave_audit(monkeypatch, raw):
    monkeypatch.setenv("AI_GENERATION_ENABLED", "1")
    monkeypatch.setenv("AI_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_MODEL", "claude-sonnet-4-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    answers = [
        G.httpx.Response(200, content=raw),
        G.httpx.Response(
            200,
            json={
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "answer"}],
            },
        ),
    ]

    class Client(_MalformedThenAnswer):
        async def post(self, endpoint, headers=None, json=None):
            return answers.pop(0)

    monkeypatch.setattr(G.httpx, "AsyncClient", Client)
    fetched, audits = [], []
    assert await _generate(fetched, audits) is None
    assert fetched == [] and len(answers) == 1
    (audit,) = audits
    assert audit["outcome"] == "malformed_tool_call"
    assert audit["tenant_id"] == "tenant-1"
    assert audit["tool"] == "unreadable_provider_answer"


def test_arguments_nested_too_deeply_are_not_echoed_to_the_provider():
    deep: dict = {}
    for _ in range(200):
        deep = {"a": deep}
    call = G._provider_call("a1", NO_REQUIRED, deep, complete=True)
    assert call["params"] == {} and call[G.tool_governance.ARGUMENTS_MALFORMED_MARKER]


@pytest.mark.asyncio
async def test_a_key_given_twice_in_a_later_answer_runs_no_second_tool(monkeypatch):
    monkeypatch.setenv("AI_GENERATION_ENABLED", "1")
    monkeypatch.setenv("AI_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_MODEL", "claude-sonnet-4-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    one = '{"stop_reason":"tool_use","content":[{"type":"tool_use","id":"a1","name":"%s",%s}]}'
    answers = [
        G.httpx.Response(200, content=one % (NO_REQUIRED, '"input":{}')),
        G.httpx.Response(200, content=one % (NO_REQUIRED, '"input":{},"input":{}')),
    ]

    class Client(_MalformedThenAnswer):
        async def post(self, endpoint, headers=None, json=None):
            return answers.pop(0)

    monkeypatch.setattr(G.httpx, "AsyncClient", Client)
    fetched, audits = [], []
    gen = await _generate(fetched, audits)
    assert len(fetched) == 1 and answers == []
    assert gen is not None and not gen.text and gen.stop_reason == "provider_error"
    assert audits[-1]["outcome"] == "malformed_tool_call"
