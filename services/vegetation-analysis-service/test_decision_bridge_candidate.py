"""RS-8 decision bridge sends a reviewable, replayable candidate (no network).

The bridge used to record the referral with stage ``pending_approval``, which decision-service
stores but can never review (only ``candidate`` rows are reviewable). It now records a
``candidate`` carrying a deterministic ``candidate_lineage_id``, so decision-service derives the
same decision_id on a retry and replays it instead of minting a duplicate.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID

import decision_bridge
import pytest
from decision_bridge import DecisionBridge, candidate_lineage_id, snapshot_quality_gate
from diagnosis_engine import build_diagnosis

from shared.contracts.decision_identity import candidate_decision_id

pytestmark = pytest.mark.unit

TENANT = "88ddb9f8-cf89-4398-a404-fe88ec4d4bb6"


def _diagnosis(evidence_overrides=None):
    record = {
        "anomaly_ref": "urn:sahool:anomaly:anm_bridge",
        "tenant_id": TENANT,
        "field_id": "fld_bridge",
        "season_id": "season_2026",
        "status": "confirmed",
        "payload": {
            "signal_type": "ndmi_decline",
            "confidence": "0.78",
            "verification_evidence_refs": ["urn:sahool:evidence:evd_1"],
            "verification_evidence": [
                {
                    "evidence_ref": "urn:sahool:evidence:evd_1",
                    "tenant_id": TENANT,
                    "source_system": "task-service",
                    "evidence_type": "ground_verification",
                    "relation_type": "corroborating",
                    "captured_at": "2026-07-15T00:00:00Z",
                    "content_hash": "a" * 64,
                    "verification_state": "verified",
                    **(evidence_overrides or {}),
                }
            ],
            "disposition_reason_codes": ["soil_dry"],
        },
    }
    return build_diagnosis(anomaly_record=record, tenant_id=UUID(TENANT))


class _Response:
    def __init__(self, body: dict) -> None:
        self.status_code = 200
        self._body = body

    def json(self) -> dict:
        return self._body


def _fake_client(posts: list):
    class _Client:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            posts.append((url, json))
            if url.endswith("/v1/evidence/vegetation-snapshots"):
                return _Response(
                    {
                        "persisted": True,
                        "snapshot_id": "veg_1",
                        "snapshot_hash": json["snapshot_hash"],
                    }
                )
            return _Response(
                {
                    "accepted": True,
                    "authoritative": True,
                    "persisted": True,
                    "tenant_id": headers["X-Tenant-Id"],
                    "decision_id": candidate_decision_id(
                        headers["X-Tenant-Id"], json["decision_value"]["candidate_lineage_id"]
                    ),
                    "stage": json["stage"],
                }
            )

    return _Client


def _refer(monkeypatch, diagnosis) -> dict:
    posts: list = []
    monkeypatch.setattr(decision_bridge.httpx, "AsyncClient", _fake_client(posts))
    asyncio.run(
        DecisionBridge(base_url="http://decision.test").refer(
            diagnosis=diagnosis,
            authorization="Bearer t",
            field_state_ref="urn:sahool:field-state:fs_1",
        )
    )
    return next(body for url, body in posts if url.endswith("/v1/decisions/record"))


def test_referral_is_recorded_as_a_reviewable_candidate(monkeypatch):
    monkeypatch.delenv("DECISION_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("SAHOOL_ENV", raising=False)
    body = _refer(monkeypatch, _diagnosis())
    assert body["stage"] == "candidate"
    value = body["decision_value"]
    assert value["status"] == "pending_approval" and value["approval_required"] is True
    assert value["candidate_lineage_id"].startswith("rs8_")

    assert "confidence" not in body
    assert value["confidence"] == 0.78
    assert value["confidence_is_probability"] is False


def test_referral_preserves_the_scored_model_confidence(monkeypatch):
    monkeypatch.delenv("DECISION_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("SAHOOL_ENV", raising=False)
    hypothesis = _diagnosis()
    diagnosis = type(hypothesis).model_validate(
        {**hypothesis.model_dump(), "confidence_method": "bayesian_fusion_v1"}
    )
    body = _refer(monkeypatch, diagnosis)
    assert body["confidence"] == body["decision_value"]["confidence"] == 0.78


def test_a_retry_of_the_same_diagnosis_carries_the_same_lineage(monkeypatch):
    monkeypatch.delenv("DECISION_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("SAHOOL_ENV", raising=False)
    diagnosis = _diagnosis()
    first = _refer(monkeypatch, diagnosis)
    retry = _refer(monkeypatch, diagnosis)
    assert first["decision_value"] == retry["decision_value"]
    assert "decision_id" not in first, "decision-service derives it from tenant + lineage"


def test_lineage_is_deterministic_and_content_bound():
    a = candidate_lineage_id("urn:sahool:diagnosis:d1", "f" * 64)
    assert a == candidate_lineage_id("urn:sahool:diagnosis:d1", "f" * 64)
    assert a != candidate_lineage_id("urn:sahool:diagnosis:d1", "e" * 64)
    assert a != candidate_lineage_id("urn:sahool:diagnosis:d2", "f" * 64)


def _snapshot(monkeypatch, diagnosis) -> dict:
    posts: list = []
    monkeypatch.setattr(decision_bridge.httpx, "AsyncClient", _fake_client(posts))
    asyncio.run(
        DecisionBridge(base_url="http://decision.test").refer(
            diagnosis=diagnosis,
            authorization="Bearer t",
            field_state_ref="urn:sahool:field-state:fs_1",
        )
    )
    return next(body for url, body in posts if url.endswith("/v1/evidence/vegetation-snapshots"))


def test_snapshot_claims_ground_verification_only_from_verified_ground_evidence(monkeypatch):
    monkeypatch.delenv("DECISION_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("SAHOOL_ENV", raising=False)
    gate = _snapshot(monkeypatch, _diagnosis())["quality_gate"]
    assert gate["status"] == "verified" and gate["source"] == "ground_verification"
    assert gate["evidence_refs"] == ["urn:sahool:evidence:evd_1"]


@pytest.mark.parametrize(
    "override",
    [
        {"evidence_type": "satellite_observation"},
        {"valid_until": "2026-07-16T00:00:00Z"},
    ],
)
def test_snapshot_is_unverified_without_usable_ground_evidence(override):
    diagnosis = _diagnosis(override)
    gate = snapshot_quality_gate(diagnosis, now=datetime(2026, 11, 1, tzinfo=UTC))
    assert gate["status"] == "unverified"
    assert gate["source"] == "remote_sensing_hypothesis"
    assert gate["evidence_refs"] == []


def test_contradicting_ground_evidence_blocks_the_verified_claim():
    diagnosis = _diagnosis({"relation_type": "contradicting"})
    gate = snapshot_quality_gate(diagnosis, now=datetime(2026, 11, 1, tzinfo=UTC))
    assert gate["status"] == "contradicted"
    assert gate["source"] == "remote_sensing_hypothesis"


def test_referral_forwards_alternatives_and_ground_requirement(monkeypatch):
    """The referral carried only ``suspected_condition``; reviewers lost the alternatives."""
    monkeypatch.delenv("DECISION_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("SAHOOL_ENV", raising=False)
    diagnosis = _diagnosis()
    value = _refer(monkeypatch, diagnosis)["decision_value"]
    assert value["alternative_conditions"] == list(diagnosis.alternative_conditions)
    assert {"pest_damage", "disease"} <= set(value["alternative_conditions"])
    assert value["ground_verification_requirement"] == "recommended"


def _lineage():
    return {
        "crop_id": "wheat",
        "cultivar_id": "yecora",
        "agronomic_context_snapshot_id": "agctx_" + "1" * 20,
        "field_historical_context_snapshot_id": "fhist_" + "2" * 20,
        "feature_manifest_id": "fmanif_" + "3" * 20,
        "feature_manifest_hash": "a" * 64,
    }


def test_strict_referral_binds_the_owner_context_and_diagnosis_time(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("DECISION_REQUIRE_AGRONOMIC_CONTEXT", "false")
    posts = []
    monkeypatch.setattr(decision_bridge.httpx, "AsyncClient", _fake_client(posts))
    bridge = DecisionBridge(base_url="http://decision.test")
    diagnosis = _diagnosis()
    args = dict(diagnosis=diagnosis, authorization="", field_state_ref="urn:sahool:field-state:1")
    context = _lineage()
    with pytest.raises(RuntimeError, match="agronomic_context_required"):
        asyncio.run(bridge.refer(**args))
    with pytest.raises(ValueError):
        asyncio.run(bridge.refer(**args, agronomic_context={**context, "stage": "decision"}))
    assert posts == []
    for _ in range(2):
        result = asyncio.run(bridge.refer(**args, agronomic_context=context))
        assert result["decision_service"]["stage"] == "candidate"
    snapshot, decision, retry_snapshot, retry = [body for _, body in posts]
    assert snapshot["data_available_at"] == diagnosis.proposed_at.isoformat()
    assert retry_snapshot["data_available_at"] == snapshot["data_available_at"]
    assert {name: decision[name] for name in context} == context
    assert decision["vegetation_snapshot_id"] == "veg_1"
    assert decision["decision_value"]["agronomic_context"] == context
    assert retry["decision_value"] == decision["decision_value"]
    assert decision["decision_value"]["approval_required"] is True
