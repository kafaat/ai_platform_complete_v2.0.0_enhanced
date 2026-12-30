"""Exercise the real supervisor routes, contract checks and diagnostic history."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
import main  # noqa: E402
from circuit_breaker import CircuitOpenError  # noqa: E402
from mcp_client import MCPProtocolError  # noqa: E402
from tool_contracts import ExecutionJournal  # noqa: E402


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


@pytest.mark.parametrize("question", ["كيف حال حقلي اليوم؟", "ما هو NDVI لحقلي اليوم؟"])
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

    async def parallel(calls):
        assert len(calls) == 2
        return results

    monkeypatch.setattr(main.mcp_client, "call_tools_parallel", parallel)

    def fetch():
        return asyncio.run(
            main.skill_libraries["remote_sensing"].execute(
                "full_analysis", field_id="f1", tenant_id="farm-a"
            )
        )

    assert not fetch()["sources"]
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
