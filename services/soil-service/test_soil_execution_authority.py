"""No execution evidence on bare claims, mismatched decisions or stale authorizations."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx

# main first: p4_workflow imports main, which registers every router. Importing the
# router module first leaves it half-initialised when main registers it, so its routes
# never reach the app and test_soil_router_decomposition_guard fails in the same run.
import main  # noqa: F401
import pytest
from fastapi import HTTPException
from routers import p4_workflow as api

from shared.contracts.soil.p4 import SoilExecutionRecord

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def execution():
    return SoilExecutionRecord(
        tenant_id="t",
        field_id="f",
        decision_id="d",
        season_id="s",
        action_type="sampling_plan",
        profile_hash="a" * 64,
        approved_by=["reviewer"],
        review_id="r",
        decision_value_digest="b" * 64,
        planned={"count": 1},
    )


def approval():
    now = datetime.now(UTC)
    return dict(
        authoritative=True,
        tenant_id="t",
        field_id="f",
        decision_id="d",
        season_id="s",
        action_type="sampling_plan",
        profile_hash="a" * 64,
        reviewed_by="reviewer",
        review_id="r",
        decision_value_digest="b" * 64,
        planned={"count": 1},
        reviewed_at=(now - timedelta(hours=1)).isoformat(),
        valid_until=(now + timedelta(days=1)).isoformat(),
    )


EXPECTED_STATUS = {
    "unavailable": 503,
    "no_token": 503,
    "blank": 422,
    "unknown": 422,
    "blank_decision": 422,
    "two_approvers": 422,
    "blank_review": 422,
    "bad_digest": 422,
    "path_decision": 422,
    "foreign_tenant": 403,
    "foreign_field": 403,
}


@pytest.mark.parametrize(
    "case",
    [
        "authoritative",
        "tenant_id",
        "field_id",
        "decision_id",
        "season_id",
        "action_type",
        "profile_hash",
        "reviewed_by",
        "review_id",
        "decision_value_digest",
        "planned",
        "valid_until",
        "reviewed_at",
        "missing",
        "unavailable",
        "no_token",
        "blank",
        "unknown",
        "blank_decision",
        "dual",
        "role",
        "two_approvers",
        "blank_review",
        "bad_digest",
        "path_decision",
        "foreign_tenant",
        "foreign_field",
        "positive",
    ],
)
async def test_execution_needs_current_owner_decision(monkeypatch, case):
    body = execution()
    owner = approval()
    if case in owner:
        owner[case] = {
            "planned": {"count": True},
            "authoritative": False,
            "valid_until": "2001-01-01T00:00:00+00:00",
            "reviewed_at": "2099-01-01T00:00:00+00:00",
        }.get(case, "other")
    if case == "blank":
        body.approved_by = [" "]
    if case == "unknown":
        body.action_type = owner["action_type"] = "unlisted"
    if case in {"role", "dual"}:
        body.action_type = owner["action_type"] = (
            "fertilizer_rate" if case == "role" else "leaching_requirement"
        )
    if case == "blank_decision":
        body.decision_id = " "
    if case == "two_approvers":
        body.approved_by = ["reviewer", "second"]
    if case == "blank_review":
        body.review_id = " "
    if case == "bad_digest":
        body.decision_value_digest = owner["decision_value_digest"] = "B" * 64
    if case == "path_decision":
        body.decision_id = owner["decision_id"] = "d/../x"
    if case == "foreign_tenant":
        body.tenant_id = owner["tenant_id"] = "other"
    if case == "foreign_field":
        body.field_id = owner["field_id"] = "other"
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", "" if case == "no_token" else "test-only")
    get = AsyncMock(
        return_value=httpx.Response({"missing": 404, "unavailable": 503}.get(case, 200), json=owner)
    )
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    monkeypatch.setattr(api, "_ctx", AsyncMock(return_value="t"))
    save = AsyncMock()
    monkeypatch.setattr(api, "_save_evidence", save)
    if case == "positive":
        await api.create_execution("f", body, "test")
        save.assert_awaited_once()
        assert get.await_args.kwargs["headers"]["X-Tenant-Id"] == "t"
    else:
        with pytest.raises(HTTPException) as exc:
            await api.create_execution("f", body, "test")
        # The exact status, not any refusal: a weaker earlier check must not hide behind a
        # later one (a blank approver refused only by the owner-proof comparison is 409).
        assert exc.value.status_code == EXPECTED_STATUS.get(case, 409)
        save.assert_not_awaited()
        if exc.value.status_code in {403, 422}:
            get.assert_not_awaited()


@pytest.mark.parametrize("case", ["missing", "stale", "blocked", "forbidden", "foreign", "quality"])
async def test_profile_checked_at_write(case):
    import p4_store

    record = execution()
    proof = approval()
    if case == "forbidden":
        record.action_type = proof["action_type"] = "crop_suitability"
    profile = dict(
        profile_id="p",
        profile_hash=record.profile_hash,
        tenant_id="t",
        field_id="f",
        effective_at="2026-01-01T00:00:00Z",
        data_available_at="2026-01-01T00:00:00Z",
        status="verified",
        evidence_level="lab_verified",
        layers=[{"depth_from_cm": 0, "depth_to_cm": 30}],
        completeness_score=1,
        quality_gate={"passed": case != "quality"},
        selection_policy_version="test",
        blocked_use=["sampling_plan"] if case == "blocked" else [],
        allowed_use=["sampling_plan"] if case == "forbidden" else [],
    )
    if case == "stale":
        profile["profile_hash"] = "d" * 64
    if case == "foreign":
        profile["tenant_id"] = "other"
    conn = AsyncMock()
    conn.fetchval.return_value = None if case == "missing" else profile
    with pytest.raises(p4_store.P4EvidenceWriteConflict):
        await p4_store._check_execution(
            conn,
            "t",
            "f",
            record.execution_id,
            {
                "decision_id": "d",
                "action_type": record.action_type,
                "profile_hash": record.profile_hash,
            },
            record.model_dump(mode="json"),
            proof,
        )
    conn.fetchval.assert_awaited_once()


@pytest.mark.parametrize(
    "action,canonical",
    [
        ("crop_suitability", "crop_selection"),
        ("irrigation_guidance", "irrigation_schedule"),
    ],
)
@pytest.mark.parametrize("blocked", [None, "original", "canonical"])
async def test_profile_composer_action_names(monkeypatch, action, canonical, blocked):
    import p4_governance
    import p4_store

    record = execution()
    proof = approval()
    record.action_type = proof["action_type"] = action
    profile = dict(
        profile_id="p",
        profile_hash=record.profile_hash,
        tenant_id="t",
        field_id="f",
        effective_at="2026-01-01T00:00:00Z",
        data_available_at="2026-01-01T00:00:00Z",
        status="verified",
        evidence_level="lab_verified",
        layers=[{"depth_from_cm": 0, "depth_to_cm": 30}],
        completeness_score=1,
        quality_gate={"passed": True},
        selection_policy_version="test",
        blocked_use=[] if blocked is None else [action if blocked == "original" else canonical],
        allowed_use=[canonical],
    )
    # Isolate permission vocabulary from the separate measured-depth and freshness gate.
    from types import SimpleNamespace

    monkeypatch.setattr(p4_governance, "evaluate_action", lambda *_: SimpleNamespace(allowed=True))
    conn = AsyncMock()
    conn.fetchval.return_value = profile
    check = p4_store._check_execution(
        conn,
        "t",
        "f",
        record.execution_id,
        {
            "decision_id": "d",
            "action_type": action,
            "profile_hash": record.profile_hash,
        },
        record.model_dump(mode="json"),
        proof,
    )
    if blocked:
        with pytest.raises(p4_store.P4EvidenceWriteConflict):
            await check
    else:
        await check


def _stamped(**stamps):
    return execution().model_copy(update=stamps)


@pytest.mark.parametrize(
    "stamps",
    [
        {"started_at": datetime.now(UTC) - timedelta(hours=2)},
        {"completed_at": datetime.now(UTC) + timedelta(hours=1)},
        {
            "started_at": datetime.now(UTC) - timedelta(minutes=10),
            "completed_at": datetime.now(UTC) - timedelta(minutes=20),
        },
    ],
    ids=["started_before_review", "completed_in_future", "started_after_completed"],
)
async def test_execution_window_must_sit_inside_the_approval(stamps):
    from execution_authority import _matches

    assert _matches(_stamped(), approval()) is True
    assert _matches(_stamped(**stamps), approval()) is False


@pytest.mark.parametrize("key", ["reviewed_at", "valid_until"])
async def test_unparseable_approval_time_is_refused(key):
    from execution_authority import _matches

    proof = approval()
    proof[key] = "not-a-time"
    assert _matches(execution(), proof) is False


async def test_execution_inside_the_window_matches():
    from execution_authority import _matches

    now = datetime.now(UTC)
    record = _stamped(
        started_at=now - timedelta(minutes=30), completed_at=now - timedelta(minutes=5)
    )
    assert _matches(record, approval()) is True


@pytest.mark.parametrize("placement", ["extra", "planned", "evidence", "manual"])
async def test_execution_refuses_unbound_advice(monkeypatch, placement):
    from fastapi import FastAPI

    receipt = "624ee5a8-a3a1-4651-9af0-c4f99066fc24"
    citation = {"advice_receipt_id": receipt}
    payload = execution().model_dump(mode="json")
    if placement == "extra":
        payload.update(citation)
    elif placement == "planned":
        payload["planned"].update(citation)
    elif placement == "evidence":
        payload["evidence_ids"] = [f"ai_advice:{receipt}"]
    monkeypatch.setattr(api, "_ctx", AsyncMock(return_value="t"))
    save = AsyncMock(return_value={"persisted": True})
    monkeypatch.setattr(api, "_save_evidence", save)
    remote = AsyncMock(return_value=approval())
    monkeypatch.setattr("execution_authority.require_approval", remote)
    app = FastAPI()
    app.include_router(api.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/v1/fields/f/soil/executions", json=payload)
    if placement == "manual":
        assert response.status_code == 201, response.text
        save.assert_awaited_once()
        return
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["reason"] == "advice_requires_governed_decision"
    save.assert_not_awaited()
    remote.assert_not_awaited()
