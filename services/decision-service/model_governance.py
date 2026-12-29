"""Read-only owner releases. No network, registry access, training or fallback thresholds."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, ValidationError
from shared.mlops.agronomic_candidate import holdout_evidence_reasons

Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Name = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^\S+$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Policy(_Strict):
    policy_version: Name
    primary_metric: Name
    min_improvement: FiniteFloat = Field(ge=0)
    max_regression: FiniteFloat = Field(ge=0)
    lower_is_better: bool
    guardrail_metrics: list[Name]


class Evaluation(_Strict):
    dataset_fingerprint: Digest
    dataset_count: int = Field(gt=0)
    evaluator_version: Name
    baseline_metrics: dict[Name, FiniteFloat]
    candidate_metrics: dict[Name, FiniteFloat]
    candidate_artifact_uri: Name
    candidate_artifact_digest: Digest
    artifact_format: Name


class Release(_Strict):
    owner_reference: Name
    feature_set_id: Name | None
    evaluation: Evaluation
    holdout: dict[str, Any]
    policy: Policy
    target_environment: Literal["staging", "production"]
    registry_alias: Name
    previous_artifact_uri: Name
    previous_artifact_digest: Digest

    def matches(self, run) -> bool:
        expected = self.evaluation.model_dump()
        for key, value in expected.items():
            actual = run[key]
            if isinstance(value, dict):
                actual = _object(actual)
            if actual != value:
                return False
        return _object(run["metadata"]).get("holdout") == self.holdout

    def public(self):
        return self.model_dump()


def _object(value):
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, dict) else {}


def owner_release(tenant: str, model: str, features: str | None) -> Release | None:
    """The operator mounts a reviewed tenant/model manifest. Never use a caller-selected path."""
    path = os.getenv("DECISION_MODEL_RELEASES_FILE")
    if not path:
        return None
    try:
        catalog = json.loads(Path(path).read_text(encoding="utf-8"))
        release = Release.model_validate(catalog[tenant][model])
        if release.feature_set_id != features or holdout_evidence_reasons(release.holdout):
            return None
        if set(release.holdout) != {
            "tested_independent_fields", "tested_independent_seasons",
            "dataset_frozen_at", "evaluation_completed_at",
        }:
            return None
        evaluation = release.evaluation
        if release.previous_artifact_digest == evaluation.candidate_artifact_digest:
            return None
        # UI references must never include signed URLs, credentials or fragments.
        for ref in (evaluation.candidate_artifact_uri, release.previous_artifact_uri):
            if any(c in ref for c in ("?", "#", "@")):
                return None
        for metric in [release.policy.primary_metric, *release.policy.guardrail_metrics]:
            if metric not in evaluation.baseline_metrics or metric not in evaluation.candidate_metrics:
                return None
        return release
    except (OSError, ValueError, KeyError, TypeError, ValidationError):
        return None


async def approved_release(conn, tenant: str, promotion) -> Release | None:
    release = owner_release(tenant, promotion["model_id"], promotion["feature_set_id"])
    if not release or promotion["policy_version"] != release.policy.policy_version:
        return None
    snapshot = _object(promotion["policy_snapshot"])
    for key, value in release.policy.model_dump(exclude={"policy_version"}).items():
        if snapshot.get(key) != (sorted(value) if key == "guardrail_metrics" else value):
            return None
    run = await conn.fetchrow(
        "SELECT * FROM decision_model_evaluation_runs WHERE tenant_id=$1::uuid AND evaluation_run_id=$2",
        tenant, promotion["evaluation_run_id"],
    )
    if not run or not release.matches(run):
        return None
    return release


async def model_history(conn, tenant: str, model: str, features: str | None):
    """Only proof identifiers, metrics and lifecycle states. Same tenant on every edge."""
    rows = await conn.fetch(
        """SELECT e.evaluation_run_id,e.dataset_fingerprint,e.candidate_artifact_digest,
                  e.baseline_metrics,e.candidate_metrics,e.evaluator_version,
                  p.promotion_decision_id,p.decision_state,p.decision_reason,p.policy_version,
                  q.activation_request_id,q.requested_by,q.target_environment,
                  v.activation_review_id,v.review_decision,c.activation_command_id,
                  a.activation_receipt_id,a.receipt_state AS activation_state,
                  b.rollback_command_id,z.rollback_receipt_id,z.receipt_state AS rollback_state
             FROM decision_model_evaluation_runs e
             LEFT JOIN decision_model_promotion_decisions p
               ON p.tenant_id=e.tenant_id AND p.evaluation_run_id=e.evaluation_run_id
              AND p.model_id=e.model_id AND p.candidate_artifact_digest=e.candidate_artifact_digest
             LEFT JOIN decision_model_activation_requests q
               ON q.tenant_id=p.tenant_id AND q.promotion_decision_id=p.promotion_decision_id
              AND q.evaluation_run_id=e.evaluation_run_id AND q.candidate_artifact_digest=e.candidate_artifact_digest
             LEFT JOIN decision_model_activation_reviews v
               ON v.tenant_id=q.tenant_id AND v.activation_request_id=q.activation_request_id
             LEFT JOIN decision_model_registry_activation_commands c
               ON c.tenant_id=v.tenant_id AND c.activation_review_id=v.activation_review_id
              AND c.activation_request_id=q.activation_request_id AND v.review_decision='approved'
              AND c.candidate_artifact_digest=e.candidate_artifact_digest
             LEFT JOIN decision_model_registry_activation_receipts a
               ON a.tenant_id=c.tenant_id AND a.activation_command_id=c.activation_command_id
              AND (a.receipt_state='failed' OR a.active_artifact_digest=c.candidate_artifact_digest)
             LEFT JOIN decision_model_registry_rollback_commands b
               ON b.tenant_id=a.tenant_id AND b.activation_receipt_id=a.activation_receipt_id
              AND b.activation_command_id=c.activation_command_id AND a.receipt_state='activated'
             LEFT JOIN decision_model_registry_rollback_receipts z
               ON z.tenant_id=b.tenant_id AND z.rollback_command_id=b.rollback_command_id
              AND (z.receipt_state='failed' OR z.active_artifact_digest=c.previous_artifact_digest)
            WHERE e.tenant_id=$1::uuid AND e.model_id=$2 AND e.feature_set_id IS NOT DISTINCT FROM $3
            ORDER BY e.evaluated_at DESC,p.decided_at DESC,q.requested_at DESC LIMIT 30""",
        tenant, model, features,
    )
    return [{**dict(row), "baseline_metrics": _object(row["baseline_metrics"]),
             "candidate_metrics": _object(row["candidate_metrics"])} for row in rows]
