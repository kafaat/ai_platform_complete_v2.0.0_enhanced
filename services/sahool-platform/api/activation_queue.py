"""Two independent model projections: own releases and owner-only pending reviews."""

from __future__ import annotations

import math

from core.authorization import Permission, has_permission
from fastapi import HTTPException

from shared.security.specialty_authority import same_actor

_COMMON = (
    "evaluation_run_id",
    "model_id",
    "candidate_artifact_digest",
    "evaluator_version",
    "dataset_fingerprint",
)
_REVIEW = ("activation_request_id", "promotion_decision_id", "target_environment", "policy_version")


def _metrics(item: dict, *, review: bool) -> list[dict]:
    baseline, candidate = item.get("baseline_metrics"), item.get("candidate_metrics")
    deltas = item.get("metric_deltas") if review else baseline
    if not all(isinstance(v, dict) for v in (baseline, candidate, deltas)):
        return []
    # Never promote on a subset of the submitted evidence. Reviews show just
    # the policy's comparisons. Broken evidence blocks only its own action.
    if not review and baseline.keys() != candidate.keys():
        return []
    result = []
    for name, delta in deltas.items():
        values = {"baseline": baseline.get(name), "candidate": candidate.get(name)}
        if review:
            values["delta"] = delta
        try:
            if not all(type(v) in (float, int) and math.isfinite(v) for v in values.values()):
                return []
        except OverflowError:
            return []
        result.append({"metric": name, **values})
    return result


def _project(item: dict, actor: str, review: bool) -> dict:
    required = (*_COMMON, *_REVIEW, "requested_by") if review else _COMMON
    if not isinstance(item, dict) or not all(
        isinstance(item.get(k), str) and item[k].strip() for k in required
    ):
        raise HTTPException(503, "activation_request_unverified")
    summary = {
        **{k: item[k] for k in _COMMON},
        "feature_set_id": item.get("feature_set_id"),
        "dataset_count": item.get("dataset_count"),
        "metrics": _metrics(item, review=review),
    }
    if review:
        return {
            **summary,
            **{k: item[k] for k in _REVIEW},
            "primary_metric": item.get("primary_metric"),
            "independent": not same_actor(item["requested_by"], actor),
        }
    if item.get("evaluated_by") != actor:
        raise HTTPException(503, "evaluation_actor_unverified")
    return {
        **summary,
        "promotion_decision_id": item.get("promotion_decision_id"),
        "policy_version": item.get("policy_version"),
        "decision_state": item.get("decision_state"),
        "decision_reason": item.get("decision_reason"),
        "requested_environments": item.get("requested_environments"),
    }


async def read_activation_queue(user, limit: int, workflow: str) -> dict:
    from api.decision_service_client import list_review_queue

    review = workflow == "activation"
    permission = (
        Permission.DECISION_MODEL_ACTIVATION_APPROVE
        if review
        else Permission.DECISION_LEARNING_ATTRIBUTE
    )
    if not user.tenant_id or not user.user_id or not has_permission(user, permission):
        raise HTTPException(403, "activation_review_denied")
    tenant_id, actor = str(user.tenant_id), str(user.user_id)
    result = await list_review_queue(
        tenant_id=tenant_id,
        limit=limit,
        workflow=workflow,
        **({} if review else {"evaluated_by": actor}),
    )
    rows = result.get("items")
    if not (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("workflow") == workflow
        and result.get("tenant_id") == tenant_id
        and isinstance(rows, list)
        and len(rows) <= limit
    ):
        raise HTTPException(503, "activation_queue_unverified")
    return {
        "tenant_id": tenant_id,
        "workflow": workflow,
        "authoritative": True,
        "read_only": True,
        "items": [_project(row, actor, review) for row in rows],
    }
