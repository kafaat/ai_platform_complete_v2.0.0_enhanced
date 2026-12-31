"""Exercise the actual optimizer route and trusted fact adapters without remote writes."""

import asyncio
import sys
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
import main  # noqa: E402
import server_facts as facts  # noqa: E402
from skills.crop_model_skill import plan_economics  # noqa: E402


@pytest.fixture
def session(monkeypatch):
    verified = {"sub": "actor", "tenant_id": "tenant1", "_mcp_bearer": "private-token"}
    monkeypatch.setitem(main.app.dependency_overrides, main._get_current_user, lambda: verified)
    with TestClient(main.app) as client:
        yield client


def optimize(client, **context):
    res = client.post(
        "/v1/agent/optimize",
        json={
            "query": "حسّن مزرعتي",
            "field_id": "field1",
            "user_id": "ignored",
            "tenant_id": "ignored",
            "context": context,
        },
    )
    assert res.status_code == 200, res.text
    assert "private-token" not in res.text
    body = res.json()
    assert body["confidence"] == 0 and body["requires_human_review"] is True
    assert not body["actions_triggered"]
    assert not any(k in body for k in ("recommended", "economics", "pareto_options"))
    return body


def unexpected(*args, **kwargs):
    pytest.fail("a missing or inconsistent input must stop the next stage")


@pytest.mark.parametrize(
    ("season", "cause", "hint"),
    [
        (None, "no_active_season", "نشط"),
        ({"crops": ["wheat"], "status": "closed"}, "no_active_season", "نشط"),
        ({"crops": []}, "season_crop_missing", "قائمة المحاصيل"),
        ({"crops": ["wheat", None]}, "season_crop_missing", "قائمة المحاصيل"),
        ({"crops": ["wheat", "maize"]}, "multi_crop_season", "المساحة"),
    ],
)
def test_missing_season_stops_before_skills_and_explains_the_next_step(
    session, monkeypatch, season, cause, hint
):
    reads = []

    def owner(req):
        reads.append(req.url.path)
        assert req.url.params["tenant_id"] == "tenant1"
        assert req.headers["authorization"] == "Bearer private-token"
        if req.url.params.get("ai_context") == "true":
            return httpx.Response(200, json={"ai_context_pack": {"active_season": season}})
        return httpx.Response(200, json={"validity": "valid"})

    factory = httpx.AsyncClient
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", "a" * 64)
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(owner), **kw)
    )
    monkeypatch.setattr(main, "_invoke_skill", unexpected)
    monkeypatch.setattr(main, "_plan_economics", unexpected)
    supplied = {"crop": "wheat", "price_yer_kg": 10, "costs": {}, "expected_profit": 15}
    body = optimize(session, **supplied)
    assert reads == ["/internal/fields/field1/state"] * 2
    assert body["structured_data"] == {
        "domain": "optimization",
        "reason": "crop_required",
        "status": "degraded",
    }
    provenance = body["facts_provenance"]
    assert provenance["season"]["reason"] == cause
    assert provenance["ignored_request_keys"] == sorted(supplied)
    assert not body["invocation_ids"] and hint in body["response_ar"]


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": "other"},
        {"field_profile": {"field_id": "field2"}},
        {"active_season": {"tenant_id": "other"}},
        {"active_season": {"field_id": "field2"}},
    ],
)
def test_inconsistent_owner_scope_is_not_consumed(change):
    async def read():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"ai_context_pack": change})
            )
        ) as client:
            return await facts.fetch_ai_context_pack(
                client,
                platform_url="http://platform",
                tenant_id="tenant1",
                field_id="field1",
                signed_headers=lambda *_: {"X-Signed": "yes"},
                require_scope=True,
            )

    with pytest.raises(facts.FieldOwnerError) as exc:
        asyncio.run(read())
    assert exc.value.status_code == 503 and exc.value.detail == "field_owner_unavailable"


@pytest.mark.parametrize(
    "days",
    [
        [0, 0, 2],
        [0, 2, 1],
        [0, 1, 3],
        [0, 1, 2, 3],
        [0, 1, None],
    ],
)
def test_day_count_alone_does_not_prove_complete_weather(days):
    start = date(2026, 1, 1)
    view = {
        "derived_from": "canonical_weather_state",
        "canonical_state_id": "state-1",
        "days": [
            {
                "date": (start + timedelta(days=i)).isoformat() if i is not None else None,
                "temp_max_c": 23,
                "temp_min_c": 15,
                "precipitation_mm": 4.5,
            }
            for i in days
        ],
    }
    result, provenance = facts.weather_from_view(
        view, lat=15, lon=44, start=start, end=start + timedelta(days=2)
    )
    assert result is None and provenance["reason"] == "weather_coverage_incomplete"


@pytest.mark.parametrize(
    ("quote", "reason", "hint"),
    [
        ({"crop": "corn"}, "economics_inconsistent", "تطابق"),
        ({"tenant_id": "foreign"}, "economics_inconsistent", "تطابق"),
        ({"structured": {"market": "other"}}, "economics_inconsistent", "تطابق"),
        ({"season_id": "old"}, "economics_inconsistent", "تطابق"),
        ({"status": "stale"}, "market_price_unavailable", "كيلوغرام"),
        ({"structured": {"status": "expired"}}, "market_price_unavailable", "كيلوغرام"),
        ({"structured": {"stale": True}}, "market_price_unavailable", "كيلوغرام"),
        ({"valid_until": "2020-01-01T12:00:00+03:00"}, "market_price_unavailable", "كيلوغرام"),
        ({"valid_until": "invalid"}, "market_price_unavailable", "كيلوغرام"),
        ({"structured": {"expires_at": None}}, "market_price_unavailable", "كيلوغرام"),
        ({"observed_at": "2999-01-01T00:00:00Z"}, "market_price_unavailable", "كيلوغرام"),
        ({"valid_until": "2999-01-01T00:00:00"}, "market_price_unavailable", "كيلوغرام"),
        ({"currency": "USD"}, "market_price_unavailable", "كيلوغرام"),
        ({"structured": {"unit": None}}, "market_price_unavailable", "كيلوغرام"),
        ({"unit": "box"}, "market_price_unavailable", "كيلوغرام"),
        ({"structured": {"price_yer_kg": 251}}, "market_price_unavailable", "كيلوغرام"),
        ({"structured": {"price_usd": 4}}, "market_price_unavailable", "كيلوغرام"),
        ({"type": "unavailable"}, "market_price_unavailable", "كيلوغرام"),
        (
            {"type": "unavailable", "structured": {"reason": "market_required"}},
            "market_price_unavailable",
            "حدّد السوق",
        ),
    ],
)
def test_mismatched_quote_cannot_start_a_cost_plan(session, monkeypatch, quote, reason, hint):
    async def bound(*args):
        return {
            "context": {"crop": "wheat", "season_id": "current", "market": "sanaa"},
            "field_id": "field1",
        }

    async def invoke(domain, *_args, **_kwargs):
        return {
            "crop_model": {"type": "crop_simulation", "yield_kg_ha": 2000, "total_water_mm": 320},
            "market": {"price_yer_kg": 250, **quote},
            "remote_sensing": {},
        }[domain]

    monkeypatch.setattr(main, "_bound_skill_kwargs", bound)
    monkeypatch.setattr(main, "_invoke_skill", invoke)
    monkeypatch.setattr(main, "_plan_economics", unexpected)
    body = optimize(session)
    assert body["structured_data"]["reason"] == reason
    assert hint in body["response_ar"]


@pytest.mark.parametrize(
    "case", ["wrong_crop", "duplicate", "uncosted", "ambiguous", "invalid_json"]
)
def test_inconsistent_plan_is_not_costed(monkeypatch, case):
    row = {
        "name": "wheat",
        "status": "costed",
        "expected_profit": 5000,
        "price_per_kg": 250,
        "total_cost": 15000,
    }
    plan = {"ranked": [row], "best": "wheat"}
    if case == "wrong_crop":
        plan["best"] = "corn"
    if case == "duplicate":
        plan["ranked"].append(row.copy())
    if case == "uncosted":
        row["status"] = "insufficient"
    if case == "ambiguous":
        plan["insufficient"] = [{"name": "wheat", "missing_inputs": ["costs"]}]

    def engine(req):
        if case == "invalid_json":
            return httpx.Response(200, text="unreadable")
        return httpx.Response(200, json=plan)

    factory = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(engine), **kw)
    )
    result = asyncio.run(plan_economics({"crop": "wheat", "weather": {"gdd": 1000}}, 250))
    assert result["reason"] == "economics_inconsistent" and "best" not in result


def test_quote_with_explicit_current_window_can_be_used():
    quote = {
        "price_yer_kg": 270,
        "observed_at": "2000-01-01T00:00:00Z",
        "structured": {"valid_until": "2999-12-25T20:00:00+03:00"},
    }
    assert main._observed_price_yer_kg(quote) == 270


def test_nested_crop_mismatch_blocks_optimization():
    from routers.agent import _matches_optimization_scope

    assert not _matches_optimization_scope(
        {"crop": "wheat"}, "tenant1", "field1", {"structured": {"crop": "barley"}}, {}
    )
