"""Authorization revalidates a partial advisory decision. No adapter is run."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import main
import pytest
import pytest_asyncio
from decision_chain_fixture import seed_calibration_task
from test_advice_receipt_lifecycle_pg16 import MAX_AGE, TENANT, VERIFY
from test_advice_receipt_lifecycle_pg16 import world as world
from test_migration_033_pg16 import database as database

from shared import water_ledger_version
from shared.ai import advice_audit_receipt as advice
from shared.security.tenant_assertion_headers import tenant_assertion_headers

pytestmark = [pytest.mark.integration, pytest.mark.security, pytest.mark.asyncio]
KEY = "local-test-advice-decision-proof-only"


@pytest_asyncio.fixture
async def client(monkeypatch):
    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", KEY)
    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app),
        base_url="http://test",
        headers={
            "Authorization": f"Bearer {KEY}",
            "X-Tenant-Id": TENANT,
            "X-Authorized-By": "operator",
            "X-Verified-By": "verifier",
            "X-Attributed-By": "analyst",
        },
    ) as http:
        yield http


async def test_advice_is_checked_again_before_returning_an_existing_authorization(world, client):
    await world.start(value={"partial": True, "missing_inputs": ["soil"]})
    await world.until("authorize")
    path = f"/v1/execution-plans/{world.plan}/authorize-dispatch"
    body = {
        "decision_id": world.decision,
        "review_id": world.review,
        "candidate_lineage_id": world.lineage,
        "idempotency_key": uuid4().hex,
        "policy_version": "v1",
        "weather_snapshot_id": "wx-1",
        "resource_snapshot_id": "r-1",
    }

    async def ask(word=None, *, signed=True, actor="operator"):
        url = path
        headers = {"X-Authorized-By": actor}
        if word:
            url += f"?{advice.FIELD_UNCHANGED_KEY}={word}"
            if signed:
                headers.update(
                    tenant_assertion_headers(
                        key=KEY,
                        key_id="current",
                        service=water_ledger_version.SERVICE,
                        tenant_id=TENANT,
                        method="POST",
                        path=url,
                    )
                )
        return await client.post(url, json=body, headers=headers)

    before = await world.rows()
    assert (await ask(world.advice, signed=False)).status_code == 403
    for word in (None, str(uuid4())):
        blocked = await ask(word)
        assert blocked.status_code == 409, blocked.text
        detail = blocked.json()["detail"]
        assert detail["reason"] == advice.FIELD_UNCHECKED
        assert detail["receipt_id"] == world.advice and detail["field_id"] == "f-1"
    assert await world.rows() == before
    first = await ask(world.advice)
    assert first.status_code == 200 and first.json()["replay"] is False, first.text
    replay_without_check = await ask()
    assert replay_without_check.status_code == 409
    assert replay_without_check.json()["detail"]["reason"] == advice.FIELD_UNCHECKED
    replay = await ask(world.advice)
    assert (
        replay.json()["replay"] is True
        and replay.json()["dispatch_authorization_id"] == first.json()["dispatch_authorization_id"]
    )
    assert (await ask(world.advice, actor="other")).status_code == 409
    with world.env.context() as changed:
        changed.setenv(MAX_AGE, "60")
        expired = await ask(world.advice)
        assert expired.status_code == 409 and expired.json()["detail"] == "receipt_expired"
    with world.env.context() as changed:
        changed.setenv(VERIFY, "a" * 64)
        invalid = await ask(world.advice)
        assert (
            invalid.status_code == 409 and invalid.json()["detail"] == "receipt_signature_invalid"
        )
    assert len((await world.rows())["decision_dispatch_authorizations"]) == 1
    assert (
        await world.admin.fetchval(
            "SELECT count(*) FROM decision_outbox_events WHERE event_type='DISPATCH_AUTHORIZATION_CREATED'"
        )
        == 1
    )
    assert not (await world.rows())["decision_execution_requests"]


async def test_unbound_citations_cannot_be_added_to_an_existing_decision(client, monkeypatch):
    plan = {
        "decision_id": "d",
        "review_id": "review",
        "candidate_lineage_id": "lineage",
        "policy_version": "p",
        "weather_snapshot_id": "w",
        "resource_snapshot_id": "r",
        "idempotency_key": "authorize",
    }
    feedback = {
        "model_id": "model",
        "label": "success",
        "evidence_snapshot_id": "ev",
        "idempotency_key": "learn",
    }
    extra = {"audit_event": {"receipt_id": str(uuid4())}}
    for path, writer, body in (
        (
            "/v1/execution-plans/p/authorize-dispatch",
            "authorize_dispatch",
            {**plan, "undeclared": extra},
        ),
        (
            "/v1/outcomes/o/learning-attribution",
            "create_learning_attribution",
            {**feedback, "metadata": extra},
        ),
    ):
        save = AsyncMock()
        monkeypatch.setattr(main, writer, save)
        denied = await client.post(path, json=body)
        assert (
            denied.status_code == 422 and denied.json()["detail"]["reason"] == advice.UNBOUND_ADVICE
        )
        save.assert_not_awaited()


async def test_inconsistent_or_unlinked_outcomes_do_not_become_learning_labels(world, client):
    await world.start(value={"partial": True})
    await seed_calibration_task(world.admin, TENANT, world.decision, "task-1")
    for outcome, request, verdict in (("unlinked", None, True), ("contradictory", "task-1", False)):
        await world.admin.execute(
            """INSERT INTO outcome_record(outcome_id,tenant_id,decision_id,success,
                      verification_state,evidence_snapshot_id,execution_request_id)
               VALUES($1,$2::uuid,$3,$4,'verified_success','ev-1',$5)""",
            outcome,
            TENANT,
            world.decision,
            verdict,
            request,
        )
        denied = await client.post(
            f"/v1/outcomes/{outcome}/learning-attribution",
            json={
                "model_id": "model",
                "label": "success" if verdict else "failure",
                "evidence_snapshot_id": "ev-1",
                "idempotency_key": uuid4().hex,
            },
        )
        assert denied.status_code == (404 if request is None else 409), denied.text
    assert await world.admin.fetchval("SELECT count(*) FROM decision_learning_attributions") == 0


async def test_a_receipt_from_a_different_visit_cannot_label_the_same_decision(world, client):
    await world.start(value={"partial": True})
    await seed_calibration_task(world.admin, TENANT, world.decision, "visit-a")
    await world.admin.execute(
        """INSERT INTO outcome_record(outcome_id,tenant_id,decision_id,success,receipt_id,
                  verification_state,evidence_snapshot_id,execution_request_id)
           VALUES('other',$1::uuid,$2,true,'visit-b','verified_success','ev-1','visit-a')""",
        TENANT,
        world.decision,
    )
    refused = await client.post(
        "/v1/outcomes/other/learning-attribution",
        json={
            "model_id": "model",
            "label": "success",
            "evidence_snapshot_id": "ev-1",
            "idempotency_key": uuid4().hex,
        },
    )
    assert refused.status_code == 404, refused.text
    assert await world.admin.fetchval("SELECT count(*) FROM decision_learning_attributions") == 0


async def test_a_completed_field_visit_needs_its_own_receipt_and_matching_evidence(world, client):
    """Seed a terminal task in isolation. An advice id alone cannot verify a visit."""
    await world.start(value={"partial": True, "missing_inputs": ["soil"]})
    await world.until("request")
    await world.admin.execute(
        """INSERT INTO decision_execution_requests
            (tenant_id,execution_request_id,dispatch_authorization_id,execution_plan_id,decision_id,
             target_type,target_id,operation_type,status,idempotency_key,request_hash,requested_by,
             receipt_id,receipt_status,received_at)
           VALUES($1::uuid,'visit',$2,$3,$4,'task','field-visit','inspection','accepted',
                  'visit','visit','operator','visit-receipt','accepted',now())""",
        TENANT,
        world.authorization,
        world.plan,
        world.decision,
    )
    await world.admin.execute(
        """INSERT INTO decision_execution_delivery_attempts
              (tenant_id,delivery_attempt_id,execution_request_id,adapter_id,adapter_kind,
               delivery_token_hash,receipt_id,receipt_status,received_at)
           VALUES($1::uuid,'attempt','visit','test','task','h','visit-receipt','accepted',now())""",
        TENANT,
    )
    # It is now too late to authorize new work. A completed task can still be documented.
    world.env.setenv(MAX_AGE, "60")
    path = "/v1/execution-requests/visit/verify-outcome"
    proof = {
        "execution_plan_id": world.plan,
        "dispatch_authorization_id": world.authorization,
        "decision_id": world.decision,
        "receipt_id": "visit-receipt",
        "verification_state": "verified_success",
        "evidence_snapshot_id": "ev-confirmation",
        "actual": {"visited": True},
        "idempotency_key": "verify",
    }
    for patch, status in (
        ({"receipt_id": world.advice}, 409),
        ({"evidence_snapshot_id": ""}, 422),
        ({"metrics": {"audit_event": {"receipt_id": world.advice}}}, 422),
    ):
        assert (await client.post(path, json={**proof, **patch})).status_code == status
    assert await world.admin.fetchval("SELECT count(*) FROM outcome_record") == 0
    outcome = await client.post(path, json=proof)
    assert outcome.status_code == 200 and outcome.json()["success"] is True, outcome.text
    assert (await client.post(path, json=proof)).json()["replay"] is True
    feedback = {
        "model_id": "model",
        "label": "success",
        "evidence_snapshot_id": "ev-confirmation",
        "idempotency_key": "learn",
    }
    learn = f"/v1/outcomes/{outcome.json()['outcome_id']}/learning-attribution"
    mismatch = await client.post(learn, json={**feedback, "evidence_snapshot_id": "ev-other"})
    assert mismatch.status_code == 409 and mismatch.json()["detail"] == "evidence_snapshot_mismatch"
    attributed = await client.post(learn, json=feedback)
    assert attributed.status_code == 200 and attributed.json()["decision_id"] == world.decision, (
        attributed.text
    )
    assert (await client.post(learn, json=feedback)).json()["replay"] is True
    assert await world.admin.fetchval("SELECT count(*) FROM outcome_record") == 1
    assert await world.admin.fetchval("SELECT count(*) FROM decision_learning_attributions") == 1
