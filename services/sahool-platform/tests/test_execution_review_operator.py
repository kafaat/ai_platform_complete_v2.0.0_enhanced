"""Permission, workflow and actor boundaries before any human handoff."""

from __future__ import annotations

from dataclasses import replace

import api.main  # noqa: F401
import pytest
from api.platform_runtime import get_current_user
from api.routers import decision_dispatch, decision_review
from core.canonical_schemas import UserRole, UserSchema
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit
MANAGER = UserSchema(
    user_id="actor",
    tenant_id="00000000-0000-0000-0000-000000000002",
    role=UserRole.MANAGER,
    name_ar="مراجع",
)


def _client(user):
    app = FastAPI()
    app.include_router(decision_dispatch.router)
    app.include_router(decision_review.router)
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


def test_unselected_worker_calls_need_authority_even_without_origin(monkeypatch):
    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "1")
    path = "/api/v1/decision/dispatch/consume"
    user = replace(MANAGER, role=UserRole.AGRONOMIST)
    assert _client(user).post(path).status_code == 403
    assert (
        _client(MANAGER).post(path, headers={"Origin": "https://client.invalid"}).status_code == 422
    )


@pytest.mark.parametrize("workflow,independent", [("authorization", False), ("execution", True)])
def test_specialist_queue_hides_actor_identity_and_refuses_older_projection(
    monkeypatch, workflow, independent
):
    payload = {
        "workflow": workflow,
        "authoritative": True,
        "persisted": True,
        "tenant_id": str(MANAGER.tenant_id),
        "count": 1,
        "items": [{"field_id": "f", "reviewed_by": "ACTOR", "requested_by": "another-user"}],
    }

    async def fake(**kwargs):
        assert kwargs["workflow"] == workflow and kwargs["tenant_id"] == str(MANAGER.tenant_id)
        return payload

    monkeypatch.setattr(decision_review, "ds_list_review_queue", fake)
    path = "/api/v1/decisions/review-queue?workflow=" + workflow
    client = _client(MANAGER)
    response = client.get(path)
    assert response.status_code == 200, response.text
    assert response.json()["items"] == [{"field_id": "f", "independent": independent}]
    payload.pop("workflow")
    assert client.get(path).status_code == 503
