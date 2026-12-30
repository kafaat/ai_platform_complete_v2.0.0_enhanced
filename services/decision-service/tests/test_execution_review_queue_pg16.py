"""The review queue is read-only. Revalidate the operator's selection at each write."""

from __future__ import annotations

import pytest
from test_advice_dispatch_boundary_pg16 import _seed_completed_visit
from test_advice_dispatch_boundary_pg16 import client as client
from test_advice_receipt_lifecycle_pg16 import world as world
from test_migration_033_pg16 import OTHER, TENANT
from test_migration_033_pg16 import database as database

pytestmark = [pytest.mark.integration, pytest.mark.security, pytest.mark.asyncio]
QUEUE = "/v1/decisions/review-queue"


async def rows(client, workflow, tenant=TENANT, **params):
    result = await client.get(
        QUEUE, params={"workflow": workflow, **params}, headers={"X-Tenant-Id": tenant}
    )
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["tenant_id"] == tenant and data["workflow"] == workflow and data["authoritative"]
    assert data["count"] == len(data["items"])
    assert "command_payload" not in result.text and "idempotency_key" not in result.text
    return data["items"]


async def test_only_current_plans_can_be_authorized_and_replay_cannot_bypass_digest(world, client):
    await world.start(cites=False, value={"season_id": "s1"})
    await world.until("authorize")
    before = await world.rows()
    assert not await rows(client, "authorization", tenant=OTHER)
    assert not await rows(client, "authorization", field_id="f-1", season_id="s2")
    assert not await rows(client, "execution")
    (plan,) = await rows(client, "authorization", field_id="f-1", season_id="s1")
    assert await world.rows() == before
    assert plan["execution_plan_id"] == world.plan and plan["reviewed_by"] == "reviewer"
    path = f"/v1/execution-plans/{world.plan}/authorize-dispatch"
    data = {
        **{
            k: plan[k]
            for k in ("decision_id", "candidate_lineage_id", "review_id", "policy_version")
        },
        "expected_plan_digest": plan["plan_digest"],
        "weather_snapshot_id": "wx-1",
        "resource_snapshot_id": "resources-1",
        "authorization_reason": "Checked the weather and resources",
        "idempotency_key": "key1",
    }
    for patch in [
        {"expected_plan_digest": "b" * 64},
        {"policy_version": "different-policy"},
        {"authorization_reason": " "},
    ]:
        assert (await client.post(path, json=data | patch)).status_code == 409
    assert (
        await client.post(path, json=data, headers={"X-Authorized-By": "Reviewer"})
    ).status_code == 403
    assert await world.rows() == before
    result = await client.post(path, json=data)
    assert result.status_code == 200, result.text
    assert not await rows(client, "authorization")
    assert not await rows(client, "execution")
    assert (await client.post(path, json=data)).json()["replay"] is True
    stale = await client.post(path, json=data | {"expected_plan_digest": "b" * 64})
    assert stale.status_code == 409 and stale.json()["detail"] == "plan_revision_mismatch"
    assert not (await world.rows())["decision_execution_requests"]


async def test_independent_observation_scope_and_outcome_are_required_for_learning(world, client):
    await world.start(cites=False, value={"season_id": "s1"})
    await world.until("request")
    await _seed_completed_visit(world)
    (item,) = await rows(client, "execution")
    assert not item["outcome_id"] and item["receipt_id"] == "visit-receipt"
    assert not await rows(client, "execution", tenant=OTHER)
    assert not await rows(client, "execution", field_id="f-2", season_id="s1")
    scope = {k: item[k] for k in ("field_id", "season_id", "decision_id", "execution_request_id")}
    verify = "/v1/execution-requests/visit/verify-outcome"
    actual = {"review_scope": scope, "observed_value": 0, "unit": "mm", "measurement": "water"}
    body = {
        **{
            k: item[k]
            for k in ("decision_id", "execution_plan_id", "dispatch_authorization_id", "receipt_id")
        },
        "verification_state": "verified_failure",
        "evidence_snapshot_id": "measured-1",
        "actual": actual,
        "idempotency_key": "k1",
    }
    for altered in [
        {},
        {"unit": "mm"},
        {**actual, "review_scope": {**scope, "season_id": "s2"}},
    ]:
        assert (await client.post(verify, json=body | {"actual": altered})).status_code == 409
    assert (
        await client.post(verify, json=body, headers={"X-Verified-By": "Operator"})
    ).status_code == 409
    result = await client.post(verify, json=body)
    assert result.status_code == 200, result.text
    assert (
        await client.post(verify, json=body, headers={"X-Verified-By": "other"})
    ).status_code == 409
    (verified,) = await rows(client, "execution")
    assert verified["observation"] == {"value": 0, "measurement": "water", "unit": "mm"}
    assert verified["zone_count"] == 0 and verified["resource_count"] == 0
    assert "actual" not in verified and "metrics" not in verified
    assert verified["success"] is False and verified["outcome_id"] == result.json()["outcome_id"]
    learn = f"/v1/outcomes/{verified['outcome_id']}/learning-attribution"
    payload = {
        "model_id": "m1",
        "metadata": {"review_scope": scope},
        "evidence_snapshot_id": verified["evidence_snapshot_id"],
        "label": "failure",
        "idempotency_key": "k2",
    }
    for key in scope:
        invalid = payload | {"metadata": {"review_scope": scope | {key: "other"}}}
        assert (await client.post(learn, json=invalid)).status_code == 409
    assert (await client.post(learn, json=payload)).status_code == 200
    assert (await client.post(learn, json=payload)).json()["replay"] is True
    assert (
        await client.post(learn, json=payload, headers={"X-Attributed-By": "other"})
    ).status_code == 409
    assert await world.admin.fetchval("SELECT count(*) FROM decision_learning_attributions") == 1
