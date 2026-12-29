"""Real BFF HTTP routes retain the owning service's opaque correlation identity.

The service facade and authenticated-user dependency are explicit test doubles;
this suite proves response projection and identity forwarding, not DB persistence
or JWT validation. No execution command or downstream network request is issued.
"""

import api.decision_service_client as facade
import api.main  # noqa: F401
import api.routers.decision_review as routes
import pytest
from core.canonical_schemas import UserRole, UserSchema
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit
USER = UserSchema(
    user_id="correlation-reviewer",
    tenant_id="00000000-0000-0000-0000-000000000002",
    role=UserRole.MANAGER,
    name_ar="مراجع",
)
CORRELATION = "21ff8426-f30e-4ff2-b8f9-9d69655fd4b4"
_MISSING = object()


def _case(kind):
    payload = {
        "decision_id": "dec_1",
        "review_id": "review_1",
        "candidate_lineage_id": "lineage_1",
        "idempotency_key": "request_1",
    }
    result = {
        **payload,
        "authoritative": True,
        "persisted": True,
        # The owning service echoes the JWT tenant; the review route proves it matches.
        "tenant_id": str(USER.tenant_id),
        "execution_plan_id": "plan_1",
        "dispatch_authorization_id": "auth_1",
        "execution_request_id": "exec_1",
    }
    if kind == "review":
        payload.update(
            action="approve", expected_state="pending_approval", decision_value_digest="a" * 64
        )
        result.update(
            previous_state="pending_approval",
            state="approved",
            reviewed_by=USER.user_id,
            reviewed_at="2026-10-16T00:00:00Z",
            decision_value_digest="a" * 64,
        )
        return (
            "/api/v1/decisions/dec_1/review",
            routes,
            "ds_review_decision",
            "reviewed_by",
            payload,
            result,
        )
    if kind == "plan":
        payload.update(operation_type="inspection")
        result.update(
            plan_state="planned",
            plan_digest="b" * 64,
            created_by=USER.user_id,
            created_at="2026-10-16T00:00:00Z",
        )
        return (
            "/api/v1/decisions/dec_1/execution-plan",
            facade,
            "create_execution_plan",
            "created_by",
            payload,
            result,
        )
    if kind == "authorize":
        payload.update(
            expected_plan_state="planned",
            policy_version="p1",
            weather_snapshot_id="w1",
            resource_snapshot_id="r1",
        )
        result.update(
            payload,
            authorization_state="authorized",
            authorized_by=USER.user_id,
            authorized_at="2026-10-16T00:00:00Z",
        )
        return (
            "/api/v1/execution-plans/plan_1/authorize-dispatch",
            facade,
            "authorize_dispatch",
            "authorized_by",
            payload,
            result,
        )
    payload.update(
        dispatch_authorization_id="auth_1",
        execution_plan_id="plan_1",
        target_type="task",
        target_id="synthetic-only",
        operation_type="inspection",
    )
    result.update(
        payload,
        execution_state="queued",
        requested_by=USER.user_id,
        requested_at="2026-10-16T00:00:00Z",
    )
    return (
        "/api/v1/dispatch-authorizations/auth_1/execute",
        facade,
        "create_execution_request",
        "requested_by",
        payload,
        result,
    )


@pytest.mark.parametrize("kind", ["review", "plan", "authorize", "execute"])
@pytest.mark.parametrize("correlation", [CORRELATION, None, _MISSING])
@pytest.mark.parametrize("replay", [False, True])
def test_bff_http_retains_service_correlation(monkeypatch, kind, correlation, replay):
    url, module, method, actor_key, payload, result = _case(kind)
    if correlation is not _MISSING:
        result["correlation_id"] = correlation
    result["replay"] = replay
    payload["correlation_id"] = "caller-must-not-own-the-trace"
    observed = {}

    async def remote(identity, body, **kwargs):
        observed.update(kwargs)
        assert "correlation_id" not in body
        return result

    monkeypatch.setattr(module, method, remote)
    app = FastAPI()
    app.include_router(routes.router)
    # Override only the original user permission dependencies on this test app.
    # The actual endpoint, Pydantic body and HTTP serialization still execute.
    for route in routes.router.routes:
        for dependency in route.dependant.dependencies:
            if dependency.name == "user":
                app.dependency_overrides[dependency.call] = lambda: USER
    response = TestClient(app).post(url, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["correlation_id"] == (None if correlation is _MISSING else correlation)
    assert response.json()["replay"] is replay
    assert observed["tenant_id"] == str(USER.tenant_id)
    assert observed[actor_key] == USER.user_id


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize(
    "tenant_id",
    ["00000000-0000-0000-0000-000000000003", None, "", 123, _MISSING],
)
def test_dispatch_authorization_rejects_unbound_owner_receipt(monkeypatch, tenant_id, replay):
    url, module, method, _, payload, result = _case("authorize")
    result["replay"] = replay
    if tenant_id is _MISSING:
        result.pop("tenant_id")
    else:
        result["tenant_id"] = tenant_id

    async def remote(identity, body, **kwargs):
        assert kwargs["tenant_id"] == str(USER.tenant_id)
        return result

    monkeypatch.setattr(module, method, remote)
    app = FastAPI()
    app.include_router(routes.router)
    for route in routes.router.routes:
        for dependency in route.dependant.dependencies:
            if dependency.name == "user":
                app.dependency_overrides[dependency.call] = lambda: USER
    response = TestClient(app).post(url, json=payload)
    assert response.status_code == 503, response.text
    assert "auth_1" not in response.text


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize(
    "tenant_id",
    [str(USER.tenant_id), "00000000-0000-0000-0000-000000000003", None, "", 123, _MISSING],
)
def test_outcome_verification_requires_tenant_bound_owner_receipt(monkeypatch, tenant_id, replay):
    payload = {
        "execution_plan_id": "plan_1",
        "dispatch_authorization_id": "auth_1",
        "decision_id": "dec_1",
        "receipt_id": "rec_1",
        "verification_state": "verified_success",
        "evidence_snapshot_id": "ev_1",
        "idempotency_key": "idem_1",
    }
    result = {
        **payload,
        "authoritative": True,
        "persisted": True,
        "execution_request_id": "exec_1",
        "outcome_id": "out_1",
        "success": True,
        "verified_by": USER.user_id,
        "verified_at": "2026-12-19T00:00:00Z",
        "replay": replay,
    }
    if tenant_id is not _MISSING:
        result["tenant_id"] = tenant_id

    async def remote(identity, body, **kwargs):
        assert identity == "exec_1"
        assert kwargs["tenant_id"] == str(USER.tenant_id)
        assert kwargs["verified_by"] == USER.user_id
        return result

    monkeypatch.setattr(facade, "verify_execution_outcome", remote)
    app = FastAPI()
    app.include_router(routes.router)
    for route in routes.router.routes:
        for dependency in route.dependant.dependencies:
            if dependency.name == "user":
                app.dependency_overrides[dependency.call] = lambda: USER
    url = "/api/v1/execution-requests/exec_1/verify-outcome"
    response = TestClient(app).post(url, json=payload)
    if tenant_id == str(USER.tenant_id):
        assert response.status_code == 200, response.text
        assert response.json()["outcome_id"] == "out_1"
        assert response.json()["replay"] is replay
        result["verified_by"] = "other-user"
        assert TestClient(app).post(url, json=payload).status_code == 503
    else:
        assert response.status_code == 503, response.text
        assert "out_1" not in response.text


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize(
    "tenant_id",
    [str(USER.tenant_id), "00000000-0000-0000-0000-000000000003", None, "", 123, _MISSING],
)
def test_learning_attribution_requires_tenant_bound_owner_receipt(monkeypatch, tenant_id, replay):
    payload = {
        "model_id": "m1",
        "feature_set_id": "fs1",
        "attribution_method": "verified_outcome",
        "label": "qualified",
        "weight": 1.0,
        "evidence_snapshot_id": "ev1",
        "idempotency_key": "idem1",
    }
    result = {
        **payload,
        "authoritative": True,
        "persisted": True,
        "outcome_id": "out1",
        "decision_id": "dec1",
        "execution_request_id": "exec1",
        "learning_attribution_id": "attr1",
        "learning_state": "attributed",
        "attributed_by": USER.user_id,
        "attributed_at": "2026-12-19T00:00:00Z",
        "replay": replay,
    }
    if tenant_id is not _MISSING:
        result["tenant_id"] = tenant_id

    async def remote(identity, body, **kwargs):
        assert identity == "out1"
        assert kwargs["tenant_id"] == str(USER.tenant_id)
        assert kwargs["attributed_by"] == USER.user_id
        return result

    monkeypatch.setattr(facade, "create_learning_attribution", remote)
    app = FastAPI()
    app.include_router(routes.router)
    for route in routes.router.routes:
        for dependency in route.dependant.dependencies:
            if dependency.name == "user":
                app.dependency_overrides[dependency.call] = lambda: USER
    url = "/api/v1/outcomes/out1/learning-attribution"
    response = TestClient(app).post(url, json=payload)
    if tenant_id == str(USER.tenant_id):
        assert response.status_code == 200, response.text
        assert response.json()["learning_attribution_id"] == "attr1"
        assert response.json()["replay"] is replay
        result["attributed_by"] = "other-user"
        assert TestClient(app).post(url, json=payload).status_code == 503
    else:
        assert response.status_code == 503, response.text
        assert "attr1" not in response.text
