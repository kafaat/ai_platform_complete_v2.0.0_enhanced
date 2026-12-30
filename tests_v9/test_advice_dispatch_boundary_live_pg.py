"""Platform advice challenges under RLS, with an in-process decision-service stand-in."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from live_connection import rolled_back_connection

from shared import water_ledger_version
from shared.ai import advice_audit_receipt as advice
from shared.security.service_tenant_assertion import verify_tenant_assertion

pytestmark = [pytest.mark.security, pytest.mark.integration, pytest.mark.asyncio]
KEY = "local-test-key-advice-dispatch-only"
AUTHORIZE = "/api/v1/execution-plans/plan/authorize-dispatch"
PROOF = {
    "decision_id": "decision",
    "review_id": "review",
    "candidate_lineage_id": "lineage",
    "policy_version": "v1",
    "weather_snapshot_id": "weather",
    "resource_snapshot_id": "resources",
    "idempotency_key": "approve-once",
}


@pytest.fixture
async def platform(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    monkeypatch.setenv("DECISION_SERVICE_TOKEN", KEY)
    from api.routers import decision_review
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    actor = UserSchema(str(uuid4()), str(uuid4()), UserRole.OWNER, "owner")
    app = FastAPI()
    app.include_router(decision_review.router)
    for route in decision_review.router.routes:
        for dep in route.dependant.dependencies:
            if dep.name == "user":
                app.dependency_overrides[dep.call] = lambda: actor
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, actor


async def test_only_the_current_verified_event_gets_a_signed_answer_when_execution_is_requested(
    platform, monkeypatch
):
    """The owner asks about the field when the execution is requested, not when the plan is
    authorized: a plan called an irrigation may be authorized in order to stop the water."""
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("requires a migrated TEST_DATABASE_URL")
    pytest.importorskip("asyncpg")
    from api import decision_service_client as facade
    from api import platform_runtime
    from api.event_bus import EventBus, EventType
    from api.persisted_canonical_repositories import field_material_digest
    from fastapi import HTTPException

    _, actor = platform
    tenant, field = actor.tenant_id, uuid4().hex
    order = {"target_type": "device", "target_id": "valve", "idempotency_key": "open-once"}
    answers = []
    question = {
        "reason": advice.FIELD_UNCHECKED,
        "field_id": field,
        "operations": [{"operation_type": "irrigation"}],
    }

    async def owner(path, payload, *, tenant_id, requested_by, assertion=None):
        assert tenant_id == tenant and requested_by == actor.user_id
        assert urlsplit(path).path == "/v1/dispatch-authorizations/authorization/execute"
        if not assertion:
            raise HTTPException(409, {"detail": question})
        verify_tenant_assertion(
            assertion["X-Tenant-Assertion"],
            {"current": KEY},
            water_ledger_version.SERVICE,
            tenant,
            expected_method="POST",
            expected_path=path,
            expected_request_id=assertion["X-Request-Id"],
        )
        answers.append(parse_qs(urlsplit(path).query)[advice.FIELD_UNCHANGED_KEY][0])
        return {**payload, "replay": len(answers) > 1}

    async def request():
        return await facade.create_execution_request(
            "authorization", order, tenant_id=tenant, requested_by=actor.user_id
        )

    monkeypatch.setattr(facade, "decision_post_json", owner)
    async with rolled_back_connection() as conn:
        monkeypatch.setattr(platform_runtime, "_DB_POOL", conn)
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await conn.execute(
            "INSERT INTO fields(field_id,tenant_id,name,crop) VALUES($1,$2::uuid,'advice','wheat')",
            field,
            tenant,
        )
        digest = await field_material_digest(conn, tenant_id=tenant, field_id=field)

        async def event(status="verified", producer=advice.ADVICE_EVENT_ACTOR, material=digest):
            sent = await EventBus(conn, conn=conn).emit(
                event_type=EventType.AI_SUGGESTION,
                tenant_id=tenant,
                entity_type="field",
                entity_id=field,
                actor_id=producer,
                payload={
                    "runtime": advice.ADVICE_RUNTIME,
                    "field_id": field,
                    "advisory_validation": {"status": status},
                    "field_material_digest": material,
                    "partial": True,
                },
            )
            return sent.event_id

        for receipt, reason in (
            (str(uuid4()), "receipt_not_persisted"),
            (await event("blocked"), "advice_not_verified"),
            (await event(producer="other"), "not_an_advice_receipt"),
            (await event(material=None), advice.FIELD_NOT_RECORDED),
        ):
            question["receipt_id"] = receipt
            with pytest.raises(HTTPException) as refused:
                await request()
            assert refused.value.status_code == 409 and refused.value.detail["reason"] == reason
        assert answers == []
        receipt = question["receipt_id"] = await event()
        assert (await request())["replay"] is False
        assert (await request())["replay"] is True
        await conn.execute("UPDATE fields SET crop='barley' WHERE field_id=$1", field)
        with pytest.raises(HTTPException) as stale:
            await request()
        assert stale.value.status_code == 409
        assert stale.value.detail["reason"] == advice.FIELD_CHANGED
        assert answers == [receipt, receipt]


async def test_the_platform_answers_no_field_question_when_a_plan_is_authorized(
    platform, monkeypatch
):
    """An authorization may be needed to stop the water, so nothing is signed about the field."""
    from api import decision_service_client as facade
    from fastapi import HTTPException

    client, _ = platform
    question = {"reason": advice.FIELD_UNCHECKED, "receipt_id": str(uuid4()), "field_id": "field"}
    owner = AsyncMock(side_effect=HTTPException(409, {"detail": question}))
    monkeypatch.setattr(facade, "decision_post_json", owner)
    refused = await client.post(AUTHORIZE, json=PROOF)
    assert refused.status_code == 409, refused.text
    owner.assert_awaited_once()
    assert owner.await_args.args[0] == "/v1/execution-plans/plan/authorize-dispatch"
    assert "assertion" not in owner.await_args.kwargs


async def test_new_advice_cannot_enter_via_authorization_or_learning_extras(platform, monkeypatch):
    from api import decision_service_client as facade

    client, _ = platform
    remote = AsyncMock()
    monkeypatch.setattr(facade, "decision_post_json", remote)
    for path, body in (
        (AUTHORIZE, PROOF),
        (
            "/api/v1/outcomes/o/learning-attribution",
            {
                "model_id": "model",
                "label": "success",
                "evidence_snapshot_id": "ev",
                "idempotency_key": "i",
            },
        ),
    ):
        refused = await client.post(
            path, json={**body, "undeclared": [{"advice_receipt_id": str(uuid4())}]}
        )
        assert (
            refused.status_code == 422
            and refused.json()["detail"]["reason"] == advice.UNBOUND_ADVICE
        )
    remote.assert_not_awaited()


@pytest.mark.parametrize("replay", [True, False])
async def test_incomplete_owner_proofs_are_never_confirmed(platform, monkeypatch, replay):
    from api import decision_service_client as facade

    client, actor = platform
    flags = {
        "authoritative": True,
        "persisted": True,
        "tenant_id": actor.tenant_id,
        "replay": replay,
    }
    verify = {
        "execution_plan_id": "plan",
        "dispatch_authorization_id": "auth",
        "decision_id": "decision",
        "receipt_id": "receipt",
        "verification_state": "verified_success",
        "evidence_snapshot_id": "ev",
        "idempotency_key": "verify",
    }
    learn = {
        "model_id": "model",
        "label": "success",
        "evidence_snapshot_id": "ev",
        "idempotency_key": "attribute",
    }
    for path, body, incomplete in (
        (
            AUTHORIZE,
            PROOF,
            {
                "authorized_by": "someone-else",
                "authorized_at": "now",
                "execution_plan_id": "plan",
                "dispatch_authorization_id": "auth",
                "authorization_state": "authorized",
            },
        ),
        (
            "/api/v1/execution-requests/request/verify-outcome",
            verify,
            {
                "execution_request_id": "request",
                "outcome_id": "outcome",
                "verified_by": actor.user_id,
                "verified_at": "now",
                "success": False,
            },
        ),
        (
            "/api/v1/outcomes/outcome/learning-attribution",
            learn,
            {
                "outcome_id": "outcome",
                "learning_state": "attributed",
                "attribution_method": "verified_outcome",
                "attributed_by": actor.user_id,
                "attributed_at": "now",
                "learning_attribution_id": "label",
                "weight": 1.0,
                "decision_id": "decision",
            },
        ),
    ):
        reply = AsyncMock(return_value={**flags, **body, **incomplete})
        monkeypatch.setattr(facade, "decision_post_json", reply)
        denied = await client.post(path, json=body)
        assert denied.status_code == 503, denied.text
        reply.assert_awaited_once()
