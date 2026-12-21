"""Profile selection and P4 training eligibility, with no training side effects."""

import json
from datetime import UTC, datetime

import pytest
from p4_governance import build_learning
from p4_measurement_fixtures import verified_pair
from profile_composer import compose_snapshot

from shared.contracts.soil.p4 import SoilExecutionRecord, SoilOutcomeRecord, SoilVerificationRecord

NOW = datetime(2026, 12, 1, tzinfo=UTC)
SCOPE = {"field_id": "test-field", "tenant_id": "11111111-1111-1111-1111-111111111111"}


def observation(provenance):
    return dict(
        observation_id="test-only",
        property="ph",
        value_json=7.4,
        unit="pH",
        depth_from_cm=0,
        depth_to_cm=30,
        observed_at=NOW,
        source_type="laboratory",
        source_id="same-source",
        confidence=0.8,
        quality_status="accepted",
        provenance=provenance,
    )


def project(*rows):
    snapshot = compose_snapshot(**SCOPE, observations=list(rows), now=NOW).model_dump(mode="json")
    ek, vk, ok, obs = verified_pair(SCOPE["tenant_id"], SCOPE["field_id"])
    execution = SoilExecutionRecord(
        **ek,
        **SCOPE,
        action_type="gypsum_rate",
        decision_id="test-decision",
        profile_hash=snapshot["profile_hash"],
    )
    outcome = SoilOutcomeRecord(
        **ok,
        **SCOPE,
        execution_id=execution.execution_id,
        verification_id="test-verification",
        effectiveness_score=1,
    )
    verification = SoilVerificationRecord(
        tenant_id=execution.tenant_id,
        field_id=execution.field_id,
        execution_id=execution.execution_id,
        verification_id=outcome.verification_id,
        before={"ec": 5},
        after={"ec": 4},
        **vk,
    )
    return snapshot, build_learning(
        outcome, execution, snapshot, verification=verification, observations=obs
    )


@pytest.mark.parametrize("prov", [{"synthetic": True}, '{"synthetic":true}'])
def test_synthetic_selected_blocks_training(prov):
    profile, result = project(observation(prov))
    assert not result.eligible_for_training
    assert "synthetic_selected_evidence" in result.exclusion_reasons
    assert profile["profile_hash"] != project(observation({}))[0]["profile_hash"]
    assert profile["quality_gate"]["passed"]


@pytest.mark.parametrize("prov", [{}, {"synthetic": False}, json.dumps({"synthetic": False})])
def test_control_preserves_pre_change_hash_and_eligibility(prov):
    profile, result = project(observation(prov))
    assert result.eligible_for_training
    assert (
        profile["profile_hash"]
        == "5f633f2fdc1f00e775db9f72d2f30cfeadea5cf037b3ffa93c5c0d2c59a88cba"
    )


def test_rejected_synthetic_not_selected():
    rejected = dict(
        observation({"synthetic": True}),
        observation_id="excluded",
        quality_status="rejected",
    )
    assert project(observation({}), rejected)[1].eligible_for_training


def test_synthetic_second_layer_blocks_entire_attribution():
    second = dict(
        observation({"synthetic": True}),
        observation_id="lower",
        depth_from_cm=30,
        depth_to_cm=60,
    )
    assert not project(observation({}), second)[1].eligible_for_training
