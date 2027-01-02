"""Ownership-safe RS-8 bridge to the existing decision-service."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from shared.contracts.decision_identity import candidate_decision_id
from shared.contracts.remote_sensing import DiagnosisDecisionReferralV1, DiagnosisHypothesisV1
from shared.contracts.remote_sensing.decision_referral_v1 import (
    FieldContextRefV1,
    SuggestedActionClassV1,
    ValidityContextV1,
)
from shared.security.decision_service_auth import decision_service_auth_headers


class ReferralAgronomicContext(BaseModel):
    """References issued by the AC-1 composer. The decision owner checks their contents."""

    model_config = ConfigDict(extra="forbid", strict=True)
    crop_id: str = Field(min_length=1, pattern=r"^\S(?:.*\S)?$")
    cultivar_id: str = Field(min_length=1, pattern=r"^\S(?:.*\S)?$")
    agronomic_context_snapshot_id: str = Field(pattern=r"^agctx_[0-9a-f]{20}$")
    field_historical_context_snapshot_id: str = Field(pattern=r"^fhist_[0-9a-f]{20}$")
    feature_manifest_id: str = Field(pattern=r"^fmanif_[0-9a-f]{20}$")
    feature_manifest_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


def referral_context_required() -> bool:
    """Mirror the decision owner's strict mode before reserving or sending a snapshot."""
    env = os.getenv("ENVIRONMENT", os.getenv("SAHOOL_ENV", "development")).strip().lower()
    flag = os.getenv("DECISION_REQUIRE_AGRONOMIC_CONTEXT", "").strip().lower()
    return env in {"production", "prod"} or flag in {"1", "true", "yes", "on"}


def candidate_lineage_id(diagnosis_ref: str, snapshot_hash: str) -> str:
    """Deterministic candidate lineage for one diagnosis over one evidence snapshot."""
    return "rs8_" + hashlib.sha256(f"{diagnosis_ref}|{snapshot_hash}".encode()).hexdigest()[:16]


def _read_receipt(response: httpx.Response, operation: str) -> dict[str, Any]:
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"{operation}_rejected:{response.status_code}")
    try:
        receipt = response.json()
    except ValueError as exc:
        raise RuntimeError(f"{operation}_receipt_invalid") from exc
    if not isinstance(receipt, dict):
        raise RuntimeError(f"{operation}_receipt_invalid")
    return receipt


class DecisionBridge:
    def __init__(self, base_url: str | None = None, timeout_s: float = 8.0) -> None:
        self.base_url = (base_url or os.getenv("DECISION_SERVICE_URL", "")).rstrip("/")
        self.timeout_s = timeout_s

    async def refer(
        self,
        *,
        diagnosis: DiagnosisHypothesisV1,
        authorization: str,
        field_state_ref: str,
        soil_context_ref: str | None = None,
        weather_context_ref: str | None = None,
        agronomic_context: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise RuntimeError("decision_service_not_configured")
        if agronomic_context is None and referral_context_required():
            raise RuntimeError("agronomic_context_required")
        binding = (
            ReferralAgronomicContext.model_validate(agronomic_context).model_dump()
            if agronomic_context is not None
            else None
        )
        body = diagnosis.model_dump(mode="json")
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        snapshot_hash = hashlib.sha256(canonical).hexdigest()
        snapshot_idempotency = "idmp_rs8_snapshot_" + snapshot_hash
        decision_idempotency = (
            "idmp_rs8_decision_"
            + hashlib.sha256(f"{diagnosis.diagnosis_ref}|{snapshot_hash}".encode()).hexdigest()
        )
        tenant = str(diagnosis.tenant_id)
        headers = {
            **decision_service_auth_headers(),
            "X-Tenant-Id": tenant,
            "Content-Type": "application/json",
            "Idempotency-Key": snapshot_idempotency,
        }
        now = datetime.now(UTC)
        snapshot_payload = {
            "field_id": diagnosis.field_id,
            "season_id": diagnosis.season_id,
            "snapshot_hash": snapshot_hash,
            "acquisition_at": diagnosis.proposed_at.isoformat(),
            # The producer issued this immutable diagnosis before context composition.
            # Retrying its transfer cannot move its availability past the manifest cutoff.
            "data_available_at": (diagnosis.proposed_at if binding else now).isoformat(),
            "quality_gate": snapshot_quality_gate(diagnosis, now=now),
            "feature_manifest": {
                "contract": "DiagnosisHypothesisV1",
                "version": diagnosis.schema_version,
            },
            "payload": body,
        }
        # Validate the complete referral before either remote write.
        referral_key = hashlib.sha256(f"{diagnosis.diagnosis_ref}|decision".encode()).hexdigest()[
            :24
        ]
        referral = DiagnosisDecisionReferralV1(
            referral_ref=f"urn:sahool:decision-referral:dref_{referral_key}",
            tenant_id=diagnosis.tenant_id,
            field_id=diagnosis.field_id,
            season_id=diagnosis.season_id,
            diagnosis_ref=diagnosis.diagnosis_ref,
            field_context=FieldContextRefV1(
                field_state_ref=field_state_ref,
                soil_context_ref=soil_context_ref,
                weather_context_ref=weather_context_ref,
            ),
            evidence_bundle=diagnosis.evidence_bundle,
            suggested_action_class=SuggestedActionClassV1(
                action_type="investigate_and_recommend",
                urgency="medium",  # Input quality is not agronomic urgency.
            ),
            validity_context=ValidityContextV1(
                valid_from=now,
                valid_until=now + timedelta(hours=48),
                weather_window_required=False,
            ),
            referred_at=now,
        )
        async with httpx.AsyncClient(timeout=self.timeout_s, trust_env=False) as client:
            snap = await client.post(
                f"{self.base_url}/v1/evidence/vegetation-snapshots",
                headers=headers,
                json=snapshot_payload,
            )
            snapshot = _read_receipt(snap, "decision_snapshot")
            snapshot_id = snapshot.get("snapshot_id")
            if (
                snapshot.get("persisted") is not True
                or snapshot.get("snapshot_hash") != snapshot_hash
                or not isinstance(snapshot_id, str)
                or not snapshot_id.strip()
            ):
                raise RuntimeError("decision_snapshot_receipt_unconfirmed")
            lineage = candidate_lineage_id(diagnosis.diagnosis_ref, snapshot_hash)
            decision_payload = {
                "field_id": diagnosis.field_id,
                "season_id": diagnosis.season_id,
                "decision_type": "remote_sensing_diagnosis_referral",
                # "candidate" is the only reviewable stage: the former "pending_approval" stage
                # was stored but could never be reviewed. The review state lives server-side.
                "stage": "candidate",
                "decision_value": {
                    "status": "pending_approval",
                    "approval_required": True,
                    # Deterministic content identity: decision-service derives the decision_id
                    # from tenant + this lineage, so a retry replays instead of duplicating.
                    "candidate_lineage_id": lineage,
                    "diagnosis_ref": diagnosis.diagnosis_ref,
                    "suspected_condition": diagnosis.suspected_condition,
                    # The referral is a hypothesis among alternatives (pest/disease
                    # included); a reviewer must see them and the field-check requirement.
                    "alternative_conditions": list(diagnosis.alternative_conditions),
                    "ground_verification_requirement": str(
                        diagnosis.ground_verification_requirement
                    ),
                    "confidence": float(diagnosis.confidence),
                    "confidence_method": diagnosis.confidence_method,
                    "confidence_is_probability": False,
                    "evidence_refs": [e.evidence_ref for e in diagnosis.evidence_bundle.evidence],
                },
                "vegetation_snapshot_id": snapshot_id,
            }
            if binding is not None:
                decision_payload.update(binding)
                # The owner's replay digest covers decision_value, not top-level columns.
                decision_payload["decision_value"]["agronomic_context"] = binding
            # Candidate replay matches the nested decision evidence.
            if not diagnosis.confidence_is_input_quality:
                decision_payload["confidence"] = float(diagnosis.confidence)
            decision_headers = {**headers, "Idempotency-Key": decision_idempotency}
            dec = await client.post(
                f"{self.base_url}/v1/decisions/record",
                headers=decision_headers,
                json=decision_payload,
            )
            result = _read_receipt(dec, "decision_referral")
            if (
                result.get("accepted") is not True
                or result.get("authoritative") is not True
                or result.get("persisted") is not True
                or result.get("tenant_id") != tenant
                or result.get("stage") != decision_payload["stage"]
                or result.get("decision_id") != candidate_decision_id(tenant, lineage)
            ):
                raise RuntimeError("decision_referral_receipt_unconfirmed")

        return {
            "referral": referral.model_dump(mode="json"),
            "decision_service": result,
            "idempotency": {
                "snapshot": snapshot_idempotency,
                "decision": decision_idempotency,
            },
        }


_GROUND_EVIDENCE_TYPE = "ground_verification"
_SUPPORTING_RELATIONS = frozenset({"primary", "supporting", "corroborating"})


def snapshot_quality_gate(diagnosis: DiagnosisHypothesisV1, *, now: datetime) -> dict[str, Any]:
    """The snapshot's quality gate, derived from the diagnosis evidence (never a fixed label).

    ``verified``/``ground_verification`` is claimed only when the bundle carries ground
    verification evidence of this tenant that is VERIFIED, supports the diagnosis, is not
    expired at ``now``, and is not contradicted by another ground observation. Otherwise the
    snapshot says plainly that it is an unverified remote-sensing hypothesis and repeats the
    diagnosis' own ground-verification requirement. decision-service eligibility does not read
    these two fields, so the honest value does not change acceptance.
    """
    tenant = str(diagnosis.tenant_id)
    ground = [
        e
        for e in diagnosis.evidence_bundle.evidence
        if e.evidence_type == _GROUND_EVIDENCE_TYPE and str(e.tenant_id) == tenant
    ]
    contradicted = any(
        str(e.relation_type) == "contradicting" and str(e.verification_state) != "superseded"
        for e in ground
    )
    usable = [
        e
        for e in ground
        if str(e.relation_type) in _SUPPORTING_RELATIONS
        and str(e.verification_state) == "verified"
        and (e.valid_until is None or e.valid_until > now)
    ]
    requirement = str(diagnosis.ground_verification_requirement)
    if usable and not contradicted:
        return {
            "status": "verified",
            "source": _GROUND_EVIDENCE_TYPE,
            "evidence_refs": sorted(e.evidence_ref for e in usable),
            "ground_verification_requirement": requirement,
        }
    return {
        "status": "contradicted" if contradicted else "unverified",
        "source": "remote_sensing_hypothesis",
        "evidence_refs": [],
        "ground_verification_requirement": requirement,
    }
