"""ADR-0055: a field task keeps no advice receipt, so a request that cites advice is refused.

No database: a request that passes the check goes on to its store and fails there. A store
function is given ``conn=None``, so its first statement fails; a route is given an address nobody
listens on. test_fm_task_authority_live_pg.py measures the task refusal on PostgreSQL.
"""

from __future__ import annotations

import sys
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = pytest.mark.unit

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.append(str(SERVICE_DIR))

pytest.importorskip("fastapi")

import fm_scouting_drafts as drafts  # noqa: E402
import fm_scouting_tasks as scouting  # noqa: E402
import fm_task_authority as task  # noqa: E402
import fm_task_inspection as inspection  # noqa: E402
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from fm_gateway import Caller  # noqa: E402

RECEIPT = "624ee5a8-a3a1-4651-9af0-c4f99066fc24"
CITATION = {"advice_receipt_id": RECEIPT}
REF = f"ai_advice:{RECEIPT}"
TENANT = "11111111-1111-4111-8111-111111111111"
NOBODY = "postgresql://nobody@127.0.0.1:1/none"


async def _refused(call) -> None:
    with pytest.raises(HTTPException) as caught:
        await call
    assert caught.value.status_code == 422
    assert caught.value.detail == {
        "code": "ADVICE_AUDIT_RECEIPT_REQUIRED",
        "reason": "advice_requires_governed_decision",
    }


async def _reaches_the_store(call) -> None:
    with pytest.raises(AttributeError, match="'NoneType' object has no attribute"):
        await call


def _create(body):
    return task.store_create(None, "t", task.TaskCreateRequest(**body), "k", "d", "platform")


# ── what the platform sends (api/routers/tasks.py) ──────────────────────────
WEATHER_TASK = {
    "field_id": "f",
    "task_type": "irrigation",
    "priority": 2,
    "recommended_date": "2026-12-27",
    "notes": "خطة مولّدة من Weather Operation Plan. النصيحة: نافذة مناسبة للري",
    "source_event_type": "WEATHER_OPERATION_PLAN",
    "source_agent": "weather-engine",
    "lat": 15.0,
    "lon": 44.0,
    "event_payload": {
        "source": "weather_operation_plan",
        "operation": "irrigation",
        "decision_id": "wxd-1",
    },
}
WORK_ORDER_TASK = {
    "field_id": "f",
    "task_type": "irrigation",
    "status": "pending",
    "source_event_type": "WORK_ORDER_CREATED",
    "source_agent": "work-order",
    "event_payload": {
        "source": "work_order",
        "work_order_id": str(uuid4()),
        "recommendation_id": "rec-1",
        "decision_id": "dec-1",
    },
}


@pytest.mark.parametrize("body", [WEATHER_TASK, WORK_ORDER_TASK], ids=["weather", "work-order"])
@pytest.mark.parametrize(
    "extra",
    [
        CITATION,
        {"event_payload": {"nested": [CITATION]}},
        {"notes": f"حسب {REF}"},
        {"source_agent": "ai-agronomist"},
    ],
    ids=["undeclared", "event-payload", "notes", "producer"],
)
async def test_a_task_that_cites_advice_is_refused_and_the_platforms_own_are_not(body, extra):
    await _refused(_create({**body, **extra}))
    await _reaches_the_store(_create(body))


def _update(**body):
    return task.store_update(None, "t", str(uuid4()), task.TaskUpdateRequest(**body), "platform")


async def test_an_update_that_cites_advice_is_refused_and_a_cancel_never_is():
    await _refused(_update(status="in_progress", notes=REF))
    await _refused(_update(status="completed", **CITATION))
    await _reaches_the_store(_update(status="in_progress", notes="بدأ العمل"))
    await _reaches_the_store(_update(status="cancelled", notes=REF, **CITATION))


@pytest.mark.parametrize(
    ("module", "method", "path", "caller", "body", "cited"),
    [
        (task, "POST", "/tasks", "sahool-platform", WORK_ORDER_TASK, {"notes": REF}),
        (task, "PATCH", f"/tasks/{RECEIPT}", "sahool-platform", {"notes": "n"}, {"notes": REF}),
        (
            scouting,
            "POST",
            "/scouting",
            "vegetation-analysis-service",
            {"anomaly_ref": "urn:sahool:anomaly:anomaly_0123456789abcdef01234567"}
            | {"field_id": "f", "season_id": "s"},
            {"reason_codes": [REF]},
        ),
    ],
    ids=["create", "update", "scouting"],
)
def test_the_routes_answer_the_refusal_not_an_unavailable_store(
    monkeypatch, module, method, path, caller, body, cited
):
    async def in_tx(connect, tenant, work):
        return await work(None)

    monkeypatch.setattr(module, "_in_tenant_tx", in_tx)
    app = FastAPI()
    app.include_router(module.build_router(lambda: TENANT, None))
    http = TestClient(app, headers={"X-Service-Name": caller, "Idempotency-Key": "a" * 64})
    refused = http.request(method, f"/internal/field-tasks{path}", json={**body, **cited})
    assert (refused.status_code, refused.json()["detail"]["reason"]) == (
        422,
        "advice_requires_governed_decision",
    )
    assert http.request(method, f"/internal/field-tasks{path}", json=body).status_code == 503


SCOUTING = {"anomaly_ref": "urn:sahool:anomaly:x", "field_id": "f", "season_id": "s"}


def _scout(service="vegetation-analysis-service", **extra):
    req = scouting.ScoutingTaskRequest(**SCOUTING, **extra)
    return scouting.store_create(None, "t", req, "k", "d", service)


async def test_a_scouting_task_that_cites_advice_is_refused():
    await _refused(_scout(reason_codes=[REF]))
    await _refused(_scout(geometry_ref=REF))
    # The row names the calling service as its source.
    await _refused(_scout(service="ai-agronomist"))
    await _reaches_the_store(_scout(reason_codes=["direction:decline"]))


def _caller(role="manager"):
    return Caller(tenant_id=TENANT, user_id="7", role=role)


def _inspections(caller):
    """Each inspection write with a body that cites nothing and its free field, if it has one."""
    ids = {"field_id": "f", "task_id": uuid4(), "caller": caller}
    return [
        (
            lambda **x: inspection.assign_pin_inspection(
                "f",
                "p",
                inspection.PinInspectionRequest(
                    assigned_to=7, due_at="2026-12-27T00:00:00+00:00", **x
                ),
                caller,
            ),
            None,
        ),
        (
            lambda **x: inspection.accept_inspection(
                req=inspection.InspectionRevision(expected_revision=0, **x), **ids
            ),
            None,
        ),
        (
            lambda **x: inspection.reassign_inspection(
                req=inspection.Reassignment(
                    **{"expected_revision": 0, "assigned_to": 8, "reason": "تبديل", **x}
                ),
                **ids,
            ),
            "reason",
        ),
        (
            lambda **x: inspection.record_inspection_finding(
                req=inspection.InspectionFinding(
                    **{"expected_revision": 1, "action": "submit", "reason": "تم", **x}
                ),
                **ids,
            ),
            "notes",
        ),
        (
            lambda **x: inspection.record_inspection_finding(
                req=inspection.InspectionFinding(
                    **{
                        "expected_revision": 2,
                        "action": "approve",
                        "reason": "سليم",
                        "evidence_version": 1,
                        **x,
                    }
                ),
                **ids,
            ),
            "reason",
        ),
    ]


async def _reaches_the_database(call) -> None:
    with pytest.raises(HTTPException) as caught:
        await call
    assert (caught.value.status_code, caught.value.detail) == (
        503,
        "field task database unavailable",
    )


@pytest.mark.parametrize(
    "which", range(5), ids=["assign", "accept", "reassign", "submit", "approve"]
)
async def test_an_inspection_write_that_cites_advice_is_refused(monkeypatch, which):
    monkeypatch.setenv("DATABASE_URL", NOBODY)
    write, free = _inspections(_caller())[which]
    await _refused(write(**CITATION))
    if free:
        await _refused(write(**{free: f"حسب {REF}"}))
    await _reaches_the_database(write())


@pytest.mark.parametrize("which", [3, 4], ids=["submit", "approve"])
async def test_who_may_not_write_a_finding_is_told_so_and_not_what_it_cites(monkeypatch, which):
    monkeypatch.setenv("DATABASE_URL", NOBODY)
    write, _ = _inspections(_caller(role="viewer"))[which]
    with pytest.raises(HTTPException) as caught:
        await write(**CITATION)
    assert caught.value.status_code == 403


async def test_sending_an_inspection_back_never_depends_on_the_check(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", NOBODY)
    body = {"expected_revision": 2, "action": "return", "evidence_version": 1}
    req = inspection.InspectionFinding(**body, reason=f"خالف {REF}", **CITATION)
    await _reaches_the_database(
        inspection.record_inspection_finding(
            field_id="f", task_id=uuid4(), req=req, caller=_caller()
        )
    )


async def test_a_draft_request_that_cites_advice_is_refused_before_the_advisor_is_asked(
    monkeypatch,
):
    """The advisor's own drafts cite no receipt: the request names an anomaly, and the signed
    approval names people and digests. Only an anomaly named like a receipt is refused."""
    asked = []

    async def bearer(*args):
        asked.append(args)
        raise HTTPException(401, "asked")

    monkeypatch.setattr(drafts, "assert_drafts_enabled", lambda: None)
    monkeypatch.setattr(drafts, "verified_draft_bearer", bearer)

    def request(anomaly):
        body = drafts.ScoutingDraftRequest(field_id="f", anomaly_ref=anomaly, anomaly_version=1)
        return drafts.request_scouting_draft(body, None, "k" * 16, caller=_caller())

    await _refused(request(f"urn:sahool:anomaly:{REF}"))
    assert asked == []
    with pytest.raises(HTTPException, match="asked"):
        await request("urn:sahool:anomaly:x")
    assert len(asked) == 1
