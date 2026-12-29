from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from sahool_platform_path import ensure_platform_path

pytestmark = pytest.mark.unit
ensure_platform_path()

from api.canonical_phenology_state import (  # noqa: E402
    PhenologyEvidenceScope,
    PhenologyObservation,
    RemoteSensingStageEvidence,
    build_canonical_phenology_state,
)

D1 = "a" * 64
D2 = "b" * 64
NOW = datetime(2026, 2, 10, 12, tzinfo=UTC)


def obs(
    stage="development", *, days_ago=1, confidence=0.9, source="field_scout", oid="o1", digest=D1
):
    return PhenologyObservation(
        observation_id=oid,
        source=source,
        stage=stage,
        observed_at=NOW - timedelta(days=days_ago),
        confidence=confidence,
        evidence_digest=digest,
    )


def base(**extra):
    args = dict(
        tenant_id="t1",
        field_id="f1",
        season_id="s1",
        crop="wheat",
        cultivar_id="bahouth-3",
        sowing_date=date(2025, 12, 20),
        as_of=NOW,
        accumulated_gdd=430,
    )
    args.update(extra)
    return build_canonical_phenology_state(**args)


def test_recent_field_observation_is_authoritative():
    state = base(observations=[obs()])
    assert state.status == "observed"
    assert state.canonical_stage == "development"
    assert state.observed_stage == "development"
    assert state.confidence == 0.9
    assert state.evidence_digests == (D1,)


def test_prediction_is_used_when_observation_is_absent():
    state = base()
    assert state.status == "predicted"
    assert state.canonical_stage in {"initial", "development", "mid", "late"}
    assert state.observed_stage is None
    assert state.confidence in {0.45, 0.65}


def test_low_confidence_observation_does_not_override_prediction():
    state = base(observations=[obs(confidence=0.4)])
    assert state.status == "predicted"
    assert "LOW_CONFIDENCE_OBSERVATION:o1" in state.limitations


@pytest.mark.parametrize(("confidence", "status"), [(0.70, "observed"), (0.69, "predicted")])
def test_an_observation_counts_from_a_confidence_of_seven_tenths(confidence, status):
    assert base(observations=[obs(confidence=confidence)]).status == status


def test_stale_observation_does_not_override_prediction():
    state = base(observations=[obs(days_ago=30)])
    assert state.status == "predicted"
    assert "STALE_OBSERVATION:o1" in state.limitations


def test_conflicting_recent_high_confidence_observations_block_state():
    state = base(
        observations=[obs("development", oid="o1"), obs("mid", oid="o2", days_ago=2, digest=D2)]
    )
    assert state.status == "blocked"
    assert state.canonical_stage is None
    assert "CONFLICTING_HIGH_CONFIDENCE_OBSERVATIONS" in state.limitations
    assert state.evidence_digests == (D1, D2)
    assert state.observation_ids == ("o1", "o2")


def test_remote_sensing_can_support_but_not_override_field_observation():
    remote = RemoteSensingStageEvidence(
        stage="development", observed_at=NOW, confidence=0.8, evidence_digest=D2
    )
    state = base(observations=[obs()], remote_sensing=remote)
    assert state.canonical_stage == "development"
    assert state.confidence == pytest.approx(0.98)
    assert set(state.evidence_digests) == {D1, D2}

    divergent = RemoteSensingStageEvidence(
        stage="mid", observed_at=NOW, confidence=0.9, evidence_digest=D2
    )
    state2 = base(observations=[obs()], remote_sensing=divergent)
    assert state2.canonical_stage == "development"
    assert "REMOTE_SENSING_STAGE_DIVERGENCE" in state2.limitations


def test_future_and_unknown_observations_fail_closed():
    future = PhenologyObservation("future", "field_scout", "mid", NOW + timedelta(days=1), 0.9, D1)
    unknown = PhenologyObservation("unknown", "field_scout", "invented", NOW, 0.9, D2)
    state = base(observations=[future, unknown])
    assert state.status == "predicted"
    assert "FUTURE_OBSERVATION:future" in state.limitations
    assert "UNKNOWN_STAGE:unknown" in state.limitations


def test_unknown_crop_is_blocked_not_fabricated():
    state = base(crop="not-a-real-crop", accumulated_gdd=None)
    assert state.status == "blocked"
    assert state.canonical_stage is None
    assert "UNKNOWN_CROP_CARD" in state.limitations


def test_digest_is_deterministic_for_same_evidence():
    a = base(observations=[obs()])
    b = base(observations=[obs()])
    assert a.state_digest == b.state_digest
    assert len(a.state_digest) == 64


def test_rejects_naive_time_negative_gdd_and_duplicate_ids():
    with pytest.raises(ValueError, match="timezone-aware"):
        base(as_of=datetime(2026, 2, 10, 12))
    with pytest.raises(ValueError, match="accumulated_gdd"):
        base(accumulated_gdd=-1)
    with pytest.raises(ValueError, match="duplicate observation_id"):
        base(observations=[obs(), obs(stage="mid")])


def test_older_independent_observation_is_retained_and_order_is_immaterial():
    observations = [obs(), obs(oid="o2", digest=D2, days_ago=2, confidence=0.8)]
    state = base(observations=observations)
    assert state.confidence == 0.9
    assert state.evidence_digests == (D1, D2)
    assert base(observations=reversed(observations)) == state


@pytest.mark.parametrize(
    ("days_ago", "digest", "confidence", "reason"),
    [
        (30, D2, 0.9, "STALE_REMOTE_SENSING_EVIDENCE"),
        (53, D2, 0.9, "PRE_SOWING_REMOTE_SENSING_EVIDENCE"),
        (1, D1, 0.9, "DUPLICATE_REMOTE_SENSING_DIGEST"),
        (1, D2, 0.4, "LOW_CONFIDENCE_REMOTE_SENSING_EVIDENCE"),
    ],
)
def test_only_fresh_independent_remote_evidence_can_raise_confidence(
    days_ago, digest, confidence, reason
):
    remote = RemoteSensingStageEvidence(
        "development", NOW - timedelta(days=days_ago), confidence, digest
    )
    state = base(observations=[obs()], remote_sensing=remote)
    assert state.confidence == 0.9
    assert state.evidence_digests == (D1,)
    assert reason in state.limitations


def test_recent_observation_before_sowing_remains_raw_only():
    state = base(observations=[obs(days_ago=2)], sowing_date=NOW.date() - timedelta(days=1))
    assert state.status == "predicted"
    assert state.observation_ids == ("o1",)
    assert state.evidence_digests == ()
    assert "PRE_SOWING_OBSERVATION:o1" in state.limitations


def test_duplicate_field_digest_cannot_raise_confidence_or_count_as_independent_conflict():
    state = base(observations=[obs(), obs(oid="a", confidence=0.99)])
    assert state.confidence == 0.9
    assert state.evidence_digests == (D1,)
    conflicting = base(observations=[obs(), obs(stage="mid", oid="o2")])
    assert conflicting.status == "blocked"
    assert "CONFLICTING_DUPLICATE_OBSERVATION_DIGEST" in conflicting.limitations
    assert "CONFLICTING_HIGH_CONFIDENCE_OBSERVATIONS" not in conflicting.limitations


def test_digest_binds_observation_time_even_if_stage_and_confidence_agree():
    original = base(observations=[obs()])
    rescoped = base(observations=[obs(days_ago=2)])
    assert original.canonical_stage == rescoped.canonical_stage
    assert original.evidence_digests == rescoped.evidence_digests
    assert original.state_digest != rescoped.state_digest


@pytest.mark.parametrize(
    "subject_key", ["tenant_id", "field_id", "season_id", "crop_id", "cultivar_id"]
)
def test_explicit_mismatched_evidence_subject_is_refused(subject_key):
    scope = PhenologyEvidenceScope("t1", "f1", "s1", "wheat", "bahouth-3")
    bad = replace(scope, **{subject_key: "not-the-owner"})
    with pytest.raises(ValueError, match="phenology evidence scope mismatch"):
        base(observations=[replace(obs(), scope=bad)])
    with pytest.raises(ValueError, match="phenology evidence scope mismatch"):
        base(remote_sensing=RemoteSensingStageEvidence("development", NOW, 0.9, D2, bad))


def test_human_wheat_bbch_is_retained_without_claiming_an_observed_broad_stage():
    prediction = base()
    field = obs(stage="bbch:31")
    retained = base(observations=[field])
    assert retained.status == "predicted"
    assert retained.observed_stage is None
    assert retained.canonical_stage == prediction.canonical_stage
    assert retained.confidence == prediction.confidence
    assert retained.evidence_digests == (D1,)
    assert "BBCH_OBSERVATION_RETAINED:o1" in retained.limitations
    refused = base(observations=[replace(field, source="sensor")])
    assert refused.evidence_digests == ()
    assert "UNSUPPORTED_BBCH_OBSERVATION:o1" in refused.limitations
