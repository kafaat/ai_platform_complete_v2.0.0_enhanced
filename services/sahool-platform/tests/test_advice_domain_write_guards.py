"""ADR-0055: a domain write that keeps no advice receipt refuses a body that cites advice.

The refusal comes before any write. A body that cites nothing goes on as before, and so does a
request that stops, closes, cancels or rejects, whatever it cites: those reach the database, which
here is an address nobody listens on.
"""

import math

import asyncpg
import pytest
from api import platform_runtime
from api.api_models import (
    OutcomeRecordRequest,
    PestEscalationRequest,
    PinCreateRequest,
    TaskUpdateRequest,
    refuse_unbound_advice,
)
from api.field_models import ActivityWriteRequest
from api.irrigation_models import ValveRequest, ValveStateRequest
from api.routers import (
    decision_dispatch,
    decision_record,
    decision_review,
    fields,
    irrigation,
    pest_escalation,
    prescriptions,
    recommendations,
    sync,
    tasks,
    weather,
)
from core.canonical_schemas import UserRole, UserSchema
from core.offline_first import OfflineQueue
from fastapi import HTTPException, Response

pytestmark = pytest.mark.unit
_RECEIPT = "624ee5a8-a3a1-4651-9af0-c4f99066fc24"
_CITATION = {"advice_receipt_id": _RECEIPT}
_REF = f"ai_advice:{_RECEIPT}"
_USER = UserSchema(
    user_id="7",
    tenant_id="00000000-0000-0000-0000-0000000000a5",
    role=UserRole.OWNER,
    name_ar="مالك",
)
_REFUSAL = {
    "code": "ADVICE_AUDIT_RECEIPT_REQUIRED",
    "reason": "advice_requires_governed_decision",
}


@pytest.fixture
async def unreachable(monkeypatch):
    """A real pool on an address nobody listens on: a request that reaches the database fails."""
    pool = await asyncpg.create_pool("postgresql://nobody@127.0.0.1:1/none", min_size=0)
    monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
    yield pool
    pool.terminate()


async def _reaches_the_database(call) -> None:
    with pytest.raises((HTTPException, OSError)) as caught:
        await call
    if isinstance(caught.value, HTTPException):
        assert caught.value.status_code == 503, caught.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint,kwargs",
    [
        (irrigation.register_valve, {"req": ValveRequest(name="v", **_CITATION)}),
        (
            irrigation.set_valve_state,
            {"valve_id": "v", "req": ValveStateRequest(status="open", **_CITATION)},
        ),
        (
            weather.weather_create_task_from_operation_plan,
            {"req": weather.WeatherTaskFromPlanRequest(field_id="f", lat=1, lon=1, **_CITATION)},
        ),
        (
            weather.weather_recommendation_from_operation_plan,
            {
                "req": weather.WeatherRecommendationFromPlanRequest(
                    field_id="f", lat=1, lon=1, **_CITATION
                )
            },
        ),
        (
            pest_escalation.pest_escalation_run,
            {"req": PestEscalationRequest(workflow_id="w", evidence_ref=f"ai_advice:{_RECEIPT}")},
        ),
        (
            prescriptions.create_prescription,
            {
                "field_id": "f",
                "req": prescriptions.PrescriptionCreateRequest(
                    prescription_id="p", name="p", **_CITATION
                ),
            },
        ),
        (
            recommendations.record_recommendation_outcome,
            {"req": OutcomeRecordRequest(crop="wheat", field_id="f", **_CITATION)},
        ),
        (
            tasks.update_task,
            {"task_id": "t", "req": TaskUpdateRequest(notes=f"ai_advice:{_RECEIPT}")},
        ),
        (
            fields.create_activity,
            {
                "field_id": "f",
                "response": Response(),
                "body": ActivityWriteRequest(activity_type="irrigation", details=_CITATION),
            },
        ),
        (
            fields.create_pin,
            {
                "field_id": "f",
                "req": PinCreateRequest(
                    pin_id="p", field_id="f", lat=1, lng=1, issue_category="pest", **_CITATION
                ),
            },
        ),
        (
            decision_dispatch.record_execution_outcome,
            {
                "req": decision_dispatch.LedgerRecordRequest(
                    decision_id="d", outcome="executed", detail=_CITATION
                )
            },
        ),
        (
            decision_record.record_outcome,
            {"req": decision_record.OutcomeRecordRequest(decision_id="d", **_CITATION)},
        ),
        (
            decision_review.create_decision_execution_plan,
            {
                "decision_id": "d",
                "req": decision_review.ExecutionPlanRequest(
                    review_id="r",
                    candidate_lineage_id="l",
                    operation_type="irrigation",
                    idempotency_key="k",
                    constraints={"nested": [_CITATION]},
                ),
            },
        ),
    ],
)
async def test_declared_advice_refused_before_any_owner_call(endpoint, kwargs, monkeypatch):
    monkeypatch.setattr(decision_dispatch, "_dispatch_enabled", lambda: True)
    # None deliberately cannot authorize a tenant or open an owner connection.
    # Actual HTTP routes execute the user dependency before reaching this guard.
    with pytest.raises(HTTPException) as exc:
        await endpoint(**kwargs, user=None)
    assert exc.value.status_code == 422
    assert exc.value.detail == _REFUSAL


@pytest.mark.parametrize(
    ("model", "body"),
    [
        (TaskUpdateRequest, {"status": "in_progress"}),
        (ActivityWriteRequest, {"activity_type": "irrigation"}),
        (decision_dispatch.LedgerRecordRequest, {"decision_id": "d", "outcome": "executed"}),
        (
            decision_review.ExecutionPlanRequest,
            {"review_id": "r", "candidate_lineage_id": "l", "operation_type": "irrigation"}
            | {"idempotency_key": "k"},
        ),
    ],
    ids=["task", "activity", "ledger", "execution-plan"],
)
def test_a_citation_the_model_would_drop_is_refused_and_not_dropped(model, body):
    refuse_unbound_advice(model(**body))
    with pytest.raises(HTTPException) as exc:
        refuse_unbound_advice(model(**body, **_CITATION))
    assert exc.value.detail == _REFUSAL


def test_body_limit_and_undeclared_keys_and_manual_compatibility():
    refuse_unbound_advice(ValveRequest(name="manual"))
    assert (
        ValveRequest(name="manual", harmless_extra=True).model_dump()
        == ValveRequest(name="manual").model_dump()
    )
    with pytest.raises(HTTPException) as exc:
        refuse_unbound_advice(ValveRequest(name="v", extra={"big": "x" * 5_000_001}))
    assert exc.value.detail["reason"] == "body_too_large_to_check"


def _polygon(points: int) -> dict:
    ring = [
        [44 + math.cos(2 * math.pi * i / points), 15 + math.sin(2 * math.pi * i / points)]
        for i in range(points)
    ]
    return {"type": "Polygon", "coordinates": [[*ring, ring[0]]]}


def _zones(count: int, points: int) -> list[dict]:
    return [
        {
            "geometry": _polygon(points),
            "rate": 120.5,
            "unit": "kg/ha",
            "zone_id": f"zone-{n}",
            "source_lineage": {"kind": "manual", "season": "2026"},
        }
        for n in range(count)
    ]


# These routes take a body of any size (nginx allows 50 MB). None of these cites advice.
_LARGE = {
    "one zone of 60,000 points": lambda: prescriptions.PrescriptionCreateRequest(
        prescription_id="p", name="p", zones=_zones(1, 60_000)
    ),
    "a grid of 5,000 zones": lambda: prescriptions.PrescriptionCreateRequest(
        prescription_id="p", name="p", zones=_zones(5_000, 5)
    ),
    "a track of 60,000 points in the details": lambda: ActivityWriteRequest(
        activity_type="irrigation",
        details={
            "track": [[44.1, 15.2, 1800.0]] * 60_000,
            "points": [{"lat": 15.2, "lng": 44.1}] * 60_000,
        },
    ),
    "a pin with a 6 MB photo": lambda: PinCreateRequest(
        pin_id="p",
        field_id="f",
        lat=1,
        lng=1,
        issue_category="pest",
        photo_uri="data:image/jpeg;base64," + "Zm9v" * 2_000_000,
    ),
    "a weather plan": lambda: weather.WeatherTaskFromPlanRequest(
        field_id="f", lat=15, lon=44, hours=",".join(map(str, range(240))), notes="ملاحظة " * 9_000
    ),
}


@pytest.mark.parametrize("large", _LARGE)
def test_a_large_body_that_cites_nothing_is_not_refused(large):
    refuse_unbound_advice(_LARGE[large]())


@pytest.mark.parametrize(
    "hidden",
    [
        {"source_lineage": {"evidence_refs": [_REF]}},
        {"geometry": {**_polygon(60_000), "properties": _CITATION}},
        {"zone_id": _REF},
    ],
    ids=["lineage", "geometry", "zone-id"],
)
def test_a_citation_beside_a_large_polygon_is_still_found(hidden):
    zones = [*_zones(3, 20_000), {**_zones(1, 5)[0], **hidden}]
    with pytest.raises(HTTPException) as exc:
        refuse_unbound_advice(
            prescriptions.PrescriptionCreateRequest(prescription_id="p", name="p", zones=zones)
        )
    assert exc.value.detail == _REFUSAL


def _activity(transition):
    return fields.create_activity(
        "f",
        ActivityWriteRequest(
            activity_id="act_1",
            transition=transition,
            expected_version=1,
            reason=f"حسب {_REF}",
            **_CITATION,
        ),
        Response(),
        idem=None,
        user=_USER,
    )


def _valve(status):
    return irrigation.set_valve_state(
        "v", ValveStateRequest(status=status, **_CITATION), idem=None, user=_USER
    )


def _task(status):
    return tasks.update_task(
        "0b7e7f0e-5d0a-4c55-9d55-0000000a0055",
        TaskUpdateRequest(status=status, notes=_REF, **_CITATION),
        user=_USER,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("write", "stops", "goes_on"),
    [
        (_valve, "closed", "open"),
        (_task, "cancelled", "in_progress"),
        (_activity, "cancel", "start"),
        (_activity, "skip", "complete"),
    ],
    ids=["valve-closed", "task-cancelled", "activity-cancel", "activity-skip"],
)
async def test_a_stop_reaches_the_database_with_a_citation_in_the_body(
    unreachable, write, stops, goes_on
):
    with pytest.raises(HTTPException) as exc:
        await write(goes_on)
    assert exc.value.detail == _REFUSAL
    await _reaches_the_database(write(stops))


@pytest.mark.asyncio
async def test_rejecting_a_pest_escalation_never_depends_on_the_check(monkeypatch):
    monkeypatch.setattr(platform_runtime, "_DB_POOL", None)
    ran = []

    def store(_tenant):
        ran.append(True)
        raise HTTPException(503, "reached the workflow store")

    monkeypatch.setattr(pest_escalation, "_get_workflow_store", store)

    def run(status):
        req = PestEscalationRequest(workflow_id="w", approval_status=status, **_CITATION)
        return pest_escalation.pest_escalation_run(req, user=_USER)

    for status in ("approved", None):
        with pytest.raises(HTTPException) as exc:
            await run(status)
        assert exc.value.detail == _REFUSAL
    assert ran == []
    with pytest.raises(HTTPException, match="reached the workflow store"):
        await run("rejected")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "model"),
    [
        (weather.weather_create_task_from_operation_plan, weather.WeatherTaskFromPlanRequest),
        (
            weather.weather_recommendation_from_operation_plan,
            weather.WeatherRecommendationFromPlanRequest,
        ),
    ],
    ids=["task", "recommendation"],
)
async def test_a_dry_run_saves_nothing_so_it_is_not_refused(monkeypatch, route, model):
    async def plan(**_):
        raise HTTPException(503, "asked for the plan")

    monkeypatch.setattr(weather, "weather_operation_plan", plan)
    body = {"field_id": "f", "lat": 15, "lon": 44, **_CITATION}
    with pytest.raises(HTTPException, match="asked for the plan"):
        await route(model(**body, dry_run=True), user=_USER)
    with pytest.raises(HTTPException) as exc:
        await route(model(**body), user=_USER)
    assert exc.value.detail == _REFUSAL


# ── POST /sync keeps each operation with its payload ────────────────────────


def _op(kind, op_id, payload, **beside):
    return {"kind": kind, "op_id": op_id, "payload": payload, **beside}


_IDS = [f"6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a{n:02d}" for n in range(12)]


@pytest.mark.asyncio
async def test_sync_does_not_keep_an_operation_that_cites_advice(monkeypatch):
    queue = OfflineQueue(max_per_tenant=100)
    monkeypatch.setattr(platform_runtime, "_DB_POOL", None)
    monkeypatch.setattr(sync, "_OFFLINE_QUEUE", queue)
    cited = [
        _op("observation_create", _IDS[0], {"note": _REF}),
        _op("activity_complete", _IDS[1], {"activity_id": "a", "details": [_CITATION]}),
        _op("task_update", _IDS[2], {"task_id": "t", "status": "in_progress", "notes": _REF}),
        _op("field.update", _IDS[3], {"field_id": "f", "name": "n", **_CITATION}),
        # The kept operation would lose a citation written beside its payload.
        _op("outcome_record", _IDS[4], {"decision_id": "d"}, **_CITATION),
    ]
    kept = [
        _op("observation_create", _IDS[5], {"note": "مشاهدة"}),
        _op("activity_skip", _IDS[6], {"activity_id": "a", "reason": _REF}),
        _op("task_update", _IDS[7], {"task_id": "t", "status": "cancelled", "notes": _REF}),
    ]
    request = sync.SyncBatchRequest(operations=[*cited, *kept])
    out = await sync.sync(request, user=_USER, since=None)

    # One cited operation does not hold back the rest of the device's batch.
    assert {op.op_id for op in queue.peek_pending(_USER.tenant_id, limit=100)} == set(_IDS[5:8])
    assert [out["op_status"][i] for i in _IDS[:8]] == [
        *["advice_requires_governed_decision"] * 5,
        *["queued"] * 3,
    ]
    assert (out["advice_refused"], out["queued"]) == (5, 3)
    assert out["op_ids"] == _IDS[:8]
    assert "5 مرفوضة" in out["reason_ar"]

    only = sync.SyncBatchRequest(operations=[cited[0]])
    queue.reset(_USER.tenant_id)
    assert "✅" not in (await sync.sync(only, user=_USER, since=None))["reason_ar"]


@pytest.mark.asyncio
async def test_review_approval_cannot_inject_advice_rejection_and_manual_reach_owner(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    class ReachedOwner(Exception):
        pass

    def owner(*_args, **_kwargs):
        raise ReachedOwner

    user = SimpleNamespace(tenant_id="t", user_id="reviewer")
    monkeypatch.setattr(
        decision_review, "signed_review_approver", AsyncMock(return_value=(user, {}))
    )
    monkeypatch.setattr(decision_review.farm_scope, "granted", owner)
    base = {"candidate_lineage_id": "lin", "idempotency_key": "id"}
    for marker in ({"reason": f"ai_advice:{_RECEIPT}"}, {"nested": [_CITATION]}):
        req = decision_review.DecisionReviewRequest(action="approve", **base, **marker)
        with pytest.raises(HTTPException) as exc:
            await decision_review.review_decision_candidate("d", req, user=user)
        assert exc.value.status_code == 422
        assert exc.value.detail["reason"] == "advice_requires_governed_decision"
    for action, extra in (("approve", {}), ("reject", {"reason": f"ai_advice:{_RECEIPT}"})):
        with pytest.raises(ReachedOwner):
            await decision_review.review_decision_candidate(
                "d",
                decision_review.DecisionReviewRequest(action=action, **base, **extra),
                user=user,
            )


@pytest.mark.asyncio
async def test_verify_outcome_bff_refuses_raw_undeclared_citation():
    req = decision_review.ExecutionOutcomeVerificationRequest(
        execution_plan_id="p",
        dispatch_authorization_id="a",
        decision_id="d",
        receipt_id="physical-receipt",
        verification_state="verified_failure",
        evidence_snapshot_id="snapshot",
        idempotency_key="k",
        **_CITATION,
    )
    with pytest.raises(HTTPException) as exc:
        await decision_review.verify_execution_outcome_boundary("x", req, user=None)
    assert exc.value.status_code == 422
    assert exc.value.detail["reason"] == "advice_requires_governed_decision"
