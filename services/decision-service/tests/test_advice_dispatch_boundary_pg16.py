"""Authorization revalidates a partial advisory decision. No adapter is run."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import main
import pytest
import pytest_asyncio
from decision_chain_fixture import seed_calibration_task
from test_advice_receipt_lifecycle_pg16 import MAX_AGE, SIGN, TENANT, VERIFY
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


async def test_an_authorization_does_not_ask_for_the_field_and_is_given_again(world, client):
    """The plan is called an irrigation, and the valve may be told to close under it. Whether the
    field is unchanged is asked of what opens water, when it is requested."""
    await world.start(value={"partial": True, "missing_inputs": ["soil"]}, valve="close")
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

    async def ask(actor="operator", **other):
        return await client.post(path, json=body | other, headers={"X-Authorized-By": actor})

    before = await world.rows()
    with world.env.context() as changed:
        changed.setenv(MAX_AGE, "60")
        expired = await ask()
        assert expired.status_code == 409 and expired.json()["detail"] == "receipt_expired"
    with world.env.context() as changed:
        changed.setenv(VERIFY, "a" * 64)
        invalid = await ask()
        assert invalid.status_code == 409
        assert invalid.json()["detail"] == "receipt_signature_invalid"
    assert await world.rows() == before
    first = await ask()
    assert first.status_code == 200 and first.json()["replay"] is False, first.text
    world.authorization = first.json()["dispatch_authorization_id"]
    # The answer was lost and the advice has expired since: the same person still gets it.
    world.env.setenv(MAX_AGE, "60")
    replay = await ask()
    assert replay.status_code == 200 and replay.json()["replay"] is True, replay.text
    assert replay.json()["dispatch_authorization_id"] == world.authorization
    for other in (await ask("other"), await ask(weather_snapshot_id="wx-2")):
        assert other.status_code == 409
    assert len((await world.rows())["decision_dispatch_authorizations"]) == 1
    assert (
        await world.admin.fetchval(
            "SELECT count(*) FROM decision_outbox_events WHERE event_type='DISPATCH_AUTHORIZATION_CREATED'"
        )
        == 1
    )
    # It opens nothing, and it closes.
    close, world.valve = world.valve, "open_valve"
    assert await world.step("request") == {"status": "conflict", "reason": "receipt_expired"}
    world.valve, world.advice = close, None
    assert (await world.step("request"))["status"] == "ok"
    assert (await world.step("claim"))["status"] == "ok"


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


async def _seed_completed_visit(world):
    """Only fixture rows. No task is sent for execution."""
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


async def test_a_completed_field_visit_needs_its_own_receipt_and_matching_evidence(world, client):
    """Seed a terminal task in isolation. An advice id alone cannot verify a visit."""
    await world.start(value={"partial": True, "missing_inputs": ["soil"]})
    await world.until("request")
    await _seed_completed_visit(world)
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


@pytest.mark.skipif(
    urlsplit(os.getenv("TEST_DATABASE_URL", "")).hostname not in {"localhost", "127.0.0.1", "::1"},
    reason="requires a second disposable, migrated platform database on loopback",
)
async def test_platform_and_decision_service_recheck_advice_across_databases(world, monkeypatch):
    """Real signed HTTP through both ASGI apps. Only the network transport is replaced."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "sahool-platform"))
    from api import decision_service_client, platform_runtime
    from api.event_bus import EventBus, EventType
    from api.persisted_canonical_repositories import field_material_digest
    from api.routers import decision_review
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI

    from tests_v9.live_connection import rolled_back_connection

    monkeypatch.setenv("DECISION_SERVICE_URL", "http://decision.invalid")
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", KEY)
    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", KEY)
    monkeypatch.setenv("DECISION_REQUIRE_SEPARATION_OF_DUTIES", "true")
    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    monkeypatch.setenv(SIGN, world.owner.private_bytes_raw().hex())
    jwt_key = "isolated-test-jwt-key-" + uuid4().hex
    monkeypatch.setenv("JWT_SECRET", jwt_key)
    monkeypatch.setattr(platform_runtime, "JWT_SECRET", jwt_key)
    monkeypatch.setattr(platform_runtime, "JWT_VERIFY_KEY", jwt_key)
    service = httpx.ASGITransport(app=main.app)
    checks = []

    async def in_process(_transport, request):
        assert request.url.host == "decision.invalid"
        assert advice.FIELD_UNCHANGED_KEY not in request.url.params
        if request.url.path.endswith("/execute"):
            checks.append(request.url.path)
        return await service.handle_async_request(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", in_process)
    app = FastAPI()
    app.include_router(decision_review.router)
    field, lineage = uuid4().hex, uuid4().hex
    async with (
        rolled_back_connection() as conn,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://platform"
        ) as bff,
    ):
        monkeypatch.setattr(platform_runtime, "_DB_POOL", conn)
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", TENANT)
        await conn.execute(
            "INSERT INTO fields(field_id,tenant_id,name,crop) VALUES($1,$2::uuid,'visit','wheat')",
            field,
            TENANT,
        )
        receipt = await EventBus(conn, conn=conn).emit(
            event_type=EventType.AI_SUGGESTION,
            tenant_id=TENANT,
            entity_type="field",
            entity_id=field,
            actor_id=advice.ADVICE_EVENT_ACTOR,
            payload={
                "runtime": advice.ADVICE_RUNTIME,
                "field_id": field,
                "partial": True,
                "field_material_digest": await field_material_digest(
                    conn, tenant_id=TENANT, field_id=field
                ),
                "advisory_validation": {"status": "verified"},
            },
        )
        stored = await decision_service_client.record_decision(
            {
                "decision_id": "dec_" + uuid4().hex,
                "decision_type": "inspection",
                "stage": "candidate",
                "field_id": field,
                "created_by": "originator",
                "decision_value": {
                    "candidate_lineage_id": lineage,
                    "advice_receipt_id": receipt.event_id,
                    "partial": True,
                    "missing_inputs": ["soil"],
                },
            },
            tenant_id=TENANT,
        )
        assert stored["authoritative"] and stored["persisted"]
        world.decision = stored["decision_id"]

        async def post(path, payload, actor="operator", status=200):
            user = UserSchema(actor, TENANT, UserRole.OWNER, "owner")
            response = await bff.post(
                "/api/v1/" + path,
                json=payload,
                headers={"Authorization": f"Bearer {platform_runtime.create_token(user)}"},
            )
            assert response.status_code == status, (path, response.text)
            return response.json()

        base = f"decisions/{world.decision}"
        review = await post(
            base + "/review",
            {
                "action": "approve",
                "reason": "field visit only",
                "candidate_lineage_id": lineage,
                "decision_value_digest": stored["decision_value_digest"],
                "idempotency_key": "review",
                "policy_version": "v1",
            },
            actor="reviewer",
        )
        linked = {"review_id": review["review_id"], "candidate_lineage_id": lineage}
        plan = await post(
            base + "/execution-plan",
            {**linked, "operation_type": "inspection", "idempotency_key": "plan"},
        )
        world.plan = plan["execution_plan_id"]
        authorize = f"execution-plans/{world.plan}/authorize-dispatch"
        body = {
            **linked,
            "decision_id": world.decision,
            "policy_version": "v1",
            "weather_snapshot_id": "wx-1",
            "resource_snapshot_id": "r-1",
            "idempotency_key": "authorize",
        }
        initial = await post(authorize, body)
        world.authorization = initial["dispatch_authorization_id"]
        assert initial["replay"] is False
        replay = await post(authorize, body)
        assert replay["replay"] and replay["dispatch_authorization_id"] == world.authorization
        await conn.execute("UPDATE fields SET crop='barley' WHERE field_id=$1", field)
        # What acts on the advice is asked for the field; the visit is refused and nothing written.
        execute = f"dispatch-authorizations/{world.authorization}/execute"
        stale = await post(
            execute,
            {
                "dispatch_authorization_id": world.authorization,
                "execution_plan_id": world.plan,
                "decision_id": world.decision,
                "target_type": "task",
                "target_id": "visit",
                "operation_type": "inspection",
                "command_payload": {},
                "idempotency_key": "execute",
            },
            status=409,
        )
        assert stale["detail"]["reason"] == advice.FIELD_CHANGED
        assert (await post(authorize, body))["dispatch_authorization_id"] == world.authorization
        assert checks == [f"/v1/{execute}"]
        assert len((await world.rows())["decision_dispatch_authorizations"]) == 1
        assert not (await world.rows())["decision_execution_requests"]

        # Document a visit that was already complete. The changed field blocks a new
        # request and cannot stand in for the visit's independent evidence.
        await _seed_completed_visit(world)
        outcome = await post(
            "execution-requests/visit/verify-outcome",
            {
                "decision_id": world.decision,
                "execution_plan_id": world.plan,
                "dispatch_authorization_id": world.authorization,
                "receipt_id": "visit-receipt",
                "evidence_snapshot_id": "ev-visit",
                "verification_state": "verified_success",
                "actual": {"visited": True},
                "idempotency_key": "verify",
            },
            actor="verifier",
        )
        assert outcome["success"] is True
        result = await post(
            f"outcomes/{outcome['outcome_id']}/learning-attribution",
            {
                "model_id": "model",
                "evidence_snapshot_id": "ev-visit",
                "label": "success",
                "idempotency_key": "attribute",
            },
            actor="analyst",
        )
        assert result["decision_id"] == world.decision and result["execution_request_id"] == "visit"
