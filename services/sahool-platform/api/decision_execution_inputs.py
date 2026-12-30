"""Wire contracts for the platform's non-executing plan, authorization and evidence steps."""

from __future__ import annotations

from core.authorization import Permission, has_permission
from fastapi import HTTPException
from pydantic import Field

from api.api_models import KeepsUndeclaredKeys
from shared.security.specialty_authority import same_actor


class ExecutionPlanRequest(KeepsUndeclaredKeys):
    review_id: str
    candidate_lineage_id: str
    operation_type: str
    planned_start: str | None = None
    planned_end: str | None = None
    target_zone_ids: list[str] = Field(default_factory=list)
    required_resources: list[dict] = Field(default_factory=list)
    constraints: dict = Field(default_factory=dict)
    safety_conditions: dict = Field(default_factory=dict)
    weather_window_reference: dict | None = None
    idempotency_key: str


class DispatchAuthorizationRequest(KeepsUndeclaredKeys):
    decision_id: str
    review_id: str
    candidate_lineage_id: str
    expected_plan_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    expected_plan_state: str = "planned"
    policy_version: str
    weather_snapshot_id: str
    resource_snapshot_id: str
    authorization_reason: str | None = None
    idempotency_key: str


class ExecutionOutcomeVerificationRequest(KeepsUndeclaredKeys):
    execution_plan_id: str
    dispatch_authorization_id: str
    decision_id: str
    receipt_id: str
    verification_state: str
    evidence_snapshot_id: str
    actual: dict = Field(default_factory=dict)
    metrics: dict = Field(default_factory=dict)
    idempotency_key: str


class LearningAttributionRequest(KeepsUndeclaredKeys):
    model_id: str
    feature_set_id: str | None = None
    attribution_method: str = "verified_outcome"
    label: str
    weight: float = 1.0
    evidence_snapshot_id: str
    idempotency_key: str
    metadata: dict = Field(default_factory=dict)


def project_execution_reviews(result: dict, workflow: str | None, user) -> dict:
    """A queue may grant a review action without exposing the other user's identity."""
    if result.get("workflow") != workflow:
        raise HTTPException(503, "review queue workflow mismatch")
    if not workflow:
        return result
    authorize = workflow == "authorization"
    permission = (
        Permission.DECISION_DISPATCH_AUTHORIZE if authorize else Permission.DECISION_EXECUTE
    )
    if not user.tenant_id or not user.user_id or not has_permission(user, permission):
        raise HTTPException(403, "execution review denied")
    items = []
    for row in result["items"]:
        if not isinstance(row, dict) or not row.get("field_id"):
            raise HTTPException(503, "unscoped execution review rejected")
        item = dict(row)
        reviewer = item.pop("reviewed_by", None)
        requester = item.pop("requested_by", None)
        actor = reviewer if authorize else requester
        item["independent"] = bool(actor) and not same_actor(actor, user.user_id)
        items.append(item)
    return {**result, "items": items, "read_only": True}
