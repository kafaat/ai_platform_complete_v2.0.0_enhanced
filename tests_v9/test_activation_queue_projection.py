"""The decision review queue must not grant ordinary reviewers access to model releases."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture
def review(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    from api import decision_service_client
    from api.routers.decision_review import get_decision_review_queue
    from core.canonical_schemas import UserRole, UserSchema

    upstream = AsyncMock(
        return_value={
            "tenant_id": "A",
            "authoritative": True,
            "persisted": True,
            "workflow": "activation",
            "items": [
                {
                    "activation_request_id": "activate_1",
                    "requested_by": "Manager",
                    "promotion_decision_id": "promo_1",
                    "evaluation_run_id": "eval_1",
                    "model_id": "m",
                    "target_environment": "staging",
                    "policy_version": "p1",
                    "primary_metric": "accuracy",
                    "candidate_artifact_digest": "a" * 64,
                    "dataset_fingerprint": "b" * 64,
                    "evaluator_version": "ev",
                    "dataset_count": 15,
                    "baseline_metrics": {"accuracy": 0, "extra": "PRIVATE"},
                    "candidate_metrics": {"accuracy": 0.5},
                    "metric_deltas": {"accuracy": 0.5},
                    "candidate_artifact_uri": "PRIVATE",
                    "metadata": {"other": "PRIVATE"},
                }
            ],
        }
    )
    monkeypatch.setattr(decision_service_client, "list_review_queue", upstream)

    async def read(role=UserRole.OWNER, actor="owner", workflow="activation", **kwargs):
        user = UserSchema(user_id=actor, role=role, tenant_id="A", name_ar="اختبار")
        return await get_decision_review_queue(workflow=workflow, user=user, limit=50, **kwargs)

    return read, upstream, UserRole


async def test_only_model_reviewer_can_read_and_only_numeric_policy_metrics_leave(review):
    read, upstream, roles = review
    for role in (roles.MANAGER, roles.VIEWER):
        with pytest.raises(HTTPException) as denied:
            await read(role)
        assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as invalid:
        await read(field_id="f", season_id="s")
    assert invalid.value.status_code == 422
    upstream.assert_not_awaited()
    result = await read()
    upstream.assert_awaited_once_with(tenant_id="A", workflow="activation", limit=50)
    assert result["read_only"] and "PRIVATE" not in str(result) and "Manager" not in str(result)
    (item,) = result["items"]
    assert item["independent"] and item["metrics"] == [
        {"metric": "accuracy", "baseline": 0, "candidate": 0.5, "delta": 0.5}
    ]
    assert not (await read(actor="manager"))["items"][0]["independent"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("tenant_id", "B"),
        ("persisted", False),
        ("authoritative", False),
        ("workflow", "execution"),
        ("items", [{}]),
        ("items", None),
    ],
)
async def test_activation_review_refuses_wrong_scope_or_unproven_queue(review, field, value):
    read, upstream, _ = review
    upstream.return_value[field] = value
    with pytest.raises(HTTPException) as unverified:
        await read()
    assert unverified.value.status_code == 503


async def test_release_resume_binds_server_actor_and_filters_unrelated_data(review):
    read, upstream, roles = review
    upstream.return_value["workflow"] = "model_release"
    row = upstream.return_value["items"][0]
    row["evaluated_by"] = "own"
    row["requested_environments"] = ["staging"]
    row["baseline_metrics"].pop("extra")
    result = await read(roles.MANAGER, actor="own", workflow="model_release")
    upstream.assert_awaited_once_with(
        tenant_id="A", workflow="model_release", limit=50, evaluated_by="own"
    )
    assert result["items"][0]["requested_environments"] == ["staging"]
    assert result["items"][0]["metrics"] == [
        {"metric": "accuracy", "baseline": 0, "candidate": 0.5}
    ]
    assert "PRIVATE" not in str(result) and "Manager" not in str(result)
    with pytest.raises(HTTPException) as denied:
        await read(roles.VIEWER, actor="own", workflow="model_release")
    assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as invalid:
        await read(roles.OWNER, actor="other", workflow="model_release")
    assert invalid.value.status_code == 503
