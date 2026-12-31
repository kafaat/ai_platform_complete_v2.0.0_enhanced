"""RS-8 deterministic diagnosis hypothesis builder.

This module deliberately produces hypotheses, never prescriptions or approved actions.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from anomaly_store import InvalidTransition
from pydantic import ValidationError

from shared.contracts.remote_sensing import (
    DiagnosisHypothesisV1,
    EvidenceBundleV1,
    EvidenceRefV1,
)
from shared.contracts.remote_sensing.diagnosis_v1 import INPUT_QUALITY_CONFIDENCE_SUFFIX
from shared.contracts.remote_sensing.enums import (
    DiagnosisAssessmentStatus,
    EvidenceVerificationState,
    VerificationRequirement,
)

INSPECTION_BRIDGE_CHANNEL = "inspection_owner_bridge"
INSPECTION_ASSESSMENT_EVIDENCE_TYPE = "scouting_verification_assessment"


# Causes a scout reason code can name. A token matches the start of a word of a free-text
# code (``soil_dry``, ``aphid_colonies_observed``, ``salt_crust_observed``...); a token with
# ``_`` matches that word sequence. Word starts, not substrings: "crust" is not "rust",
# so ``salt_crust_observed`` is not read as a disease. A spectral decline
# alone (NDMI, NDRE, NDVI) is shared by several causes, so only a code that names exactly one
# of them may select a single suspected condition (register case 3).
_CAUSE_TOKENS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("water_stress", ("dry", "drought", "wilt", "water_deficit", "irrigation_fail")),
    ("salinity", ("salt", "salin", "saline", "sodic")),
    (
        "pest_damage",
        (
            "aphid",
            "pest",
            "insect",
            "mite",
            "locust",
            "larva",
            "caterpillar",
            "whitefly",
            "borer",
            "worm",
            "thrips",
            "leafhopper",
        ),
    ),
    (
        "disease",
        (
            "disease",
            "fung",
            "blight",
            "rust",
            "mildew",
            "rot",
            "lesion",
            "virus",
            "viral",
            "bacteri",
            "mosaic",
            "smut",
        ),
    ),
    (
        "nutrient_deficiency",
        ("nutrient", "deficien", "chlorosis", "nitrogen", "potassium", "phosph"),
    ),
    ("heat_stress", ("heat", "scorch", "sunburn")),
    ("waterlogging", ("waterlog", "flood", "ponding", "standing_water")),
    ("poor_emergence", ("emergence", "seedling_gap", "stand_gap", "missing_plants")),
    ("root_damage", ("root",)),
)

# Spectral hypotheses each signal family is compatible with. Pest damage and disease
# produce the same NDVI/NDRE/NDMI declines as water or nutrient stress, so they are always
# alternatives of a satellite-only signal.
_SIGNAL_ALTERNATIVES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("moisture", "ndmi", "msi"),
        ("water_stress", "salinity", "pest_damage", "disease", "root_damage"),
    ),
    (
        ("ndre", "chlorophyll"),
        (
            "nutrient_deficiency",
            "pest_damage",
            "disease",
            "water_stress",
            "normal_phenology_variation",
        ),
    ),
    (("emerg", "canopy"), ("poor_emergence", "soil_compaction", "water_stress", "pest_damage")),
    (("temperature", "lst"), ("heat_stress", "water_stress", "normal_phenology_variation")),
)
_DEFAULT_ALTERNATIVES = ("water_stress", "nutrient_deficiency", "pest_damage", "disease")
_ALWAYS_CONSIDERED = ("pest_damage", "disease")


def _token_matches(words: list[str], token: str) -> bool:
    parts = token.split("_")
    n = len(parts)
    return any(
        words[i : i + n - 1] == parts[:-1] and words[i + n - 1].startswith(parts[-1])
        for i in range(len(words) - n + 1)
    )


def _causes_named_by_codes(verification_codes: list[str]) -> list[str]:
    named: list[str] = []
    for code in verification_codes:
        words = [w for w in re.split(r"[^a-z0-9]+", str(code).lower()) if w]
        for cause, tokens in _CAUSE_TOKENS:
            if any(_token_matches(words, t) for t in tokens) and cause not in named:
                named.append(cause)
    return named


def _condition(signal_type: str, verification_codes: list[str]) -> tuple[str, tuple[str, ...], str]:
    """Suspected condition + alternatives. A single cause only when reason codes name one.

    The signal type gives the alternatives a decline is compatible with; it never picks the
    cause. ``ndmi_decline`` with ``salt_crust_observed`` is salinity, with ``soil_dry`` water
    stress, and with no discriminating code ``vegetation_stress_unspecified``.
    """
    s = signal_type.lower()
    spectral = next(
        (alts for keys, alts in _SIGNAL_ALTERNATIVES if any(k in s for k in keys)),
        _DEFAULT_ALTERNATIVES,
    )
    named = _causes_named_by_codes(verification_codes)
    pool = [*spectral, *named, *_ALWAYS_CONSIDERED]
    if len(named) == 1:
        suspected = named[0]
        alternatives = tuple(dict.fromkeys(c for c in pool if c != suspected))
        return suspected, alternatives, "rule_fusion_v2:reason_code_discriminated"
    alternatives = tuple(dict.fromkeys(pool))
    return "vegetation_stress_unspecified", alternatives, "rule_fusion_v2:not_discriminated"


_GROUND_EVIDENCE_TYPE = "ground_verification"
_SUPPORTING_RELATIONS = frozenset({"primary", "supporting", "corroborating"})


def _ground_requirement(evidence, suspected: str) -> VerificationRequirement:
    """Ground verification stays required unless verified ground evidence supports one cause.

    Satellite-only evidence never makes a diagnosis ``not_required``: the hypothesis is a
    referral for inspection, and the decision snapshot repeats this requirement.
    """
    ground = [
        e
        for e in evidence
        if e.evidence_type == _GROUND_EVIDENCE_TYPE
        and str(e.relation_type) in _SUPPORTING_RELATIONS
        and str(e.verification_state) == "verified"
    ]
    if ground and suspected != "vegetation_stress_unspecified":
        return VerificationRequirement.RECOMMENDED
    return VerificationRequirement.REQUIRED


def build_diagnosis(*, anomaly_record: dict[str, Any], tenant_id: UUID) -> DiagnosisHypothesisV1:
    if anomaly_record["status"] != "confirmed":
        raise ValueError("diagnosis_requires_confirmed_anomaly")
    p = anomaly_record["payload"]
    # A result delivered by the inspection owner bridge (stamped by its receiver, or carrying
    # the field-management assessment evidence type on any route) records whether a person
    # saw the signal in the field. It names no cause, so it must not select a suspected
    # condition or make the anomaly referral-eligible (docs/specs/SCOUTING_VERIFICATION_BRIDGE_V1.md).
    if p.get("verification_channel") == INSPECTION_BRIDGE_CHANNEL or any(
        isinstance(e, dict) and e.get("evidence_type") == INSPECTION_ASSESSMENT_EVIDENCE_TYPE
        for e in p.get("verification_evidence") or ()
    ):
        raise ValueError("diagnosis_refuses_inspection_verification_result")
    refs = tuple(p.get("verification_evidence_refs") or ())
    now = datetime.now(UTC)
    evidence = tuple(
        EvidenceRefV1.model_validate_json(json.dumps(e)) for e in p.get("verification_evidence", [])
    )
    if not evidence or {e.evidence_ref for e in evidence} != set(refs):
        raise ValueError("diagnosis_requires_original_evidence_metadata")
    if any(
        e.tenant_id != tenant_id
        or e.verification_state != EvidenceVerificationState.VERIFIED
        or e.captured_at > now
        for e in evidence
    ):
        raise ValueError("diagnosis_evidence_scope_or_state_invalid")
    suspected, alternatives, method = _condition(
        str(p.get("signal_type", "")), list(p.get("disposition_reason_codes") or ())
    )
    confidence = Decimal(str(p.get("confidence", "0")))
    if not confidence.is_finite() or not Decimal(0) <= confidence <= Decimal(1):
        raise ValueError("invalid_input_quality_score")
    diagnosis_key = hashlib.sha256(
        f"{anomaly_record['anomaly_ref']}|{suspected}|diagnosis-v1".encode()
    ).hexdigest()[:24]
    return DiagnosisHypothesisV1(
        diagnosis_ref=f"urn:sahool:diagnosis:dgn_{diagnosis_key}",
        tenant_id=tenant_id,
        field_id=anomaly_record["field_id"],
        season_id=anomaly_record["season_id"],
        primary_anomaly_ref=anomaly_record["anomaly_ref"],
        suspected_condition=suspected,
        alternative_conditions=alternatives,
        evidence_bundle=EvidenceBundleV1(evidence=evidence),
        confidence=confidence,
        confidence_method=f"{method}{INPUT_QUALITY_CONFIDENCE_SUFFIX}",
        ground_verification_requirement=_ground_requirement(evidence, suspected),
        assessment_status=DiagnosisAssessmentStatus.PENDING,
        diagnosis_model_ref="urn:sahool:model:diagnosis_rules_v1",
        proposed_at=now,
    )


def load_stored_diagnosis(payload: Any) -> DiagnosisHypothesisV1:
    """Reload a diagnosis persisted with ``model_dump(mode="json")``.

    ``DiagnosisHypothesisV1`` is a strict ``ContractModel``: ``model_validate`` on the JSON-mode
    dict rejects the ISO datetime / UUID / Decimal / enum strings and the lists that stand in for
    tuples, so the referral path failed before reaching the decision bridge. Round-tripping
    through ``model_validate_json`` applies JSON-mode coercion while keeping strict typing. A
    corrupt or invalid stored payload is refused as an invalid transition (409), never a 500.
    """
    if not payload:
        raise InvalidTransition("diagnosis_not_proposed")
    if not isinstance(payload, dict):
        raise InvalidTransition("stored_diagnosis_invalid")
    try:
        return DiagnosisHypothesisV1.model_validate_json(json.dumps(payload))
    except (ValidationError, TypeError, ValueError) as exc:
        raise InvalidTransition("stored_diagnosis_invalid") from exc
