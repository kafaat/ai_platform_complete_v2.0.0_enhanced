"""P4 learning attribution must read the owner execution, outcome and original profile."""

import asyncio
import copy
from unittest.mock import AsyncMock

import main
import p4_store
import pytest
from fastapi import HTTPException
from routers.p4_workflow import create_learning

from shared.contracts.soil import SoilProfileSnapshot
from shared.contracts.soil.p4 import SoilExecutionRecord, SoilOutcomeRecord, SoilVerificationRecord

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "case,expected",
    [
        ("owner", 201),
        ("exact_profile", 201),
        ("no_verification", 201),
        ("altered_profile", 409),
        ("altered_execution", 409),
        ("altered_outcome", 409),
        ("other_field", 403),
        ("wrong_execution", 409),
        ("missing", 404),
        ("broken", 503),
        ("unowned", 403),
        ("malformed", 422),
    ],
)
def test_learning_uses_owner_records(monkeypatch, case, expected):
    tenant, field = "tenant-a", "pivot-a"
    profile = SoilProfileSnapshot.model_validate(
        dict(
            profile_id="profile-a",
            profile_hash="a" * 64,
            tenant_id=tenant,
            field_id=field,
            effective_at="2026-12-10T00:00:00Z",
            data_available_at="2026-12-10T00:00:00Z",
            status="verified",
            evidence_level="lab_verified",
            layers=[{"depth_from_cm": 0, "depth_to_cm": 30}],
            completeness_score=0.2,
            quality_gate={"passed": True},
            selection_policy_version="synthetic-test",
        )
    ).model_dump(mode="json")
    execution = SoilExecutionRecord(
        tenant_id=tenant,
        field_id=field,
        decision_id="decision-a",
        action_type="gypsum_rate",
        profile_hash=profile["profile_hash"],
        approved_by=["synthetic-reviewer"],
    ).model_dump(mode="json")
    verification = SoilVerificationRecord(
        tenant_id=tenant,
        field_id=field,
        execution_id=execution["execution_id"],
        before={"ec": 5.0},
        after={"ec": 4.0},
    ).model_dump(mode="json")
    outcome = SoilOutcomeRecord(
        tenant_id=tenant,
        field_id=field,
        execution_id=execution["execution_id"],
        verification_id=None if case == "no_verification" else verification["verification_id"],
        effectiveness_score=0.6,
        metrics={"effectiveness_score": 0.99},
    ).model_dump(mode="json")
    records = {"execution": execution, "outcome": outcome, "profile": profile}
    if case != "no_verification":
        records["verification"] = verification
    payload = {"execution": copy.deepcopy(execution), "outcome": copy.deepcopy(outcome)}
    if case == "exact_profile":
        payload["soil_profile"] = copy.deepcopy(profile)
    elif case == "altered_profile":
        payload["soil_profile"] = {"profile_hash": profile["profile_hash"]}
    elif case == "altered_execution":
        payload["execution"]["action_type"] = "fertilizer_rate"
    elif case == "altered_outcome":
        payload["outcome"]["effectiveness_score"] = 0.99
    elif case == "other_field":
        payload["outcome"]["field_id"] = "pivot-b"
    elif case == "wrong_execution":
        payload["outcome"]["execution_id"] = "different-execution"
    elif case == "malformed":
        payload.pop("outcome")
    read = AsyncMock(return_value=None if case == "missing" else records)
    if case == "broken":
        read.side_effect = p4_store.LearningSourceMismatch("invalid stored evidence")
    write = AsyncMock(side_effect=lambda *args, **kwargs: kwargs["payload"])
    monkeypatch.setattr(main, "AGENT_TOKEN", "synthetic-token")
    monkeypatch.setattr(main, "_pool", object())
    monkeypatch.setattr(
        main, "_require_field_tenant", AsyncMock(return_value=None if case == "unowned" else tenant)
    )
    monkeypatch.setattr(p4_store, "get_p4_learning_inputs", read)
    monkeypatch.setattr(p4_store, "save", write)
    token = main._REQ_TENANT.set(tenant)
    try:
        command = create_learning(field, payload, "synthetic-token")
        if expected == 201:
            result = asyncio.run(command)
            assert result["feature_snapshot"]["layers"] == profile["layers"]
            assert result["feature_snapshot"]["profile_hash"] == profile["profile_hash"]
            assert result["target_metrics"]["effectiveness_score"] == 0.6
            assert result["eligible_for_training"] is (case != "no_verification")
            read.assert_awaited_once()
            write.assert_awaited_once()
        else:
            with pytest.raises(HTTPException) as exc:
                asyncio.run(command)
            assert exc.value.status_code == expected
            write.assert_not_awaited()
    finally:
        main._REQ_TENANT.reset(token)
