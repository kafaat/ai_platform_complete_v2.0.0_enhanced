"""G1 — a weather window the plan does not recommend, or that is not safe, is never saved.

The two save paths (`POST /api/v1/weather/tasks/from-operation-plan` and
`POST /api/v1/weather/recommendations/from-operation-plan`) used to build a draft from the
plan's `top_recommendation` and insert it with no condition on the plan's own `recommended`
flag or the window's `safe` flag. The refusal must name its reason and must come before any
database work, so these tests call the handlers with no database at all: a refusal answers
422 with its reason code; a handler that reaches the database instead answers 503.

Only the weather-service client is replaced (a fixed plan); no connection or pool is.
The flags are the weather engine's own: these tests add no threshold.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit


def _item(operation="spraying", *, recommended, safe, suitability, score):
    item = {
        "operation": operation,
        "best": {
            "hour_offset": 3,
            "time": "+3h",
            "operation": {
                "operation": operation,
                "score": score,
                "suitability": suitability,
                "safe": safe,
                "limiting_factors": [],
            },
        },
        "recommended": recommended,
        "priority": score,
        "advice_ar": "—",
    }
    start = item["best"]
    start["weather_time"] = "2026-07-08T15:00"
    item["frames"] = [
        start,
        {**start, "hour_offset": 4, "time": "+4h", "weather_time": "2026-07-08T16:00"},
    ]
    return item


def _plan_with(top, items=None):
    items = items if items is not None else ([top] if top else [])

    async def fake_plan(lat, lon, *, operations, hours, model="best_match"):
        return {
            "location": {"lat": lat, "lon": lon},
            "model": model,
            "operations": items,
            "recommended_now": [i for i in items if i.get("recommended")],
            "top_recommendation": top,
            "source": "open-meteo+sahool-operation-plan",
            "partial": False,
            "upstream_errors": [],
        }

    return fake_plan


def _user():
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(
        user_id="1",
        tenant_id="00000000-0000-0000-0000-000000000001",
        role=UserRole.MANAGER,
        name_ar="u",
    )


NOT_RECOMMENDED = _item(recommended=False, safe=True, suitability="poor", score=0.4)
NOT_SAFE = _item(recommended=True, safe=False, suitability="acceptable", score=0.6)


# ── the pure gate ──────────────────────────────────────────────────────────────


def test_gate_refuses_a_window_the_plan_does_not_recommend():
    from api.routers.weather import _operation_plan_save_refusal

    refusal = _operation_plan_save_refusal(NOT_RECOMMENDED)
    assert refusal["reason_code"] == "weather_window_not_recommended"
    assert refusal["message_ar"]
    assert refusal["recommended"] is False


def test_gate_refuses_a_window_that_is_not_safe():
    from api.routers.weather import _operation_plan_save_refusal

    refusal = _operation_plan_save_refusal(NOT_SAFE)
    assert refusal["reason_code"] == "weather_window_not_safe"
    assert refusal["safe"] is False


def test_gate_refuses_a_window_whose_safety_is_not_stated():
    # A missing `safe` flag is not taken as safe.
    from api.routers.weather import _operation_plan_save_refusal

    item = _item(recommended=True, safe=True, suitability="optimal", score=0.9)
    del item["best"]["operation"]["safe"]
    assert _operation_plan_save_refusal(item)["reason_code"] == "weather_window_not_safe"


def test_gate_refuses_when_the_plan_offers_no_window():
    from api.routers.weather import _operation_plan_save_refusal

    for top in (None, {}):
        assert _operation_plan_save_refusal(top)["reason_code"] == "no_recommended_weather_window"


def test_gate_passes_a_recommended_safe_window():
    from api.routers.weather import _operation_plan_save_refusal

    item = _item(recommended=True, safe=True, suitability="optimal", score=0.9)
    assert _operation_plan_save_refusal(item) is None


# ── the save handlers refuse before any database work ──────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("top", "reason"),
    [
        (NOT_RECOMMENDED, "weather_window_not_recommended"),
        (NOT_SAFE, "weather_window_not_safe"),
        (None, "no_recommended_weather_window"),
    ],
)
async def test_task_save_refuses_a_window_that_is_not_recommended_or_not_safe(
    monkeypatch, top, reason
):
    from api.routers import weather

    monkeypatch.setattr(weather, "get_operation_plan", _plan_with(top, [NOT_RECOMMENDED]))
    req = weather.WeatherTaskFromPlanRequest(
        field_id="field-1", lat=15.3, lon=44.2, operation="spraying", dry_run=False
    )
    with pytest.raises(HTTPException) as exc:
        await weather.weather_create_task_from_operation_plan(req, user=_user())
    assert exc.value.status_code == 422, exc.value.detail
    assert exc.value.detail["reason_code"] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("top", "reason"),
    [
        (NOT_RECOMMENDED, "weather_window_not_recommended"),
        (NOT_SAFE, "weather_window_not_safe"),
        (None, "no_recommended_weather_window"),
    ],
)
async def test_recommendation_save_refuses_a_window_that_is_not_recommended_or_not_safe(
    monkeypatch, top, reason
):
    from api.routers import weather

    monkeypatch.setattr(weather, "get_operation_plan", _plan_with(top, [NOT_RECOMMENDED]))
    req = weather.WeatherRecommendationFromPlanRequest(
        field_id="field-1", lat=15.3, lon=44.2, dry_run=False
    )
    with pytest.raises(HTTPException) as exc:
        await weather.weather_recommendation_from_operation_plan(req, user=_user())
    assert exc.value.status_code == 422, exc.value.detail
    assert exc.value.detail["reason_code"] == reason


@pytest.mark.asyncio
async def test_dry_run_reports_the_refusal_and_offers_no_draft(monkeypatch):
    from api.routers import weather

    monkeypatch.setattr(weather, "get_operation_plan", _plan_with(NOT_RECOMMENDED))
    task = await weather.weather_create_task_from_operation_plan(
        weather.WeatherTaskFromPlanRequest(
            field_id="field-1", lat=15.3, lon=44.2, operation="spraying", dry_run=True
        ),
        user=_user(),
    )
    assert task["created"] is False
    assert task["task"] is None
    assert task["save_gate"]["allowed"] is False
    assert task["save_gate"]["reason_code"] == "weather_window_not_recommended"

    rec = await weather.weather_recommendation_from_operation_plan(
        weather.WeatherRecommendationFromPlanRequest(
            field_id="field-1", lat=15.3, lon=44.2, dry_run=True
        ),
        user=_user(),
    )
    assert rec["saved"] is False
    assert rec["recommendation"] is None
    assert rec["save_gate"]["reason_code"] == "weather_window_not_recommended"


def test_a_decision_id_names_one_tenant_request_user_and_forecast():
    """The id is the table's global key: a part left out would give two requests one record."""
    from types import SimpleNamespace

    from api.weather_advice import weather_task_decision_id

    def named(tenant="t-1", user="u-1", key="k-1", **value):
        record = {"field_id": "f-1", "decision_value": {"best_window": "+3h", **value}}
        return weather_task_decision_id(
            SimpleNamespace(tenant_id=tenant, user_id=user), record, key
        )

    first = named()
    assert first == named() and first.startswith("weather-") and len(first) == 40
    others = [named(tenant="t-2"), named(user="u-2"), named(key="k-2"), named(best_window="+4h")]
    assert len({first, *others}) == 5


def test_both_save_paths_gate_and_check_the_point_before_inserting():
    """Order in the handler source: gate → tenant connection → point-in-field → INSERT."""
    import ast
    import inspect

    from api.routers import weather

    for handler in (
        weather.weather_create_task_from_operation_plan,
        weather.weather_recommendation_from_operation_plan,
    ):
        src = inspect.getsource(handler)
        tree = ast.parse(src.lstrip())
        calls = [
            (node.lineno, node.func.id if isinstance(node.func, ast.Name) else node.func.attr)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute))
        ]
        names = [name for _, name in sorted(calls)]
        assert "_operation_plan_save_refusal" in names, handler.__name__
        assert "_refuse_point_outside_field" in names, handler.__name__
        gate = names.index("_operation_plan_save_refusal")
        conn = names.index("tenant_connection")
        point = names.index("_refuse_point_outside_field")
        # The write: an INSERT here, or (DATA-01 PR-2) the call that has the owner create the task.
        writes = {"fetchrow", "execute", "owner_create_task", "create_weather_task", "issue"}
        insert = min(i for i, n in enumerate(names) if n in writes)
        assert gate < conn < point < insert, (handler.__name__, names)


@pytest.mark.parametrize(
    "issue",
    [
        "calm",
        "missing",
        "rain",
        "nearest",
        "duplicate",
        "distant",
        "stale",
        "padded_stale",
        "upper_unsafe",
        "mixed_case_rain",
    ],
)
@pytest.mark.asyncio
async def test_spray_save_checks_the_actual_two_hours_before_writing(monkeypatch, issue):
    from api.routers import weather
    from core.weather_signals import SPRAY_UNSAFE, spray_signals_from_operation_plan

    item = _item(recommended=True, safe=True, suitability="optimal", score=1)
    start = item["best"]
    start.update(hour_offset=0, time="now", weather_time="2026-07-08T12:15")
    end = dict(
        start,
        hour_offset=1,
        time="+1h",
        weather_time="2026-07-08T13:00",
        operation=dict(start["operation"]),
    )
    item["frames"] = [start, end]
    if issue == "rain":
        end["operation"].update(safe=False, limiting_factors=["rain_present"])
    elif issue == "missing":
        item["frames"].pop()
    elif issue == "duplicate":
        end["weather_time"] = start["weather_time"]
    elif issue == "distant":
        end["weather_time"] = "2026-07-08T16:00"
    elif issue == "nearest":
        end["sample"] = {"time_resolution": {"policy": "nearest"}}
    elif issue == "stale":
        end["cache_state"] = "stale_fallback"
    elif issue == "padded_stale":
        end["cache_state"] = " stale_fallback "
    elif issue == "upper_unsafe":
        end["operation"]["suitability"] = "UNSAFE"
    elif issue == "mixed_case_rain":
        end["operation"]["limiting_factors"] = ["Rain_Present"]

    allowed = issue == "calm"
    signals = spray_signals_from_operation_plan({"operations": [item]})
    assert any(s.signal_type == SPRAY_UNSAFE for s in signals) is not allowed
    monkeypatch.setattr(weather, "get_operation_plan", _plan_with(item))
    common = dict(field_id="field-1", lat=15, lon=44, hours="0,1", dry_run=True)
    for handler, req in (
        (
            weather.weather_create_task_from_operation_plan,
            weather.WeatherTaskFromPlanRequest(operation="spraying", **common),
        ),
        (
            weather.weather_recommendation_from_operation_plan,
            weather.WeatherRecommendationFromPlanRequest(operations="spraying", **common),
        ),
    ):
        assert (await handler(req, _user()))["save_gate"]["allowed"] is allowed
        if not allowed:
            with pytest.raises(HTTPException) as exc:
                await handler(req.model_copy(update={"dry_run": False}), _user())
            assert exc.value.status_code == 422
            assert exc.value.detail["reason_code"] == "weather_window_not_safe"


@pytest.mark.parametrize("following", ["missing", "rain", "calm", "partial_start", "precision"])
def test_future_spray_signal_requires_a_complete_safe_pair(following):
    from core.weather_signals import SPRAY_WINDOW_OPEN, spray_signals_from_operation_plan

    item = _item(recommended=True, safe=True, suitability="optimal", score=1)

    def frame(hour, rain):
        decision = dict(item["best"]["operation"])
        if rain:
            decision.update(safe=False, limiting_factors=["rain_present"])
        return dict(hour_offset=hour, weather_time=f"2026-07-08T{12 + hour}:00", operation=decision)

    item["frames"] = [frame(0, True), frame(1, False)]
    if following != "missing":
        item["frames"].append(frame(2, following == "rain"))
    if following == "partial_start":
        item["frames"][1]["weather_time"] = "2026-07-08T13:59"
    elif following == "precision":
        item["frames"][2]["weather_time"] = "2026-07-08T14:00:00.0000001"
    signals = spray_signals_from_operation_plan({"operations": [item]})
    assert any(s.signal_type == SPRAY_WINDOW_OPEN for s in signals) is (following == "calm")


@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "missing",
        "stale",
        "rain",
        "nearest",
        "ambiguous",
        "mismatch",
        "corrupt_time",
        "partial_start",
        "precision",
    ],
)
@pytest.mark.asyncio
async def test_spray_save_rechecks_both_hours_despite_recommended_flag(monkeypatch, case):
    from api.routers import weather

    item = _item(recommended=True, safe=True, suitability="optimal", score=0.9)
    frames = item["frames"]
    if case == "empty":
        frames.clear()
    elif case == "missing":
        frames.pop()
    elif case == "rain":
        frames[1]["operation"] = {"safe": False, "limiting_factors": ["rain_present"]}
    elif case == "partial_start":
        frames[0]["weather_time"] = "2026-07-08T15:59"
    elif case == "precision":
        frames[1]["weather_time"] = "2026-07-08T16:00:00.0000001"
    elif case == "corrupt_time":
        frames[1]["sample"] = {"time_resolution": []}
    elif case == "nearest":
        frames[1]["sample"] = {"time_resolution": {"policy": "nearest"}}
    elif case == "stale":
        frames[1]["upstream_error"] = "timeout"
    elif case == "ambiguous":
        frames.append(dict(frames[1]))
    else:
        item["best"] = {**item["best"], "time": "now", "hour_offset": 0}
    monkeypatch.setattr(weather, "get_operation_plan", _plan_with(item))
    args = dict(field_id="field-1", lat=15.3, lon=44.2, dry_run=True)
    task = await weather.weather_create_task_from_operation_plan(
        weather.WeatherTaskFromPlanRequest(**args, operation="spraying"), user=_user()
    )
    rec = await weather.weather_recommendation_from_operation_plan(
        weather.WeatherRecommendationFromPlanRequest(**args, operations="spraying"), user=_user()
    )
    for result in (task, rec):
        assert result["save_gate"]["allowed"] is False
        assert result["save_gate"]["reason_code"] == "weather_window_not_safe"
    assert task["task"] is None and rec["recommendation"] is None


@pytest.mark.parametrize("broken", ["best", "decision", "operations"])
def test_malformed_spray_recommendation_is_refused_before_saving(broken):
    from api.weather_advice import _operation_plan_save_refusal

    item = _item(recommended=True, safe=True, suitability="optimal", score=1.0)
    plan = {"operations": [item]}
    if broken == "best":
        item["best"] = 1
    elif broken == "decision":
        item["best"]["operation"] = ["bad"]
    else:
        plan["operations"] = 1
    refusal = _operation_plan_save_refusal(item, plan=plan)
    assert refusal["reason_code"] == "weather_window_not_safe"
    assert refusal["safe"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "source_score",
        "source_flag",
        "source_best",
        "top_best",
        "top_frame",
        "no_operation",
        "wrong_operation",
    ],
)
async def test_spray_save_validates_independent_json_copies(monkeypatch, case):
    """The provider sends separate JSON copies of the source, best and top frames."""
    import json

    from api.routers import weather

    item = _item(recommended=True, safe=True, suitability="optimal", score=1)
    source, top = json.loads(json.dumps([item, item]))
    if case == "source_score":
        source["frames"][0]["operation"]["score"] = True
    elif case == "source_flag":
        source["recommended"] = 1
    elif case == "source_best":
        source["best"]["operation"]["score"] = True
    elif case == "top_best":
        top["best"]["operation"]["score"] = True
    elif case == "top_frame":
        top["frames"][1]["operation"]["score"] = True
    elif case in ("no_operation", "wrong_operation"):
        for copy in (source, top):
            copy["frames"][1]["operation"].update(safe=False, limiting_factors=["rain_present"])
        if case == "no_operation":
            del top["operation"]
        else:
            top["operation"] = "sowing"

    monkeypatch.setattr(weather, "get_operation_plan", _plan_with(top, [source]))
    args = dict(field_id="field-1", lat=15.3, lon=44.2, dry_run=True)
    task = await weather.weather_create_task_from_operation_plan(
        weather.WeatherTaskFromPlanRequest(**args, operation="spraying"), user=_user()
    )
    rec = await weather.weather_recommendation_from_operation_plan(
        weather.WeatherRecommendationFromPlanRequest(**args, operations="spraying"), user=_user()
    )
    for result, key in ((task, "task"), (rec, "recommendation")):
        assert result["save_gate"]["allowed"] is (case == "valid")
        assert (result[key] is not None) is (case == "valid")
