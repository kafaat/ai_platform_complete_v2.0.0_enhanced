"""A salinity figure alone neither reassures nor orders water (ADR-0062).

The limits the platform compares with are limits of ECe, the saturated-paste extract. A diluted
extract of the same soil reads lower, so "below the limit" of another or an undeclared method is
not known. And salt is leached only after drainage, water table and sodium are checked.
"""

import asyncio
from types import SimpleNamespace

import pytest

from shared.agronomy.crop_salinity import (
    EC_METHOD_UNKNOWN_AR,
    LEACHING_CHECKS_AR,
    below_ece_limit,
    is_ece,
)

pytestmark = pytest.mark.unit

NOT_ECE = [None, "", "unspecified", "soil_water_1_5", "Saturated paste", ["saturated_paste"], 1]


@pytest.mark.parametrize("method", NOT_ECE)
def test_only_a_named_saturated_paste_is_ece(method):
    assert not is_ece(method)
    assert below_ece_limit(1.0, 4.0, method) is None
    assert below_ece_limit(4.1, 4.0, method) is False
    assert below_ece_limit(float("nan"), 4.0, "saturated_paste") is None


@pytest.mark.parametrize("method", ["saturated_paste", "saturation_extract_25c"])
def test_ece_is_compared_with_its_limit(method):
    assert below_ece_limit(4.0, 4.0, method) is True
    assert below_ece_limit(4.1, 4.0, method) is False


@pytest.mark.parametrize("method", [None, "soil_water_1_5"])
def test_dispatch_guardrail_warns_of_a_low_ec_of_unknown_method(method):
    from core.guardrails import check_guardrails

    def codes(ec, method):
        result = check_guardrails(
            soil_ec_ds_m=ec,
            crop_salinity_threshold_ds_m=6.0,
            soil_ec_method=method,
            zone_factor_calibrated=True,
        )
        return [b.name for b in result.breaches], result.passed

    assert codes(1.2, method) == (["salinity_method_unknown"], True)
    assert codes(1.2, "saturated_paste") == ([], True)
    # Above the limit any extract warns or stops, as before.
    assert codes(7.0, method) == (["salinity_above_threshold"], True)
    assert codes(9.5, method) == (["salinity_exceeds_crop"], False)


@pytest.mark.parametrize("action", ["evaluate", "execute"])
def test_dispatch_requests_carry_the_method_to_the_guardrail(monkeypatch, action):
    from api.routers import decision_dispatch as route
    from pydantic import ValidationError

    seen = {}

    def check(**kwargs):
        seen.update(kwargs)
        raise RuntimeError("far enough")

    monkeypatch.setattr(route, "_dispatch_enabled", lambda: True)
    monkeypatch.setattr(
        route,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(strict_decision_service_required=False),
    )
    monkeypatch.setattr(route, "check_guardrails", check)
    body = {
        "recommendation_id": "r",
        "action_type": "irrigate",
        "risk_level": "LOW",
        "soil_ec_ds_m": 1.2,
        "crop_salinity_threshold_ds_m": 6,
        "soil_ec_method": "soil_water_1_5",
    }
    user = SimpleNamespace(user_id="u")
    if action == "evaluate":
        with pytest.raises(RuntimeError, match="far enough"):
            route.evaluate_dispatch_endpoint(route.DispatchEvaluateRequest(**body), user=user)
        assert seen["soil_ec_method"] == "soil_water_1_5"
    else:
        with pytest.raises(route.HTTPException) as retired:
            asyncio.run(
                route.execute_dispatch_endpoint(route.DispatchExecuteRequest(**body), user=user)
            )
        assert retired.value.status_code == 410 and not seen
    with pytest.raises(ValidationError):
        route.DispatchExecuteRequest(**{**body, "soil_ec_ds_m": "nan"})


def test_location_decision_and_its_explanation_say_the_ec_rules_nothing_out():
    from api.decision_explainer import build_explanation_prompt, explain_decision
    from api.routers.decision import decision_explain_endpoint, decision_for_location_endpoint

    def ask(ec, method):
        return decision_for_location_endpoint(
            location="الجوف", soil_ec_dsm=ec, soil_ec_method=method, user=None
        )

    low = ask(1.2, "soil_water_1_5")
    assert EC_METHOD_UNKNOWN_AR in low["salinity_note_ar"]
    assert EC_METHOD_UNKNOWN_AR in ask(1.2, None)["salinity_note_ar"]
    assert "salinity_note_ar" not in ask(1.2, "saturated_paste")
    assert "salinity_note_ar" not in ask(None, None)
    high = ask(5.0, None)
    assert "salinity_alert_ar" in high and "salinity_note_ar" not in high

    assert EC_METHOD_UNKNOWN_AR in explain_decision(low)["explanation_ar"]
    told = decision_explain_endpoint(location="الجوف", soil_ec_dsm=1.2, user=None)
    assert EC_METHOD_UNKNOWN_AR in told["explanation_ar"]
    assert EC_METHOD_UNKNOWN_AR in str(build_explanation_prompt(low))
    known = decision_explain_endpoint(
        location="الجوف", soil_ec_dsm=1.2, soil_ec_method="saturated_paste", user=None
    )
    assert EC_METHOD_UNKNOWN_AR not in str(known)


def _zone(**kwargs):
    from core.productivity_zones import ProductivityObservation, classify_productivity_zone

    return classify_productivity_zone(ProductivityObservation(id="z", area_ha=1.0, **kwargs))


def test_a_low_ec_of_unknown_method_never_raises_a_zone():
    without = _zone(ndvi_mean=0.45)
    known = _zone(ndvi_mean=0.45, soil_ec_dsm=1.0, soil_ec_method="saturated_paste")
    unknown = _zone(ndvi_mean=0.45, soil_ec_dsm=1.0)
    assert known.score > without.score
    assert (unknown.score, unknown.confidence) == (without.score, without.confidence)
    assert any(EC_METHOD_UNKNOWN_AR in text for text in unknown.limiting_factors_ar)
    assert not any(EC_METHOD_UNKNOWN_AR in text for text in known.limiting_factors_ar)


def test_an_ec_of_unknown_method_classes_no_zone_alone_and_says_why():
    low, high = _zone(soil_ec_dsm=3.9), _zone(soil_ec_dsm=4.0)
    for zone in (low, high):
        assert (zone.zone_class, zone.score, zone.confidence) == ("problem", 0.0, 0.0)
    assert any(EC_METHOD_UNKNOWN_AR in text for text in low.limiting_factors_ar)
    assert "ملوحة تربة مؤثرة" in high.limiting_factors_ar
    severe = "ملوحة شديدة تحتاج خطة علاج قبل رفع المدخلات"
    assert severe not in high.limiting_factors_ar
    assert severe in _zone(soil_ec_dsm=8.0).limiting_factors_ar
    # Lowering a score is no evidence for it.
    assert _zone(ndvi_mean=0.9, soil_ec_dsm=3.9).confidence == _zone(ndvi_mean=0.9).confidence


def _client(monkeypatch):
    from api.platform_runtime import get_current_user
    from api.routers import decision, decision_dispatch, productivity
    from core.canonical_schemas import UserRole
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(decision_dispatch, "_dispatch_enabled", lambda: True)
    app = FastAPI()
    for module in (decision, decision_dispatch, productivity):
        app.include_router(module.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="u", tenant_id="t", role=UserRole.OWNER, is_active=True
    )
    return TestClient(app)


def test_zone_requests_carry_the_method(monkeypatch):
    client = _client(monkeypatch)

    def zone(**ec):
        body = {
            "field_id": "f",
            "observations": [{"id": "z", "area_ha": 1, "ndvi_mean": 0.45, **ec}],
        }
        return client.post("/api/v1/fields/f/productivity-zones", json=body)

    known = zone(soil_ec_dsm=1.0, soil_ec_method="saturated_paste")
    assert known.status_code == 200, known.text
    assert EC_METHOD_UNKNOWN_AR not in known.text
    assert EC_METHOD_UNKNOWN_AR in zone(soil_ec_dsm=1.0).text


# 1e999 is valid JSON: a strict client can send it, and it is read as infinity.
@pytest.mark.parametrize("token", ["NaN", "Infinity", "1e999", '"nan"', '"inf"'])
@pytest.mark.parametrize(
    "path,body",
    [
        (
            "decision/dispatch/evaluate",
            '{"recommendation_id":"r","action_type":"irrigate","risk_level":"LOW","soil_ec_ds_m":EC}',
        ),
        (
            "decision/dispatch/execute",
            '{"recommendation_id":"r","action_type":"irrigate","risk_level":"LOW","soil_ec_ds_m":EC}',
        ),
        (
            "fields/f/productivity-zones",
            '{"field_id":"f","observations":[{"id":"z","area_ha":1,"soil_ec_dsm":EC}]}',
        ),
    ],
)
def test_an_ec_that_is_no_number_is_refused_by_name(monkeypatch, path, body, token):
    answer = _client(monkeypatch).post(
        f"/api/v1/{path}",
        content=body.replace("EC", token),
        headers={"content-type": "application/json"},
    )
    assert answer.status_code == 422, answer.text
    assert "soil_ec" in answer.text


@pytest.mark.parametrize("path", ["for-location", "explain"])
@pytest.mark.parametrize("ec", ["nan", "inf"])
def test_the_location_decision_refuses_an_ec_that_is_no_number(monkeypatch, path, ec):
    answer = _client(monkeypatch).get(
        f"/api/v1/decision/{path}", params={"location": "الجوف", "soil_ec_dsm": ec}
    )
    assert answer.status_code == 422


@pytest.mark.parametrize("ec", ["NaN", "1e999", "1" + "0" * 400])
def test_the_brief_reads_no_ec_that_is_no_number(monkeypatch, ec):
    answer = _client(monkeypatch).post(
        "/api/v1/fields/f/daily-ai-brief",
        content='{"signals":{"soil_ec_dsm":' + ec + "}}",
        headers={"content-type": "application/json"},
    )
    assert answer.status_code == 200
    assert not [a for a in answer.json()["actions"] if "salinity" in a["action_id"]]


def test_a_high_ec_of_unknown_method_still_lowers_a_zone():
    without = _zone(ndvi_mean=0.7, soil_ph=7.0)
    assert _zone(ndvi_mean=0.7, soil_ph=7.0, soil_ec_dsm=6.0).score < without.score
    assert _zone(ndvi_mean=0.7, soil_ec_dsm=9.0).zone_class == "problem"


@pytest.mark.parametrize("method", NOT_ECE)
def test_daily_brief_asks_for_ece_when_the_method_is_unknown(method):
    from core.productivity_zones import build_daily_ai_brief

    def ids(signals):
        brief = build_daily_ai_brief(field_id="f", signals=signals, tasks=[])
        return [action["action_id"] for action in brief["actions"]]

    assert ids({"soil_ec_dsm": 1.5, "soil_ec_method": method}) == ["salinity-method-unknown"]
    assert "salinity-method-unknown" not in ids(
        {"soil_ec_dsm": 1.5, "soil_ec_method": "saturated_paste"}
    )
    assert ids({"soil_ec_dsm": 5, "soil_ec_method": method}) == ["salinity-zone-review"]


@pytest.mark.parametrize(
    "current,risk",
    [
        ({}, "unknown"),
        ({"water_ec_ds_m": 1.0}, "unknown"),
        ({"soil_ec_ds_m": 1.0}, "unknown"),
        ({"soil_ec_ds_m": 1.0, "soil_ec_method": "saturated_paste"}, "low"),
        ({"soil_ec_ds_m": 1.0, "water_ec_ds_m": 1.0}, "unknown"),
        ({"water_ec_ds_m": 3.5}, "medium"),
        ({"soil_ec_ds_m": 7.0}, "high"),
    ],
)
def test_twin_does_not_call_an_unmeasured_soil_low(current, risk):
    from core.field_digital_twin import FieldTwinState, simulate_salinity_risk

    state = FieldTwinState(
        field_id="f", current=current, expected={}, predicted={}, risks={}, assumptions=[]
    )
    assert simulate_salinity_risk(state).risks["salinity"] == risk


def _strings(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


def _alerts(kind):
    truths = {"salinity_class": "critical"}
    if kind == "state":
        from api.field_state_projection import _derive_alerts_from_state

        return _derive_alerts_from_state({"agronomic": {"operational_truths": truths}})
    from core.alert_engine import evaluate_alerts

    state = SimpleNamespace(operational_truths=truths, confidence="high", contradictions=[])
    alerts = evaluate_alerts(state)
    assert alerts[0]["requires_human_review"] is True
    return alerts


def _assessment(**kwargs):
    from api.salinity_management import salinity_assessment

    return salinity_assessment(**kwargs)


def _policy():
    from core.field_intelligence_coordinator import _derive_policy

    decision = _derive_policy(
        SimpleNamespace(
            operational_truths={"effective_status": "salinity_limited"},
            confidence="high",
            confidence_reason="",
        )
    )
    assert decision["requires_human_review"] is True
    return decision


def _satellite():
    from core.engines.fusion import diagnose_stress

    return diagnose_stress(0.5, 0.1, 0.5, 0.5, 0.9, "rising")


def _trend():
    from core.multi_season_analytics import analyze_salinity_trend

    return analyze_salinity_trend(
        [{"season_year": 2024 + n, "ec_ds_m": 2.0 * (n + 1)} for n in range(3)]
    ).reason_ar


def _brief(**signals):
    from core.productivity_zones import build_daily_ai_brief

    return build_daily_ai_brief(field_id="f", signals=signals, tasks=[])


def _recommended():
    from api.recommendations_hub import RecommendationContext, build_recommendations

    advice = build_recommendations(
        RecommendationContext(field_id="f", salinity_class="critical"),
        enabled_ids={"salinity_caution"},
    )
    return [item.detail_ar for item in advice]


def _balance():
    from api.water_balance import _leaching_plan

    leaching, _, note, _ = _leaching_plan("wheat", 10.0, 2.5, "medium", 0.8)
    assert leaching > 0
    return note


def _lab(ec):
    from core.lab_sampling import classify_soil_ec

    return classify_soil_ec(ec)


def _water(ec):
    from core.irrigation_water_analysis import classify_ec

    return classify_ec(ec)


@pytest.mark.parametrize(
    "said",
    [
        pytest.param(lambda: _alerts("engine"), id="alerts"),
        pytest.param(lambda: _alerts("state"), id="state-alerts"),
        pytest.param(_policy, id="field-intelligence"),
        pytest.param(_satellite, id="satellite"),
        pytest.param(_trend, id="seasons"),
        pytest.param(_recommended, id="hub"),
        pytest.param(_balance, id="water-balance"),
        pytest.param(lambda: _brief(soil_ec_dsm=9), id="brief-soil"),
        pytest.param(lambda: _brief(water_ec_dsm=5), id="brief-water"),
        pytest.param(lambda: _lab(5.0), id="lab-high"),
        pytest.param(lambda: _lab(9.0), id="lab-severe"),
        pytest.param(lambda: _water(5.0), id="water"),
        pytest.param(lambda: _assessment(ece_dsm=5.0), id="soil-moderate"),
        pytest.param(lambda: _assessment(ece_dsm=9.0), id="soil-strong"),
        pytest.param(lambda: _assessment(ece_dsm=20.0), id="soil-very-strong"),
        pytest.param(lambda: _assessment(ecw_dsm=4.0), id="water-assessed"),
        pytest.param(
            lambda: _assessment(ecw_dsm=1.5, crop_threshold_ece=6.0)["components"]["leaching"],
            id="requirement",
        ),
    ],
)
def test_leaching_is_never_named_without_what_must_be_checked_first(said):
    told = list(_strings(said()))
    assert any(LEACHING_CHECKS_AR in text for text in told), told
    named = [text for text in told if "غسيل" in text or "غسل" in text]
    assert all(LEACHING_CHECKS_AR in text for text in named), named


def test_gypsum_is_not_ordered_from_sar_or_ph_alone():
    from core.irrigation_water_analysis import classify_rsc
    from core.soil_recommendations import fertilizer_hint_from_ph

    for told in (
        _strings(_assessment(sar=30)),
        _strings(classify_rsc(3.0)),
        fertilizer_hint_from_ph(8.6).hints_ar,
    ):
        gypsum = [t for t in told if "جبس" in t]
        assert gypsum and all("تحليل" in t or "حلّل" in t for t in gypsum), gypsum


@pytest.mark.parametrize("name", ["area_ha", "yield_rel", "ndvi_cv"])
def test_no_figure_of_a_zone_may_be_infinite(monkeypatch, name):
    zone = {"id": "z", "area_ha": 1, "ndvi_mean": 0.5} | {name: "inf"}
    answer = _client(monkeypatch).post(
        "/api/v1/fields/f/productivity-zones", json={"field_id": "f", "observations": [zone]}
    )
    assert answer.status_code == 422, answer.text


@pytest.mark.parametrize("inner,status", [("1", 200), ("1e999", 422)])
def test_a_deeply_nested_body_is_answered(monkeypatch, inner, status):
    deep = "[" * 3000 + inner + "]" * 3000
    answer = _client(monkeypatch).post(
        "/api/v1/fields/f/productivity-zones",
        content='{"field_id":"f","observations":[{"id":"z","area_ha":1}],"extra":' + deep + "}",
        headers={"content-type": "application/json"},
    )
    assert answer.status_code == status, answer.text[:300]


def test_a_body_of_many_bad_numbers_gets_a_short_answer(monkeypatch):
    deep = "[" * 3000 + ",".join(["NaN"] * 3000) + "]" * 3000
    answer = _client(monkeypatch).post(
        "/api/v1/fields/f/productivity-zones",
        content='{"field_id":"f","observations":[],"extra":' + deep + "}",
        headers={"content-type": "application/json"},
    )
    assert answer.status_code == 422
    assert 0 < len(answer.json()["detail"]) <= 50 and len(answer.content) < 1_000_000
