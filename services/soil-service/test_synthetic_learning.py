"""Only explicitly marked, selected observations exclude learning on the new snapshot."""

import json

import pytest
from p4_governance import build_learning
from p4_measurement_fixtures import verified_pair
from profile_composer import compose_snapshot
from test_canonical_soil_profile import NOW, TENANT, row

from shared.contracts.soil.p4 import SoilExecutionRecord, SoilOutcomeRecord, SoilVerificationRecord

REASON = "synthetic_selected_evidence"


def snapshot(*observations):
    return compose_snapshot(
        tenant_id=TENANT, field_id="f1", observations=list(observations), now=NOW
    )


def learn(profile):
    ek, vk, ok, obs = verified_pair(TENANT, "f1")
    execution = SoilExecutionRecord(
        **ek,
        tenant_id=TENANT,
        field_id="f1",
        decision_id="decision",
        action_type="gypsum_rate",
        profile_hash=profile.profile_hash,
    )
    outcome = SoilOutcomeRecord(
        **ok,
        tenant_id=TENANT,
        field_id="f1",
        execution_id=execution.execution_id,
        verification_id="verification",
        effectiveness_score=0.5,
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
    return build_learning(
        outcome,
        execution,
        profile.model_dump(mode="json"),
        verification=verification,
        observations=obs,
    )


def ph():
    return row(obs_id="ph", prop="ph", value=7.1, source="laboratory")


@pytest.mark.parametrize("as_json", [True, False])
def test_selected_marker_excludes_training_but_preserves_measurement(as_json):
    metadata = {"synthetic": True, "uncertainty": {"sigma": 0.1}}
    marked = snapshot(ph() | {"provenance": json.dumps(metadata) if as_json else metadata})
    assert marked.profile_hash != snapshot(ph()).profile_hash
    assert marked.layers[0].properties["ph"].uncertainty == metadata["uncertainty"]
    assert marked.quality_gate.passed is True
    assert marked.status == snapshot(ph()).status
    result = learn(marked)
    assert not result.eligible_for_training
    assert result.exclusion_reasons == [REASON]


def test_two_selected_markers_produce_one_reason():
    ec = row(obs_id="ec", prop="ec", value=1.2, source="laboratory")
    marker = {"provenance": {"synthetic": True}}
    marked = snapshot(ph() | marker, ec | marker)
    assert marked.quality_gate.reasons.count(REASON) == 1
    assert learn(marked).exclusion_reasons == [REASON]


@pytest.mark.parametrize("metadata", [{}, {"synthetic": False}])
def test_unmarked_snapshot_is_unchanged(metadata):
    profile = snapshot(ph() | {"provenance": metadata})
    assert profile.profile_hash == snapshot(ph()).profile_hash
    assert learn(profile).eligible_for_training


@pytest.mark.parametrize("quality", ["accepted", "rejected"])
def test_unselected_marker_does_not_change_learning(quality):
    other = row(obs_id="other", prop="ph", value=7.1, source="sensor", quality=quality)
    profile = snapshot(ph(), other | {"provenance": {"synthetic": True}})
    assert profile.evidence_ids == ["ph"]
    assert REASON not in profile.quality_gate.reasons
    assert learn(profile).eligible_for_training
