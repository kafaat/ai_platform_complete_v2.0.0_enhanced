"""The guarded recommendation path must not claim what it did not do (unit F7).

Two audit findings on ``api/routers/recommendations.py::_run_guarded_runtime_pipeline``
(flag ``ENABLE_RUNTIME_PIPELINE_CONSUMER``, OFF by default):

A. The path read ``canonical_field_state`` on the tenant connection and then called the
   engine with the ORIGINAL request. Changing ``depletion_mm`` from 10 to 120 left the
   engine input identical — the state that was read never reached the computation.
B. The pipeline was built with its in-memory defaults (an event publisher that keeps a
   list and returns success, an in-memory review repository) and the path reported
   ``events_published=2`` and a ``review_id`` although nothing was sent or stored.

These tests run the real pipeline and the router's own engine/outcome helpers. No
connection, pool or connection supplier is replaced: the DB read is the caller's job,
and the helpers under test receive the state as a plain value.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest
from api import platform_runtime
from api.routers import recommendations as rec_router
from core.api_adapter import ApiRequest, ApiResponse
from core.canonical_schemas import UserRole, UserSchema
from core.recommendation_bridge import _runtime_state_block

from shared.ai.recommendation_runtime.human_review_repository import InMemoryReviewRepository
from shared.ai.recommendation_runtime.recommendation_events import RecommendationEventPublisher
from shared.ai.recommendation_runtime.recommendation_runtime_pipeline import (
    RecommendationRuntimePipeline,
)

pytestmark = pytest.mark.unit

ROUTER = Path(__file__).resolve().parents[1] / "api" / "routers" / "recommendations.py"
TENANT = "t-f7"
FIELD = "fld-f7"


def _state(depletion_mm: float) -> dict:
    return {
        "schema_version": "canonical_field_state.v1",
        "tenant_id": TENANT,
        "field_id": FIELD,
        "water": {"depletion_mm": depletion_mm},
    }


def _api_request() -> ApiRequest:
    user = UserSchema(user_id="u-f7", tenant_id=TENANT, role=UserRole.AGRONOMIST, name_ar="م")
    return ApiRequest(
        user=user,
        payload={
            "tenant_id": TENANT,
            "farm_id": "farm-f7",
            "field_id": FIELD,
            "crop": "wheat",
            "validation": {"quality_grade": "READY"},
        },
        path="/api/v1/recommendations/for-field",
        method="POST",
    )


async def _run_router_engine(monkeypatch, depletion_mm: float) -> tuple[list[dict], list]:
    """Run the real pipeline with the router's engine; return engine inputs and errors."""
    engine_inputs: list[dict] = []

    def _recording_engine(api_req):
        engine_inputs.append(dict(api_req.payload))
        return ApiResponse(status_code=200, body={"id": "rec-f7", "delivered": True})

    monkeypatch.setattr(rec_router, "handle_recommendation_request", _recording_engine)
    errors: list = []
    try:
        await RecommendationRuntimePipeline().execute(
            tenant_id=TENANT,
            field_id=FIELD,
            context={
                "canonical_field_state": _state(depletion_mm),
                "signals": {},
                "tool_outputs": {},
            },
            recommendation_engine=rec_router._runtime_engine(
                SimpleNamespace(crop="wheat", field_id=FIELD), _api_request()
            ),
            intent="general",
        )
    except Exception as exc:  # noqa: BLE001 — recorded, then asserted on below
        errors.append(exc)
    return engine_inputs, errors


# ── Claim A: the engine computes from the state that was read, or the path refuses ──


async def test_the_engine_never_computes_without_the_state_that_was_read(monkeypatch) -> None:
    low_inputs, low_errors = await _run_router_engine(monkeypatch, 10)
    high_inputs, high_errors = await _run_router_engine(monkeypatch, 120)

    for depletion, inputs in ((10, low_inputs), (120, high_inputs)):
        for payload in inputs:
            assert payload.get("canonical_field_state") == _state(depletion), (
                f"the engine computed without the canonical state that was read "
                f"(depletion_mm={depletion}); engine input keys: {sorted(payload)}"
            )
    if low_inputs and high_inputs:
        assert low_inputs != high_inputs, (
            "depletion_mm 10 -> 120 left the engine input identical: "
            "the state that was read does not reach the computation"
        )
        return
    # The engine was not invoked: that is only acceptable as an explicit refusal.
    refusal = rec_router.CanonicalStateNotPassedToEngine
    assert not low_inputs and not high_inputs
    assert [type(e) for e in (*low_errors, *high_errors)] == [refusal, refusal]


async def test_a_refused_run_publishes_no_event(monkeypatch) -> None:
    """The refusal happens before the pipeline's ``created`` event, so none is recorded."""
    publisher = RecommendationEventPublisher()
    monkeypatch.setattr(
        rec_router,
        "handle_recommendation_request",
        lambda _req: ApiResponse(status_code=200, body={"id": "rec-f7"}),
    )
    with pytest.raises(rec_router.CanonicalStateNotPassedToEngine):
        await RecommendationRuntimePipeline(event_publisher=publisher).execute(
            tenant_id=TENANT,
            field_id=FIELD,
            context={"canonical_field_state": _state(10), "signals": {}, "tool_outputs": {}},
            recommendation_engine=rec_router._runtime_engine(
                SimpleNamespace(crop="wheat", field_id=FIELD), _api_request()
            ),
        )
    assert publisher.published == []


def test_the_refusal_says_the_state_was_not_passed_and_claims_nothing() -> None:
    status_code, payload = rec_router._runtime_refusal_outcome()
    runtime = payload["runtime_pipeline"]
    assert status_code == 501
    assert runtime["status"] == "refused_canonical_state_not_passed_to_engine"
    assert runtime["canonical_field_state_passed_to_engine"] is False
    assert runtime["events_published"] == 0
    assert runtime["event_delivery"] == "not_published"
    assert runtime["review_id"] is None
    assert "recommendation" not in payload and "delivered" not in payload


def test_the_refusal_is_answered_not_swallowed_into_the_legacy_fallback() -> None:
    """The refusal handler comes before the generic fail-closed error handler."""
    tree = ast.parse(ROUTER.read_text(encoding="utf-8"))
    helper = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_run_guarded_runtime_pipeline"
    )
    handlers = [
        handler
        for node in ast.walk(helper)
        if isinstance(node, ast.Try)
        for handler in node.handlers
    ]
    names = [ast.unparse(h.type) if h.type is not None else "" for h in handlers]
    assert names and names[0] == "CanonicalStateNotPassedToEngine", names
    assert "Exception" in names[1:], names


def test_the_refusal_precondition_still_holds() -> None:
    """The refusal exists because the engine has no input for the canonical state.

    If ``orchestrate_recommendation`` or the adapter gains one, this goes red: pass the
    state to it in ``_runtime_engine`` and lift the refusal in the same change.
    """
    from core import api_adapter
    from core.internal_orchestrator import orchestrate_recommendation

    assert "canonical_field_state" not in inspect.signature(orchestrate_recommendation).parameters
    assert "canonical_field_state" not in inspect.getsource(
        api_adapter.handle_recommendation_request
    )


# ── Claim B: in-memory defaults report nothing published and nothing persisted ──


def _high_risk_engine(_prepared: dict) -> dict:
    return {"id": "rec-f7", "type": "general", "risk_level": "high", "status_code": 200, "body": {}}


async def test_in_memory_defaults_report_nothing_published_or_persisted() -> None:
    result = await RecommendationRuntimePipeline().execute(
        tenant_id=TENANT,
        field_id=FIELD,
        context={"canonical_field_state": _state(10), "signals": {}, "tool_outputs": {}},
        recommendation_engine=_high_risk_engine,
    )
    _status, payload = rec_router._runtime_pipeline_outcome(result)
    runtime = payload["runtime_pipeline"]
    assert runtime["events_published"] == 0, (
        f"events_published={runtime['events_published']} with no broker client: "
        "the in-memory publisher only appended to a list"
    )
    assert runtime.get("event_delivery") == "not_published", runtime
    assert runtime["review_id"] is None, (
        "a review_id was reported for a review held only in process memory"
    )
    assert runtime.get("review_persistence") == "not_persisted", runtime


async def test_the_pipeline_result_carries_delivery_and_persistence_states() -> None:
    result = await RecommendationRuntimePipeline().execute(
        tenant_id=TENANT,
        field_id=FIELD,
        context={"canonical_field_state": _state(10), "signals": {}, "tool_outputs": {}},
        recommendation_engine=_high_risk_engine,
    )
    assert result.event_delivery == "not_published"
    assert result.review_persistence == "not_persisted"
    # The witness: the review lives only in the instance that created it.
    assert InMemoryReviewRepository().get_review(result.review_id) is None


async def test_a_wired_broker_client_is_reported_as_published() -> None:
    """The state is derived from the publisher, not hard-coded to ``not_published``."""
    sent: list[str] = []

    class _BrokerClient:
        async def publish(self, subject: str, data: bytes) -> None:
            sent.append(subject)

    publisher = RecommendationEventPublisher(client=_BrokerClient(), enabled=True)
    result = await RecommendationRuntimePipeline(event_publisher=publisher).execute(
        tenant_id=TENANT,
        field_id=FIELD,
        context={"canonical_field_state": _state(10), "signals": {}, "tool_outputs": {}},
        recommendation_engine=_high_risk_engine,
    )
    _status, payload = rec_router._runtime_pipeline_outcome(result)
    assert sent == ["recommendation.created", "recommendation.review_required"]
    assert payload["runtime_pipeline"]["event_delivery"] == "published"
    assert payload["runtime_pipeline"]["events_published"] == 2
    # The review store is still in memory, so the review is still not persisted.
    assert payload["runtime_pipeline"]["review_persistence"] == "not_persisted"
    assert payload["runtime_pipeline"]["review_id"] is None


# ── Flag-ON cannot fall back to an engine that did not consume canonical evidence ──


def _scoped_state(*, field=FIELD, quality="verified", tenant=TENANT):
    from core.canonical_field_state import compose_canonical_field_state

    return compose_canonical_field_state(
        field_id=field,
        season_id="season-f7",
        as_of_time="2026-12-25T18:00:00+00:00",
        weather={"schema_version": "canonical_weather_state.v1", "quality_status": "validated"},
        water={
            "schema_version": "canonical_water_state.v1",
            "quality_status": quality,
            "tenant_id": tenant,
            "field_id": field,
            "season_id": "season-f7",
        },
        soil={"schema_version": "canonical_soil_state.v1", "quality_status": "verified"},
    ).to_dict()


async def _call_flag_route(monkeypatch, *, enabled=True, direct=False, field_id=FIELD):
    """The production route up to its connection: none is configured here, and none replaced."""
    import json

    import validate_observations

    from shared.ai.recommendation_runtime import flags

    user = _api_request().user
    if direct:
        req = rec_router.RecommendationRequest(
            field_id=field_id,
            farm_id="farm-f7",
            crop="wheat",
            tenant_id=TENANT,
            validation={"quality_grade": "READY"},
        )
    else:
        req = rec_router.FieldRecommendationRequest(
            field_id=field_id, farm_id="farm-f7", crop="wheat"
        )
    calls = []

    async def farm(_user, request):
        return request

    def legacy(_request):
        calls.append("legacy_engine")
        return ApiResponse(
            200, {"delivered": True}, enriched={"rec_id": "legacy"} if direct else None
        )

    async def persistence(*_args, **_kwargs):
        calls.append("persist")
        return True

    monkeypatch.setattr(flags, "ENABLE_RUNTIME_PIPELINE_CONSUMER", enabled)
    monkeypatch.setattr(rec_router, "on_the_fields_farm", farm)
    monkeypatch.setattr(platform_runtime, "_DB_POOL", None)
    monkeypatch.setattr(validate_observations, "validate", lambda _path: {"quality_grade": "READY"})
    monkeypatch.setattr(rec_router, "handle_recommendation_request", legacy)
    monkeypatch.setattr(rec_router, "_persist_recommendation", persistence)
    route = rec_router.recommendations if direct else rec_router.recommendations_for_field
    response = await route(req, user=user)
    return response.status_code, json.loads(response.body), calls


@pytest.mark.parametrize(
    "state_factory,code,status",
    [
        (lambda: None, 422, "blocked_missing_field_state"),
        (lambda: _scoped_state(quality="degraded"), 422, "blocked_ineligible_field_state"),
        (lambda: _scoped_state(field="other-field"), 503, "blocked_field_state_scope_mismatch"),
        (lambda: _scoped_state(tenant="other-tenant"), 503, "blocked_field_state_scope_mismatch"),
        (lambda: {**_scoped_state(), "eligibility": {}}, 503, "blocked_invalid_field_state"),
        (lambda: {**_scoped_state(), "water": None}, 503, "blocked_invalid_field_state"),
        (
            lambda: {**_scoped_state(), "season_id": "new-season"},
            503,
            "blocked_field_state_scope_mismatch",
        ),
        (
            lambda: {**_scoped_state(), "availability": {"weather": True, "soil": True}},
            503,
            "blocked_invalid_field_state",
        ),
    ],
)
def test_flag_on_never_downgrades_or_mislabels_state(state_factory, code, status):
    actual_code, body = _runtime_state_block(state_factory(), tenant_id=TENANT, field_id=FIELD)
    assert actual_code == code
    assert body["runtime_pipeline"]["status"] == status
    assert body["runtime_pipeline"]["event_delivery"] == "not_published"
    assert body["runtime_pipeline"]["events_published"] == 0
    assert "recommendation" not in body and "delivered" not in body
    assert "other-field" not in str(body) and "other-tenant" not in str(body)
    if status == "blocked_ineligible_field_state":
        assert body["runtime_pipeline"]["reasons"] == ["water_quality_degraded"]


def test_only_a_qualified_state_of_this_field_goes_on_to_the_pipeline():
    assert _runtime_state_block(_scoped_state(), tenant_id=TENANT, field_id=FIELD) is None


@pytest.mark.parametrize("direct", [False, True])
async def test_flag_on_owner_read_failure_is_not_a_legacy_request(monkeypatch, direct):
    code, body, calls = await _call_flag_route(monkeypatch, direct=direct)
    assert code == 503
    assert body["runtime_pipeline"]["status"] == "guarded_runtime_failed"
    assert body["runtime_pipeline"]["event_delivery"] == "unknown"
    assert calls == []
    assert "recommendation" not in body and "delivered" not in body


@pytest.mark.parametrize("direct", [False, True])
async def test_flag_off_retains_legacy_behavior(monkeypatch, direct):
    """Without a database the guarded path would answer 503: the legacy one never asks it."""
    code, body, calls = await _call_flag_route(monkeypatch, enabled=False, direct=direct)
    assert code == 200
    assert body == {"delivered": True, **({"persisted": True} if direct else {})}
    assert calls == ["legacy_engine"] + ["persist"] * direct


@pytest.mark.parametrize("direct", [False, True])
async def test_flag_on_requires_nonempty_field_context(monkeypatch, direct):
    code, body, calls = await _call_flag_route(monkeypatch, direct=direct, field_id=" ")
    assert code == 422
    assert body["runtime_pipeline"]["status"] == "blocked_missing_field_state"
    assert calls == []


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("other_tenant", [False, True])
async def test_direct_route_preserves_tenant_and_farm_denial(monkeypatch, enabled, other_tenant):
    from fastapi import HTTPException

    from shared.ai.recommendation_runtime import flags

    called = []

    async def farm(*_args):
        called.append("farm")
        raise HTTPException(403, "farm_access_denied")

    def engine(*_args):
        called.append("engine")
        raise AssertionError("authorization must precede engine")

    monkeypatch.setattr(flags, "ENABLE_RUNTIME_PIPELINE_CONSUMER", enabled)
    monkeypatch.setattr(rec_router, "on_the_fields_farm", farm)
    monkeypatch.setattr(rec_router, "handle_recommendation_request", engine)
    user = _api_request().user
    req = rec_router.RecommendationRequest(
        field_id=FIELD,
        farm_id="other-farm",
        crop="wheat",
        tenant_id="other-tenant" if other_tenant else TENANT,
        validation={"quality_grade": "READY"},
    )
    with pytest.raises(HTTPException) as exc:
        await rec_router.recommendations(req, user=user)
    assert exc.value.status_code == 403
    assert called == ([] if other_tenant else ["farm"])


async def test_flag_on_owner_import_failure_is_explicit_runtime_error(monkeypatch):
    import builtins
    import json

    from shared.ai.recommendation_runtime import flags

    original_import = builtins.__import__

    def fail_owner_import(name, *args, **kwargs):
        if name == "api.routers.internal_service":
            raise ImportError("owner module unavailable")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(flags, "ENABLE_RUNTIME_PIPELINE_CONSUMER", True)
    api_req = _api_request()
    req = rec_router.FieldRecommendationRequest(field_id=FIELD, farm_id="farm-f7", crop="wheat")
    with monkeypatch.context() as context:
        context.setattr(builtins, "__import__", fail_owner_import)
        response = await rec_router._run_guarded_runtime_pipeline(api_req.user, req, api_req)
    assert response.status_code == 503
    assert json.loads(response.body)["runtime_pipeline"]["status"] == "guarded_runtime_failed"
