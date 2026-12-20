"""No execution evidence on bare claims, mismatched decisions or stale authorizations."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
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
        assert exc.value.status_code in {409, 422, 503}
        save.assert_not_awaited()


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
        blocked_use=[]
        if blocked is None
        else [action if blocked == "original" else canonical],
        allowed_use=[canonical],
    )
    # Isolate permission vocabulary from the separate measured-depth and freshness gate.
    from types import SimpleNamespace

    monkeypatch.setattr(
        p4_governance, "evaluate_action", lambda *_: SimpleNamespace(allowed=True)
    )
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
