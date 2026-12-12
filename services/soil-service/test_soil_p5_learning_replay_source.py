"""P5 must replay the owner's P4 derivation, not trust historical learning labels."""

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock

import p4_store
import pytest
from p4_governance import build_learning

from shared.contracts.soil.p4 import SoilExecutionRecord, SoilOutcomeRecord, SoilVerificationRecord
from shared.contracts.soil.profile import SoilProfileSnapshot

pytestmark = pytest.mark.unit


def owner_row(*, verified=True):
    tenant, field = "tenant-a", "pivot-a"
    profile = SoilProfileSnapshot(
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
    ).model_dump(mode="json")
    execution = SoilExecutionRecord(
        tenant_id=tenant, field_id=field, decision_id="decision-a", action_type="gypsum_rate",
        profile_hash=profile["profile_hash"], approved_by=["synthetic-reviewer"],
    )
    verification = SoilVerificationRecord(
        tenant_id=tenant, field_id=field, execution_id=execution.execution_id,
        before={"ec": 5.0}, after={"ec": 4.0},
    )
    outcome = SoilOutcomeRecord(
        tenant_id=tenant, field_id=field, execution_id=execution.execution_id,
        verification_id=verification.verification_id if verified else None,
        effectiveness_score=0.6, metrics={"yield_delta": 0.1},
    )
    learning = build_learning(outcome, execution, profile).model_dump(mode="json")
    row = {key: learning[key] for key in (
        "learning_id", "tenant_id", "field_id", "outcome_id", "execution_id",
        "source_profile_hash", "eligible_for_training", "action_type",
    )}
    row.update(
        payload=deepcopy(learning), lineage_valid=True, execution=execution.model_dump(mode="json"),
        outcome=outcome.model_dump(mode="json"), profile=profile,
        verification=verification.model_dump(mode="json") if verified else None,
        decision_id=execution.decision_id, profile_hash=profile["profile_hash"],
        verification_id=outcome.verification_id, profile_id=profile["profile_id"],
        status=profile["status"], evidence_level=profile["evidence_level"],
    )
    return row


@pytest.mark.parametrize("case", [
    "valid", "unverified", "forged_features", "forged_targets", "forged_eligibility",
    "forged_exclusions", "bad_time", "parent_mismatch", "profile_mismatch",
    "invalid_verification", "missing_profile", "missing",
])
def test_p5_replays_owner_learning(case):
    row = owner_row(verified=case not in {"unverified", "forged_eligibility"})
    if case == "forged_features":
        row["payload"]["feature_snapshot"]["layers"][0]["depth_to_cm"] = 90
    elif case == "forged_targets":
        row["payload"]["target_metrics"]["effectiveness_score"] = 0.99
    elif case == "forged_eligibility":
        row["eligible_for_training"] = row["payload"]["eligible_for_training"] = True
        row["payload"]["exclusion_reasons"] = []
    elif case == "forged_exclusions":
        row["payload"]["exclusion_reasons"] = ["not-produced-by-engine"]
    elif case == "bad_time":
        row["payload"].pop("created_at")
    elif case == "parent_mismatch":
        row["outcome"]["field_id"] = "pivot-b"
    elif case == "profile_mismatch":
        row["profile"]["tenant_id"] = "tenant-b"
    elif case == "invalid_verification":
        row["verification"].update(before={}, after={})
    elif case == "missing_profile":
        row["lineage_valid"] = False
    snapshot = deepcopy(row)
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.fetchrow = AsyncMock(return_value=None if case == "missing" else row)
    pool = MagicMock()
    pool.acquire.return_value.__aenter__.return_value = conn
    command = p4_store.get_learning_attribution(
        pool, learning_id=row["learning_id"], tenant_id=row["tenant_id"]
    )
    if case in {"valid", "unverified", "missing"}:
        result = asyncio.run(command)
        assert result == (None if case == "missing" else snapshot["payload"])
    else:
        with pytest.raises(p4_store.LearningSourceMismatch):
            asyncio.run(command)
    assert row == snapshot
    assert conn.fetchrow.await_count == 1
    assert conn.execute.await_count == 1
    assert conn.fetchrow.await_args.args[1:] == (row["learning_id"], row["tenant_id"])
