"""Bound evaluation -> promotion -> request -> independent review on disposable PG16."""

import asyncio
import json

import pytest
from decision_chain_fixture import seed_calibration_task
from test_advice_dispatch_boundary_pg16 import client as client
from test_migration_033_pg16 import OTHER, TENANT
from test_migration_033_pg16 import database as database
from test_migration_037_force_rls_pg16 import _apply_and_hand_ownership, _governed_decision

pytestmark = [pytest.mark.integration, pytest.mark.security, pytest.mark.asyncio]
CANDIDATE = "b" * 64
PREVIOUS = "c" * 64
EXPECTED = {"expected_candidate_digest": CANDIDATE}
QUEUE = "/v1/decisions/review-queue?workflow=activation"
ROOT = "/v1/learning/"


async def _evaluation(database, client):
    await _apply_and_hand_ownership(database)
    await _governed_decision(database)
    await seed_calibration_task(database.admin, TENANT, "ci-decision-037", "model-task")
    await database.admin.execute(
        """INSERT INTO outcome_record(outcome_id,tenant_id,decision_id,success,verification_state,
               evidence_snapshot_id,execution_request_id,actual)
           VALUES ('outcome',$1::uuid,'ci-decision-037',true,'verified_success','evidence','model-task',jsonb_build_object('completed',true))""",
        TENANT,
    )
    response = await client.post(
        "/v1/outcomes/outcome/learning-attribution",
        json={
            "model_id": "yield",
            "feature_set_id": "crop",
            "label": "success",
            "evidence_snapshot_id": "evidence",
            "idempotency_key": "attribute",
        },
    )
    assert response.status_code == 200, response.text
    data = (
        await client.get(ROOT + "calibration-dataset?model_id=yield&feature_set_id=crop")
    ).json()
    assert data["count"] == 1
    return {
        "model_id": "yield",
        "feature_set_id": "crop",
        "dataset_count": data["count"],
        "dataset_fingerprint": data["dataset_fingerprint"],
        "evaluator_version": "v2",
        "baseline_metrics": {"accuracy": 0.5},
        "candidate_metrics": {"accuracy": 0.75},
        "candidate_artifact_uri": "s3://models/candidate",
        "candidate_artifact_digest": CANDIDATE,
        "artifact_format": "onnx",
        "idempotency_key": "eval",
        "metadata": {
            "holdout": {
                "tested_independent_fields": 2,
                "tested_independent_seasons": 2,
                "dataset_frozen_at": "2026-01-01T00:00:00Z",
                "evaluation_completed_at": "2026-01-02T00:00:00Z",
            },
        },
    }


@pytest.mark.parametrize("action", ["approved", "rejected"])
async def test_bound_chain_and_isolated_pending_queue(
    database, client, monkeypatch, tmp_path, action
):
    # An explicit candidate review still requires a second actor in local simulation.
    monkeypatch.setenv("DECISION_REQUIRE_SEPARATION_OF_DUTIES", "false")
    manifest = tmp_path / "release.json"
    monkeypatch.setenv("DECISION_MODEL_RELEASES_FILE", str(manifest))
    evaluation = await _evaluation(database, client)

    async def submit(stage, header, payload, actor="manager", code=200):
        response = await client.post(ROOT + stage, headers={header: actor}, json=payload)
        assert response.status_code == code, response.text
        return response.json()

    async def record(stage, header, payload):
        first = await submit(stage, header, payload)
        assert not first["replay"]
        assert (await submit(stage, header, payload))["replay"]
        await submit(stage, header, payload, "another", 409)
        return first

    await submit(
        "evaluation-runs",
        "X-Evaluated-By",
        {**evaluation, "dataset_fingerprint": PREVIOUS},
        code=409,
    )
    run = await record("evaluation-runs", "X-Evaluated-By", evaluation)
    policy = {
        "evaluation_run_id": run["evaluation_run_id"],
        "policy_version": "p1",
        "primary_metric": "accuracy",
        "min_improvement": 0.1,
        "idempotency_key": "policy",
        "metadata": EXPECTED,
    }
    stale = {"metadata": {"expected_candidate_digest": PREVIOUS}}
    await submit("promotion-decisions", "X-Decided-By", {**policy, **stale}, code=409)
    refused = await submit("promotion-decisions", "X-Decided-By", policy, code=409)
    assert refused["detail"] == "owner_evaluation_required"
    # Bind the isolated owner catalog to this test's live calibration dataset.
    release = {
        "owner_reference": "ci-release-queue",
        "feature_set_id": "crop",
        "evaluation": {
            k: v
            for k, v in evaluation.items()
            if k not in {"model_id", "feature_set_id", "idempotency_key", "metadata"}
        },
        "holdout": evaluation["metadata"]["holdout"],
        "policy": {
            "policy_version": "p1",
            "primary_metric": "accuracy",
            "min_improvement": 0.1,
            "max_regression": 0.0,
            "lower_is_better": False,
            "guardrail_metrics": [],
        },
        "target_environment": "staging",
        "registry_alias": "model",
        "previous_artifact_uri": "s3://models/old",
        "previous_artifact_digest": PREVIOUS,
    }
    manifest.write_text(json.dumps({TENANT: {"yield": release}}), encoding="utf-8")
    manifest.chmod(0o600)
    promotion = await record("promotion-decisions", "X-Decided-By", policy)
    request = {
        "promotion_decision_id": promotion["promotion_decision_id"],
        "target_environment": "staging",
        "idempotency_key": "request",
        "metadata": EXPECTED,
    }
    await submit("activation-requests", "X-Requested-By", {**request, **stale}, code=409)
    pending = await record("activation-requests", "X-Requested-By", request)
    assert (await client.get(QUEUE, headers={"X-Tenant-Id": OTHER})).json()["items"] == []
    assert (await client.get(QUEUE + "&field_id=f&season_id=s")).status_code == 422
    response = await client.get(QUEUE)
    assert response.status_code == 200 and "s3://" not in response.text
    (item,) = response.json()["items"]
    assert item["activation_request_id"] == pending["activation_request_id"]
    assert item["metric_deltas"] == {"accuracy": 0.25}
    stage = f"activation-requests/{item['activation_request_id']}/review"
    review = {
        "review_decision": action,
        "review_reason": "verified",
        "idempotency_key": "review",
        "metadata": {**EXPECTED, "expected_target_environment": "staging"},
    }
    if action == "approved":
        review.update(
            registry_alias="model",
            previous_artifact_uri="s3://models/old",
            previous_artifact_digest=PREVIOUS,
        )
        await submit(
            stage, "X-Reviewed-By", {**review, "previous_artifact_digest": CANDIDATE}, "owner", 409
        )
    await submit(stage, "X-Reviewed-By", review, "Manager", 403)
    await submit(stage, "X-Reviewed-By", {**review, **stale}, "owner", 409)
    await submit(
        stage,
        "X-Reviewed-By",
        {**review, "metadata": {**EXPECTED, "expected_target_environment": "production"}},
        "owner",
        409,
    )
    first, competing = await asyncio.gather(
        *(
            client.post(
                ROOT + stage,
                headers={"X-Reviewed-By": f"owner-{n}"},
                json={**review, "idempotency_key": f"review-{n}"},
            )
            for n in range(2)
        )
    )
    assert sorted([first.status_code, competing.status_code]) == [200, 409]
    winner = 0 if first.status_code == 200 else 1
    review["idempotency_key"] = f"review-{winner}"
    replay = await submit(stage, "X-Reviewed-By", review, f"owner-{winner}")
    assert replay["replay"] and bool(replay["activation_command"]) == (action == "approved")
    await submit(stage, "X-Reviewed-By", review, "manager", 409)
    assert (await client.get(QUEUE)).json()["items"] == []
    assert (
        await database.admin.fetchval("SELECT count(*) FROM decision_model_activation_reviews") == 1
    )
    assert (
        await database.admin.fetchval(
            "SELECT count(*) FROM decision_model_registry_activation_claims"
        )
        == 0
    )


async def test_resume_lists_only_my_releases_with_existing_targets(database, client):
    await _apply_and_hand_ownership(database)
    from _model_chain import seed_activated_model

    seeded = await seed_activated_model(
        database.admin, tenant=TENANT, model_id="m", with_receipt=False
    )
    url = "/v1/decisions/review-queue?workflow=model_release"
    assert (await client.get(url)).status_code == 400
    for actor, tenant in (("tester", OTHER), ("someone", TENANT)):
        response = await client.get(url, headers={"X-Evaluated-By": actor, "X-Tenant-Id": tenant})
        assert response.status_code == 200 and response.json()["items"] == []
    response = await client.get(url, headers={"X-Evaluated-By": "tester"})
    assert response.status_code == 200 and "s3://" not in response.text
    (row,) = response.json()["items"]
    assert row["evaluation_run_id"] == seeded["evaluation_run_id"]
    assert row["promotion_decision_id"] == seeded["promotion_decision_id"]
    assert row["requested_environments"] == ["staging"]
