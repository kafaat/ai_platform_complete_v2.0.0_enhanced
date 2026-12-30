"""Do not return an authoritative receipt from a different tenant, actor or artifact."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize("stage", ["evaluation", "promotion", "request", "approval", "rejection"])
async def test_release_receipts_bound_to_origin(monkeypatch, stage):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services/sahool-platform")
    )
    from api import decision_service_client
    from api.routers import decision_review as review
    from core.canonical_schemas import UserRole, UserSchema

    user = UserSchema(tenant_id="A", user_id="owner", name_ar="user", role=UserRole.OWNER)
    digest = "a" * 64
    metadata = {"expected_candidate_digest": digest}
    body = dict(idempotency_key="k", metadata=metadata)
    args = []
    if stage == "evaluation":
        actor = "evaluated_by"
        handler, method = review.register_model_evaluation_boundary, "create_model_evaluation_run"
        req = review.ModelEvaluationRunRequest(
            model_id="m",
            dataset_count=10,
            dataset_fingerprint="d",
            evaluator_version="v",
            baseline_metrics={},
            candidate_metrics={},
            artifact_format="json",
            candidate_artifact_digest=digest,
            candidate_artifact_uri="s3://models/a",
            **body,
        )
        proof = dict(evaluation_state="evaluated", evaluation_run_id="eval")
    elif stage == "promotion":
        actor = "decided_by"
        handler, method = (
            review.register_model_promotion_decision_boundary,
            "create_model_promotion_decision",
        )
        req = review.ModelPromotionDecisionRequest(
            evaluation_run_id="eval", policy_version="v", primary_metric="score", **body
        )
        proof = dict(
            promotion_decision_id="p",
            candidate_artifact_digest=digest,
            decision_state="promotion_eligible",
        )
    elif stage == "request":
        actor = "requested_by"
        handler, method = (
            review.register_model_activation_request_boundary,
            "create_model_activation_request",
        )
        req = review.ModelActivationRequest(
            promotion_decision_id="p", target_environment="staging", **body
        )
        proof = dict(
            activation_request_id="a",
            candidate_artifact_digest=digest,
            requested_state="pending_activation_approval",
        )
    else:
        actor = "reviewed_by"
        args = ["a"]
        handler, method = (
            review.review_model_activation_request_boundary,
            "review_model_activation_request",
        )
        metadata["expected_target_environment"] = "staging"
        req = review.ModelActivationReview(
            review_decision="approved" if stage == "approval" else "rejected",
            review_reason="Independent review",
            registry_alias="model",
            previous_artifact_uri="s3://models/previous",
            previous_artifact_digest="b" * 64,
            **body,
        )
        command = dict(
            activation_command_id="c",
            command_state="queued",
            candidate_artifact_digest=digest,
            previous_artifact_digest=req.previous_artifact_digest,
            previous_artifact_uri=req.previous_artifact_uri,
            registry_alias="model",
            target_environment="staging",
        )
        proof = dict(
            activation_request_id="a",
            activation_review_id="r",
            activation_command=command if stage == "approval" else None,
        )
    original = {
        **req.model_dump(),
        **proof,
        actor: "owner",
        "tenant_id": "A",
        "authoritative": True,
        "persisted": True,
    }
    transport = AsyncMock(return_value=original)
    monkeypatch.setattr(decision_service_client, method, transport)
    assert await handler(*args, req, user) == original
    mutations = [{"tenant_id": "B"}, {actor: "other"}, {"persisted": False}]
    if stage == "approval":
        mutations.extend(
            {"activation_command": bad}
            for bad in (
                "untrusted",
                dict(command, target_environment="production"),
                dict(command, candidate_artifact_digest="c" * 64),
                dict(command, previous_artifact_uri="s3://other/model"),
            )
        )
    elif stage == "rejection":
        mutations.append({"activation_command": command})
    else:
        mutations.append({"candidate_artifact_digest": "b" * 64})
    for changes in mutations:
        transport.return_value = {**original, **changes}
        with pytest.raises(HTTPException) as exc:
            await handler(*args, req, user)
        assert exc.value.status_code == 503
