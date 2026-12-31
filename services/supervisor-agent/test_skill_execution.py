"""Exercise the real supervisor routes, contract checks and diagnostic history."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
import main  # noqa: E402
from circuit_breaker import CircuitOpenError  # noqa: E402
from mcp_client import MCPProtocolError  # noqa: E402
from skills.remote_sensing_skill import _satellite_receipts  # noqa: E402
from tool_contracts import (  # noqa: E402
    ExecutionJournal,
    SideEffectClass,
    ToolContract,
    ToolRegistry,
)


@pytest.fixture
def session(monkeypatch):
    identity = {"sub": "actor", "tenant_id": "farm-a", "_mcp_bearer": "private-credential"}
    monkeypatch.setattr(main, "_execution_journal", ExecutionJournal())
    monkeypatch.setitem(main.app.dependency_overrides, main._get_current_user, lambda: identity)
    with TestClient(main.app) as client:
        yield client, identity


def query(client):
    return client.post(
        "/v1/agent/query",
        json={
            "query": "كم سعر القمح؟",
            "user_id": "not-actor",
            "tenant_id": "farm-b",
            "context": {
                "crop": "wheat",
                "market": "sanaa",
                "actor_capabilities": ["actuator.pump.control"],
            },
        },
    )


def test_registered_skill_is_replayed_only_in_its_verified_tenant(session, monkeypatch):
    client, identity = session

    async def execute(**kwargs):
        assert kwargs["user_id"] == "actor" and kwargs["tenant_id"] == "farm-a"
        assert main.mcp_client.token == identity["_mcp_bearer"]
        return {
            "type": "price_current",
            "response": "سعر تجريبي",
            "structured": {"sample_count": 2},
        }

    monkeypatch.setattr(main.skill_libraries["market"], "execute", execute)
    result = query(client)
    assert result.status_code == 200
    body = result.json()
    assert body["intent_confidence"] > 0 and body["confidence"] == 0
    (invocation,) = body["invocation_ids"]
    uri = f"/v1/agent/journal/{invocation}"
    journal = client.get(uri)
    assert journal.status_code == 200
    start, finish = journal.json()["entries"]
    assert [start["event"], finish["event"]] == ["start", "complete"]
    assert start["tool_id"] == finish["tool_id"] == "skill.market"
    assert start["tenant_id"] == finish["tenant_id"] == "farm-a"
    assert start["payload"]["actor_capabilities"] == ["agent.authenticated"]
    assert finish["payload"]["success"] is True
    assert finish["payload"]["output_hash"]
    assert "private-credential" not in journal.text and "wheat" not in journal.text
    assert client.get("/v1/agent/actuator-audit").status_code == 403
    identity["role"] = "admin"
    audit = client.get("/v1/agent/actuator-audit").json()
    assert audit["actuator_execution_enabled"] is False
    assert audit["total"] == 0
    identity["tenant_id"] = "farm-b"
    assert client.get(uri).status_code == 404
    identity.pop("tenant_id")
    assert client.get(uri).status_code == 401
    assert client.get("/v1/agent/actuator-audit").status_code == 401


def test_denied_contract_prevents_direct_skill_execution(session, monkeypatch):
    client, _ = session
    contract = main._tool_registry.get_contract("skill.market")
    monkeypatch.setitem(
        main._tool_registry._contracts,
        "skill.market",
        replace(contract, required_capabilities=["actuator.pump.control"]),
    )
    calls = []

    async def execute(**kwargs):
        calls.append(kwargs)
        return {"response": "must not run"}

    monkeypatch.setattr(main.skill_libraries["market"], "execute", execute)
    body = query(client).json()
    assert not calls and body["structured_data"]["status"] == "degraded"
    (invocation,) = body["invocation_ids"]
    (entry,) = client.get(f"/v1/agent/journal/{invocation}").json()["entries"]
    assert entry["event"] == "denial" and entry["tenant_id"] == "farm-a"


@pytest.mark.parametrize("failure", ["timeout", "protocol", "bad-output"])
def test_failures_are_scoped_redacted_and_keep_intent_separate(session, monkeypatch, failure):
    client, _ = session

    async def execute(**kwargs):
        if failure == "timeout":
            await asyncio.sleep(2)
        if failure == "protocol":
            raise MCPProtocolError("private-credential")
        return ["invalid result"]

    contract = main._tool_registry.get_contract("skill.market")
    if failure == "timeout":
        monkeypatch.setitem(
            main._tool_registry._contracts, "skill.market", replace(contract, timeout_ms=10)
        )
    monkeypatch.setattr(main.skill_libraries["market"], "execute", execute)
    res = query(client)
    body = res.json()
    assert body["structured_data"]["reason"] == (
        "timeout" if failure == "timeout" else "protocol_error"
    )
    assert body["intent_confidence"] > 0 and body["confidence"] == 0
    assert not body["sources"] and not body["actions_triggered"]
    (invocation,) = body["invocation_ids"]
    replay = client.get(f"/v1/agent/journal/{invocation}")
    _, finish = replay.json()["entries"]
    assert not finish["payload"]["success"]
    assert finish["payload"]["timed_out"] is (failure == "timeout")
    assert "private-credential" not in res.text + replay.text


def test_failed_parallel_call_cancels_siblings_and_finishes_all_entries(session, monkeypatch):
    client, _ = session
    stopped = []

    async def bound(*_args):
        return {"query": "optimize", "context": {}, "objectives": ["balanced"], "field_id": "f1"}

    async def fail(**kwargs):
        await asyncio.sleep(0)
        raise MCPProtocolError("not public")

    async def wait(**kwargs):
        try:
            await asyncio.sleep(5)
        finally:
            stopped.append(kwargs["intent"])

    monkeypatch.setattr(main, "_bound_skill_kwargs", bound)
    for name in ("crop_model", "remote_sensing", "market"):
        monkeypatch.setattr(
            main.skill_libraries[name], "execute", fail if name == "market" else wait
        )
    response = client.post(
        "/v1/agent/optimize",
        json={"query": "optimize", "field_id": "f1", "tenant_id": "b", "user_id": "x"},
    )
    body = response.json()
    assert body["structured_data"]["reason"] == "protocol_error"
    assert sorted(stopped) == ["full_analysis", "simulate_current"]
    assert len(set(body["invocation_ids"])) == 3
    for invocation in body["invocation_ids"]:
        start, finish = client.get(f"/v1/agent/journal/{invocation}").json()["entries"]
        assert start["tool_id"] == finish["tool_id"]
        assert finish["event"] == "complete" and not finish["payload"]["success"]


def test_eviction_is_per_invocation_and_results_are_defensive_copies():
    async def run():
        journal = ExecutionJournal(max_invocations=1)
        for key in ("slow", "current"):
            await journal.record_start(
                key,
                "skill.market",
                {"context": {"_platform_bearer": "private-credential"}},
                ["agent.authenticated"],
                "farm-a",
                "1",
            )
        await journal.record_complete("slow", True)
        await journal.record_complete("current", True)
        events = await journal.get_entries()
        assert len(events) == 2 and not await journal.replay("slow")
        events[0].payload["actor_capabilities"].clear()
        current = await journal.replay("current")
        assert current[0].payload["actor_capabilities"] == ["agent.authenticated"]
        assert "private-credential" not in json.dumps(current[0].payload)

    asyncio.run(run())


def envelope(data):
    return {"content": [{"type": "text", "text": json.dumps(data)}]}


@pytest.mark.parametrize("question", ["كيف حال حقل القمح؟", "ما هو NDVI لحقلي اليوم؟"])
def test_scoped_dated_observation_through_api(session, monkeypatch, question):
    client, _ = session
    monkeypatch.delenv("BRAIN_DIRECT_SATELLITE_FETCH_ENABLED", raising=False)
    observation = {
        "date": "2026-05-18T08:30:00Z",
        "field_id": "f1",
        "tenant_id": "farm-a",
        "index": "ndvi",
        "real_data": True,
        "quality_gate_passed": True,
        "source": "raster-service",
        "mean": 0.71,
        "scene_id": "scene-7",
        "debug": "private-credential",
    }

    async def external(*args, **kwargs):
        return None

    async def no_extra_reads(*args, **kwargs):
        return {}, {}

    async def read(server, tool, arguments):
        assert (server, tool) == ("sentinel-hub", "read_indicator_observation")
        assert arguments == {
            "field_id": "f1",
            "tenant_id": "farm-a",
            "index": "ndvi",
            "date": "2026-05-18",
        }
        return envelope(observation)

    monkeypatch.setattr(main, "_fetch_field_state", external)
    monkeypatch.setattr(main, "_resolve_server_facts", no_extra_reads)
    monkeypatch.setattr(main.mcp_client, "call_tool", read)
    request = {
        "query": question,
        "user_id": "x",
        "tenant_id": "b",
        "field_id": "f1",
        "context": {"date": "2026-05-18"},
    }
    response = client.post("/v1/agent/query", json=request)
    body = response.json()
    assert response.status_code == 200 and body["intent_confidence"] > 0
    assert body["sources"] == ["raster-service / NDVI"]
    assert "2026-05-18" in body["response_ar"] and body["structured_data"]["mean"] == 0.71
    assert ("فتأكّد أنّه الحقل الذي تقصده" in body["response_ar"]) is ("NDVI" not in question)
    assert body["structured_data"]["requires_field_verification"] and not body["actions_triggered"]
    assert "private-credential" not in response.text
    observation["tenant_id"] = "farm-b"
    denied = client.post("/v1/agent/query", json=request).json()
    assert (
        not denied["sources"]
        and not denied["structured_data"]
        and "0.71" not in denied["response_ar"]
    )


@pytest.mark.parametrize(
    "mismatch",
    [
        {"date": "2026-05-17"},
        {"date": "2026-05-18Tnot-a-time"},
        {"date": "2026-05-17T08:00:00Z"},
        {"date": None},
        {"quality_gate_passed": None},
        {"quality_gate_passed": False},
        {"field_id": "f2"},
        {"estimated": True},
        {"source": None},
        {"real_data": False},
        {"index": "other"},
        {"mean": True},
        {"tenant_id": "farm-b"},
        {"date": "20260518"},
    ],
)
def test_unverified_overview_never_claims_an_observation(session, monkeypatch, mismatch):
    monkeypatch.delenv("BRAIN_DIRECT_SATELLITE_FETCH_ENABLED", raising=False)

    async def read(server, tool, arguments):
        return envelope(
            {
                **arguments,
                "real_data": True,
                "quality_gate_passed": True,
                "source": "raster-service",
                "mean": 0.7,
                **mismatch,
            }
        )

    monkeypatch.setattr(main.mcp_client, "call_tool", read)
    answer = asyncio.run(
        main.skill_libraries["remote_sensing"].execute(
            "full_analysis", field_id="f1", tenant_id="farm-a", context={"date": "2026-05-18"}
        )
    )
    assert answer["type"] == "error" and not answer.get("sources")


def test_opt_in_satellite_fetch_reports_only_successful_receipts(session, monkeypatch):
    monkeypatch.setenv("BRAIN_DIRECT_SATELLITE_FETCH_ENABLED", "true")
    results = [{"status": "failed", "error": "private-credential"}]

    asked = []

    async def parallel(calls):
        assert len(calls) == 2
        asked.extend(call["args"]["date_range"].split("/") for call in calls)
        return results

    monkeypatch.setattr(main.mcp_client, "call_tools_parallel", parallel)

    def fetch(field_id="f1", tenant_id="farm-a"):
        return asyncio.run(
            main.skill_libraries["remote_sensing"].execute(
                "full_analysis", field_id=field_id, tenant_id=tenant_id
            )
        )

    assert fetch(field_id=None)["type"] == fetch(tenant_id="")["type"] == "error" and not asked
    nothing = fetch()
    assert nothing["type"] == "error" and not nothing["sources"]
    for start, end in asked:
        assert date.fromisoformat(end) - date.fromisoformat(start) == timedelta(days=30)
    results.append(
        {
            "tool": "fetch_sentinel2_l2a",
            "status": "success",
            "result": envelope(
                {
                    "source": "Sentinel-2 L2A",
                    "status": "success",
                    "data_size_bytes": 512,
                    "debug": "private-credential",
                }
            ),
        }
    )
    body = fetch()
    assert body["sources"] == ["Sentinel-2 L2A"] and body["structured"]["partial"]
    assert "private-credential" not in str(body)


@pytest.mark.parametrize(
    "bad",
    [
        {"price_usd": 0},
        {"price_usd": -1},
        {"currency": "EUR"},
        {"updated": "20260518"},
        {"sample_count": True},
        {"sample_count": -1},
        {"sample_count": 1.5},
        {"market": "aden"},
        {"crop": "coffee"},
        {"tenant_id": "farm-b"},
        {"price_usd": 10**400},
        {"unit": "kg"},
        {"updated": "2026-02-29"},
        {"updated": "2999-01-01"},
    ],
)
def test_market_rejects_unverifiable_observations(session, monkeypatch, bad):
    client, _ = session

    async def read(*args):
        return envelope(
            {
                "price_usd": 15.0,
                "currency": "USD",
                "sample_count": 3,
                "updated": "2026-05-18",
                **bad,
            }
        )

    monkeypatch.setattr(main.mcp_client, "call_tool", read)
    data = query(client).json()
    assert data["structured_data"]["reason"] == "market_observations_unavailable"
    assert not data["sources"] and data["intent_confidence"] > 0


def test_market_history_uses_requested_market_and_never_invents_a_forecast(session, monkeypatch):
    client, _ = session
    calls = []
    record = {"date": "2026-05-18", "price_usd": 8.0, "debug": "private-credential"}

    async def read(server, tool, arguments):
        calls.append(arguments)
        assert (server, tool) == ("market", "get_price_trend")
        return envelope(
            {
                "current_price_usd": 8.0,
                "currency": "USD",
                "observation_count": 1,
                "updated": "2026-05-18",
                "period_start": "2026-05-18",
                "trend_data": [record],
                "price_yer_kg": 99,
                "forecast_available": True,
            }
        )

    monkeypatch.setattr(main.mcp_client, "call_tool", read)
    payload = {
        "query": "ما سعر القمح الشهر القادم؟",
        "tenant_id": "a",
        "user_id": "u",
        "context": {"crop": "wheat"},
    }
    assert (
        client.post("/v1/agent/query", json=payload).json()["structured_data"]["reason"]
        == "market_required"
    )
    assert not calls
    payload["context"]["market"] = "aden"
    result = client.post("/v1/agent/query", json=payload)
    assert calls == [payload["context"]]
    history = result.json()["structured_data"]
    assert not history["forecast_available"] and "price_yer_kg" not in history
    assert history["market"] == "aden" and "private-credential" not in result.text
    record["price_usd"] = 100
    assert not client.post("/v1/agent/query", json=payload).json()["sources"]


@pytest.mark.parametrize("best", [-1, 0])
@pytest.mark.parametrize("preferences", [[], ["unknown"], ["balanced"]])
def test_balanced_utility_prefers_smaller_losses_without_dividing_by_zero(best, preferences):
    options = [
        {"profit_yer_ha": profit, "water_mm": 0, "yield_kg_ha": 10} for profit in (-100, best)
    ]
    assert main._select_balanced(options, preferences) == options[1]


@pytest.mark.parametrize(
    ("total_cost", "irrigation"),
    [(100_000, 0.8), (600_000, 1.2)],
    ids=["good margin saves water", "thin margin needs the yield"],
)
def test_balanced_choice_weighs_water_against_what_it_earns(total_cost, irrigation):
    plan = {"status": "costed", "best": {"total_cost": total_cost, "price_per_kg": 250.0}}
    simulation = {"yield_kg_ha": 2500.0, "total_water_mm": 400.0}
    front = main._pareto_optimal(
        main._generate_scenarios({}, simulation, {"price_yer_kg": 250.0}, plan), ["balanced"]
    )
    assert main._select_balanced(front, ["balanced"])["irrigation_mult"] == irrigation


def test_balanced_choice_survives_no_yield_and_counts_yield():
    def option(crop_yield, profit, water):
        return {"yield_kg_ha": crop_yield, "profit_yer_ha": profit, "water_mm": water}

    dry, wet = option(0, 0, 100), option(0, 0, 200)
    assert main._select_balanced([wet, dry], ["balanced"]) == dry
    low, high = option(1000, 100, 100), option(3000, 100, 100)
    assert main._select_balanced([low, high], ["balanced"]) == high


def test_the_first_known_goal_decides_when_several_are_asked():
    def option(crop_yield, profit, water):
        return {"yield_kg_ha": crop_yield, "profit_yer_ha": profit, "water_mm": water}

    saving, wettest = option(2800, 900, 300), option(3000, 1000, 500)
    front = [saving, wettest]
    assert main._select_balanced(front, ["balanced", "max_yield"]) == saving
    assert main._select_balanced(front, ["max_yield", "balanced"]) == wettest
    assert main._select_balanced(front, ["unknown", "min_water", "max_yield"]) == saving


@pytest.mark.parametrize(
    ("price", "reason", "failure"),
    [
        (250.0, None, MCPProtocolError("no observation")),
        (250.0, None, httpx.ReadTimeout("slow")),
        (250.0, None, TimeoutError()),
        (250.0, None, CircuitOpenError("open")),
        (None, "market_price_unavailable", MCPProtocolError("no observation")),
    ],
)
def test_options_are_compared_without_a_satellite_image(
    session, monkeypatch, price, reason, failure
):
    client, _ = session

    async def bound(*_args):
        return {"query": "optimize", "context": {}, "objectives": ["balanced"], "field_id": "f1"}

    async def no_image(**kwargs):
        raise failure

    def answer(result):
        async def execute(**kwargs):
            return result

        return execute

    async def economics(*_args):
        best = {"total_cost": 100_000, "price_per_kg": price}
        return {"status": "costed", "best": best, "source": "agriai"}

    seen = []

    async def validate(recommended, rs, *_args, **_kwargs):
        seen.append(rs)
        return {"allowed": True}

    monkeypatch.setattr(main, "_bound_skill_kwargs", bound)
    monkeypatch.setattr(main, "_plan_economics", economics)
    monkeypatch.setattr(main, "_validate_via_guardrails", validate)
    simulation = {"type": "crop_simulation", "yield_kg_ha": 2500.0, "total_water_mm": 400.0}
    for name, execute in (
        ("remote_sensing", no_image),
        ("crop_model", answer(simulation)),
        ("market", answer({"price_yer_kg": price} if price else {"type": "market_price"})),
    ):
        monkeypatch.setattr(main.skill_libraries[name], "execute", execute)
    body = client.post(
        "/v1/agent/optimize",
        json={"query": "optimize", "field_id": "f1", "tenant_id": "b", "user_id": "x"},
    ).json()
    if reason:
        assert body["structured_data"]["reason"] == reason
        return
    assert body["recommended"]["irrigation_mult"] == 0.8
    assert body["sources"] == ["agriai"]
    assert seen == [{}], "the guardrails request must not claim an image"


@pytest.mark.parametrize(
    ("cost", "price", "crop_yield"),
    [(-10, 20, 5), (10, 21, 5), (10, 20, 1e308), (10**400, 20, 5), (10, 20, False)],
)
def test_no_economic_scenarios_from_invalid_or_inconsistent_inputs(cost, price, crop_yield):
    plan = {"status": "costed", "best": {"total_cost": cost, "price_per_kg": price}}
    simulation = {"yield_kg_ha": crop_yield, "total_water_mm": 10}
    assert not main._generate_scenarios({}, simulation, {"price_yer_kg": 20}, plan)


def test_api_rejects_oversized_query_before_routing(session):
    client, _ = session
    payload = {"query": "صحة " * 50000, "tenant_id": "farm-a", "user_id": "actor"}
    assert client.post("/v1/agent/query", json=payload).status_code == 422
    assert not asyncio.run(main._execution_journal.get_entries())


@pytest.mark.parametrize(
    ("status", "category", "phrase"),
    [
        (401, "authentication_error", "التحقق من هويتك"),
        (403, "access_denied", "صلاحيات"),
        (424, "observation_unavailable", "بيانات موثقة"),
        (429, "rate_limited", "الحد المسموح"),
        (503, "http_error", "خدمة البيانات"),
    ],
)
def test_http_denial_and_unavailable_observations_are_distinct(
    session, monkeypatch, status, category, phrase
):
    client, _ = session

    async def read(*args):
        request = httpx.Request("POST", "https://example.invalid/private-credential")
        httpx.Response(status, request=request).raise_for_status()

    monkeypatch.setattr(main.mcp_client, "call_tool", read)
    result = query(client)
    body = result.json()
    assert body["structured_data"]["reason"] == category
    assert phrase in body["response_ar"] and not body["sources"]
    assert body["confidence"] == 0 and not body["actions_triggered"]
    assert "private-credential" not in result.text


def test_scene_day_matches_raster_utc_across_midnight():
    from skills.remote_sensing_skill import _acquisition_day

    assert _acquisition_day("2026-05-19T01:30:00+03:00") == "2026-05-18"
    assert _acquisition_day("2026-05-18T21:00:00") == "2026-05-18"
    assert _acquisition_day("2026-05-18T26:30:00Z") is None


_INPUT = {
    "intent": "price_current",
    "query": "q",
    "context": {},
    "user_id": "actor",
    "tenant_id": "farm-a",
    "objectives": [],
}


def _tool(implementation):
    registry = ToolRegistry()
    schema = main._tool_registry.get_contract("skill.market").input_schema
    registry.register(
        ToolContract("t", "1.0.0", "d", schema, {"type": "object"}, SideEffectClass.EXTERNAL_API),
        implementation,
    )
    return registry


@pytest.mark.parametrize(
    "bad",
    [
        {"tenant_id": "farm-b"},
        {"user_id": "   "},
        {"context": ["x"]},
        {"objectives": "profit"},
    ],
)
def test_malformed_or_foreign_input_is_refused_and_recorded(bad):
    ran = []

    async def implementation(**kwargs):
        await asyncio.sleep(0.05)  # well inside the limit of 5000 milliseconds
        ran.append(kwargs)
        return {}

    async def run():
        registry, journal = _tool(implementation), ExecutionJournal()
        good = await registry.invoke("t", _INPUT, set(), tenant_id="farm-a", journal=journal)
        refused = await registry.invoke(
            "t", {**_INPUT, **bad}, set(), tenant_id="farm-a", journal=journal
        )
        return good, refused, await journal.replay(refused.invocation_id)

    good, refused, entries = asyncio.run(run())
    assert good.success and not refused.success and ran == [_INPUT]
    assert [(e.event, e.payload["reason"]) for e in entries] == [("denial", "invalid_input")]
    assert entries[0].tenant_id == "farm-a"  # the verified farm, not the one it named


def test_an_unregistered_tool_leaves_a_denial():
    async def run():
        journal = ExecutionJournal()
        answer = await ToolRegistry().invoke("t", _INPUT, set(), tenant_id="a", journal=journal)
        assert not answer.success
        return await journal.replay(answer.invocation_id)

    assert [e.payload["reason"] for e in asyncio.run(run())] == ["unregistered"]


def test_cancelling_the_caller_cancels_the_tool_and_is_not_swallowed():
    async def run():
        started = asyncio.Event()

        async def implementation(**_kwargs):
            started.set()
            await asyncio.Future()

        journal, trace = ExecutionJournal(), []
        task = asyncio.create_task(
            _tool(implementation).invoke(
                "t", _INPUT, set(), tenant_id="farm-a", journal=journal, trace=trace
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await journal.replay(trace[0])

    _, finish = asyncio.run(run())
    assert finish.payload["success"] is False


def test_the_journal_keeps_one_ending_per_invocation_and_no_context():
    async def run():
        journal = ExecutionJournal()

        async def start(name, tenant="a", **more):
            await journal.record_start(name, "t", {"x": 1, **more}, ["c"], tenant, "1")

        await start("one", context={"secret": 1})
        await start("two", context={"secret": 2})
        await journal.record_complete("one", True)
        await journal.record_complete("one", False)
        await journal.record_denial("refused", "t", "x", "a")
        await journal.record_complete("refused", True)
        with pytest.raises(ValueError, match="duplicate invocation"):
            await start("one", tenant="b")
        (await journal.replay("two"))[0].payload["actor_capabilities"].append("added")
        return [await journal.replay(name) for name in ("one", "two", "refused")]

    one, two, refused = asyncio.run(run())
    assert [e.event for e in one] == ["start", "complete"] and one[1].payload["success"] is True
    assert {e.tenant_id for e in one} == {"a"}
    assert [e.event for e in refused] == ["denial"]
    # The bound context carries a credential: it must not even change the digest.
    assert one[0].payload["input_hash"] == two[0].payload["input_hash"]
    assert two[0].payload["actor_capabilities"] == ["c"]
    with pytest.raises(ValueError, match="max_invocations"):
        ExecutionJournal(0)


def test_a_skill_runs_only_for_a_caller_with_a_verified_token(monkeypatch):
    ran = []

    async def execute(**kwargs):
        ran.append((kwargs["tenant_id"], kwargs["user_id"], kwargs["intent"]))
        return {"type": "price_current"}

    monkeypatch.setattr(main, "_execution_journal", ExecutionJournal())
    monkeypatch.setattr(main.skill_libraries["market"], "execute", execute)
    # An owner may take many seconds to answer; the limit is in milliseconds.
    assert main._tool_registry.get_contract("skill.market").timeout_ms >= 30_000
    caller = {"sub": "actor", "tenant_id": "farm-a", "_mcp_bearer": "token"}
    named = {**_INPUT, "tenant_id": "farm-b", "user_id": "other"}
    named.pop("intent")

    def ask(user):
        return asyncio.run(main._invoke_skill("market", "price_current", user, [], **named))

    for missing in ("_mcp_bearer", "sub", "tenant_id"):
        with pytest.raises(MCPProtocolError):
            ask({**caller, missing: None})
    assert not ran
    ask(caller)
    assert ran == [("farm-a", "actor", "price_current")]


def test_the_valve_log_shows_the_managers_own_farm_only(session):
    client, identity = session
    identity["role"] = "admin"
    tool = main._tool_registry.list_by_side_effect(SideEffectClass.ACTUATOR)[0]
    for name, tenant in (("mine", "farm-a"), ("theirs", "farm-b")):
        asyncio.run(main._execution_journal.record_denial(name, tool, "x", tenant))
    body = client.get("/v1/agent/actuator-audit").json()
    assert body["total"] == 1
    assert [e["invocation_id"] for e in body["entries"]] == ["mine"]


def _market(monkeypatch, intent, data, **more):
    async def read(*_args):
        return {**envelope(data), **more}

    monkeypatch.setattr(main.mcp_client, "call_tool", read)
    answer = asyncio.run(
        main.skill_libraries["market"].execute(
            intent, tenant_id="farm-a", context={"crop": "wheat", "market": "sanaa"}
        )
    )
    return answer["structured"]


def test_a_price_is_named_a_weekly_mean_only_when_its_owner_says_so(monkeypatch):
    price = {
        "price_usd": 2.5,
        "currency": "USD",
        "sample_count": 3,
        "updated": "2026-05-18",
        "aggregation": "mean_last_7_days",
    }
    assert _market(monkeypatch, "price_current", price)["aggregation"] == "mean_last_7_days"
    other = _market(monkeypatch, "price_current", {**price, "aggregation": "median"})
    assert other["price_usd"] == 2.5 and "aggregation" not in other
    for refused in (
        _market(monkeypatch, "price_current", price, isError=True),
        _market(monkeypatch, "price_current", {**price, "error": "stale"}),
    ):
        assert refused["reason"] == "market_observations_unavailable"


def _days(*numbers):
    return [{"date": f"2026-05-{n:02d}", "price_usd": 2.5} for n in numbers]


@pytest.mark.parametrize(
    "bad",
    [
        {"trend_data": _days(18, 17), "period_start": "2026-05-17"},
        {"trend_data": _days(18, 18, 16)},
        {"trend_data": _days(18, 16, 17), "period_start": "2026-05-17"},
        {"updated": "2026-05-19"},
        {
            "trend_data": _days(18, 17, 16, 15, 14, 13, 12),
            "observation_count": 9,
            "period_start": "2026-05-14",
        },
        {"period_start": "2026-05-15"},
        {"trend_data": _days(18), "observation_count": 1, "period_start": "2026-05-18"},
        {"historical_change_pct": True},
    ],
    ids=[
        "fewer-points-than-counted",
        "one-day-twice",
        "out-of-order",
        "last-day-is-not-the-update",
        "point-before-the-period",
        "period-starts-before-the-points",
        "change-from-one-point",
        "change-is-not-a-number",
    ],
)
def test_an_inconsistent_price_history_is_not_shown(monkeypatch, bad):
    history = {
        "current_price_usd": 2.5,
        "currency": "USD",
        "observation_count": 3,
        "updated": "2026-05-18",
        "period_start": "2026-05-16",
        "trend_data": _days(18, 17, 16),
        "historical_change_pct": 0.0,
    }
    assert _market(monkeypatch, "price_forecast", history)["current_price_usd"] == 2.5
    refused = _market(monkeypatch, "price_forecast", {**history, **bad})
    assert refused["reason"] == "market_observations_unavailable"


@pytest.mark.parametrize("change", [-40, 25.01, None, True, "25", 25.0])
def test_change_must_agree_with_endpoints(monkeypatch, change):
    history = {
        "currency": "USD",
        "current_price_usd": 10,
        "period_start": "2026-05-13",
        "updated": "2026-05-15",
        "observation_count": 2,
        "historical_change_pct": change,
        "trend_data": [
            {"date": "2026-05-15", "price_usd": 10},
            {"date": "2026-05-13", "price_usd": 8},
        ],
    }
    observed = _market(monkeypatch, "price_forecast", history)
    if change == 25.0:
        assert observed["historical_change_pct"] == 25.0
    else:
        assert observed["reason"] == "market_observations_unavailable"


@pytest.mark.parametrize(
    "extra",
    [
        {"period_start": "2026-05-09"},
        {"period_start": "2026-05-06", "observation_count": 10},
        {"period_start_price_usd": None},
        {"period_start_price_usd": 0},
        {"historical_change_pct": -40.0},
        {"period_start": "2026-04-14"},
        {},
    ],
)
def test_truncated_price_history_requires_room_and_a_matching_baseline(monkeypatch, extra):
    history = {
        "currency": "USD",
        "current_price_usd": 2.5,
        "period_start": "2026-05-08",
        "updated": "2026-05-15",
        "period_start_price_usd": 3.0,
        "observation_count": 8,
        "historical_change_pct": -16.67,
        "trend_data": _days(15, 14, 13, 12, 11, 10, 9),
    }
    if "observation_count" in extra:
        # The entire period can hold ten days, but the hidden prefix cannot
        # hold three if the seven newest points already span eight days.
        history["trend_data"] = _days(15, 14, 13, 12, 11, 10, 8)
    observed = _market(monkeypatch, "price_forecast", {**history, **extra})
    if extra:
        assert observed["reason"] == "market_observations_unavailable"
    else:
        assert observed["historical_change_pct"] == -16.67
        assert observed["period_start_price_usd"] == 3.0


def _ndvi(monkeypatch, intent="ndvi", context=None, drop=None, refused=False, **change):
    calls = []
    data = {
        "date": "2026-05-18",
        "field_id": "f1",
        "tenant_id": "farm-a",
        "index": "ndvi",
        "real_data": True,
        "quality_gate_passed": True,
        "source": "raster-service",
        "mean": 0.7,
        **change,
    }
    data.pop(drop, None)

    async def read(*args):
        calls.append(args)
        return {**envelope(data), "isError": refused}

    monkeypatch.delenv("BRAIN_DIRECT_SATELLITE_FETCH_ENABLED", raising=False)
    monkeypatch.setattr(main.mcp_client, "call_tool", read)
    answer = asyncio.run(
        main.skill_libraries["remote_sensing"].execute(
            intent,
            field_id="f1",
            tenant_id="farm-a",
            context=context,
        )
    )
    if answer["type"] == "ndvi_report":
        # The day of the image itself, never the word or the day that was asked for.
        assert answer["structured"]["acquisition_date"] == data.get("date")
        # A question after «the wheat field» gets the chosen field, and the answer says so.
        note = answer["observation_note"]
        assert "قبل أيّ قرار." in note
        assert ("ولم يُتحقّق من محصوله هنا؛ فتأكّد أنّه الحقل الذي تقصده." in note) is (
            intent == "full_analysis"
        )
    return answer["type"], [call[2]["date"] for call in calls]


@pytest.mark.parametrize("asked", ["20260518", "yesterday", "tomorrow", 0, False, []])
def test_an_impossible_day_is_refused_before_the_image_is_asked_for(monkeypatch, asked):
    if asked == "tomorrow":
        asked = (datetime.now(UTC) + timedelta(days=1)).date().isoformat()
    assert _ndvi(monkeypatch, context={"date": "2026-05-18"}) == ("ndvi_report", ["2026-05-18"])
    assert _ndvi(monkeypatch, context={"date": asked}) == ("error", [])


@pytest.mark.parametrize("context", [None, {}, {"date": None}, {"date": ""}, {"date": "latest"}])
def test_a_question_without_a_day_reads_the_latest_image(monkeypatch, context):
    assert _ndvi(monkeypatch, context=context) == ("ndvi_report", ["latest"])


def test_a_reading_the_image_service_marked_as_failed_is_not_shown(monkeypatch):
    assert _ndvi(monkeypatch, refused=True)[0] == "error"


def test_an_image_with_an_impossible_day_is_not_shown(monkeypatch):
    later = datetime.now(UTC) + timedelta(hours=1)
    for day in ((date.today() + timedelta(days=2)).isoformat(), later.isoformat(), "20260518"):
        assert _ndvi(monkeypatch, date=day)[0] == "error", day


@pytest.mark.parametrize(
    "missing",
    ["date", "field_id", "tenant_id", "index", "real_data", "quality_gate_passed", "source"],
)
def test_the_overview_needs_every_mark_of_the_image(monkeypatch, missing):
    assert _ndvi(monkeypatch, "full_analysis")[0] == "ndvi_report"
    assert _ndvi(monkeypatch, "full_analysis", drop=missing)[0] == "error"


def test_only_a_successful_download_of_the_named_satellite_counts():
    def count(status="success", refused=False, **change):
        data = {"status": "success", "source": "Sentinel-2 L2A", "data_size_bytes": 10, **change}
        result = {**envelope(data), "isError": refused}
        call = {"tool": "fetch_sentinel2_l2a", "status": status, "result": result}
        return len(_satellite_receipts([call]))

    assert count() == 1
    assert count("failed") == count(refused=True) == 0
    assert count(data_size_bytes=0) == count(data_size_bytes=-1) == 0
    assert count(source="Sentinel-1 GRD") == 0


def _optimize(client, monkeypatch, skill, scenarios):
    async def bound(*_args):
        return {"query": "q", "context": {}, "objectives": ["balanced"], "field_id": "f1"}

    async def plan(*_args):
        return {"status": "costed", "source": "agriai plan", "best": {}}

    async def allowed(*_args, **_kwargs):
        return {"allowed": True, "requires_human_approval": False}

    for name, value in {
        "_invoke_skill": skill,
        "_bound_skill_kwargs": bound,
        "_optimization_inputs_gap": lambda *_: None,
        "_observed_price_yer_kg": lambda *_: 1.0,
        "_plan_economics": plan,
        "_validate_via_guardrails": allowed,
        "_generate_scenarios": lambda *_: scenarios,
    }.items():
        monkeypatch.setattr(main, name, value)
    response = client.post(
        "/v1/agent/optimize",
        json={"query": "q", "field_id": "f1", "tenant_id": "x", "user_id": "x"},
    )
    assert response.status_code == 200
    return response.json()


_SCENARIO = {"yield_kg_ha": 100, "profit_yer_ha": 50, "water_mm": 300, "carbon_kg": 1}


def test_options_name_each_real_source_once_and_the_cost_plan(session, monkeypatch):
    async def skill(domain, *_args, **_kwargs):
        return {"sources": ["image", "image", " ", 3] if domain == "remote_sensing" else ["model"]}

    body = _optimize(session[0], monkeypatch, skill, [_SCENARIO])
    assert body["sources"] == ["image", "model", "agriai plan"]


def test_no_consistent_option_is_a_named_refusal(session, monkeypatch):
    async def skill(*_args, **_kwargs):
        return {"sources": ["model"]}

    body = _optimize(session[0], monkeypatch, skill, [])
    assert body["structured_data"]["reason"] == "economics_inconsistent"
    assert "recommended" not in body


def test_a_failed_skill_stops_the_others_before_the_answer(session, monkeypatch):
    stopped, seen_at_answer = [], []

    async def skill(domain, *_args, **_kwargs):
        if domain == "market":
            await asyncio.sleep(0)
            raise MCPProtocolError("x")
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            stopped.append(domain)
            raise

    answer = main._degraded_response

    def answered(*args, **kwargs):
        seen_at_answer.extend(sorted(stopped))
        return answer(*args, **kwargs)

    monkeypatch.setattr(main, "_degraded_response", answered)
    body = _optimize(session[0], monkeypatch, skill, [_SCENARIO])
    assert body["structured_data"]["reason"] == "protocol_error"
    assert seen_at_answer == ["crop_model", "remote_sensing"]
