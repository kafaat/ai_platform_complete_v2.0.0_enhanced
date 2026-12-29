"""Scoped calibration reads must not reveal full-model release or history."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sahool-platform"))


@pytest.mark.parametrize("mode", ["other_tenant", "farm_only", "owner"])
def test_e05_history_must_be_scoped_before_disclosure(monkeypatch, mode):
    from api import decision_service_client as client
    from api.routers import decision_review as router
    from core.canonical_schemas import UserRole, UserSchema

    tenant = str(uuid4())
    role = UserRole.MANAGER if mode == "farm_only" else UserRole.OWNER
    user = UserSchema("test", tenant, role, "test")
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "1")
    data = dict(
        tenant_id=str(uuid4()) if mode == "other_tenant" else tenant,
        read_only=True,
        persisted=True,
        authoritative=True,
        model_id="model",
        feature_set_id=None,
        items=[],
        count=0,
        dataset_fingerprint="a" * 64,
        owner_release={"owner_reference": "sample"},
        model_history=[{}],
    )
    monkeypatch.setattr(client, "get_calibration_dataset", AsyncMock(return_value=data))
    monkeypatch.setattr(router.farm_scope, "visible_rows", AsyncMock(return_value=[]))
    read = router.read_calibration_dataset_boundary("model", user=user)
    if mode == "other_tenant":
        with pytest.raises(HTTPException) as refused:
            asyncio.run(read)
        assert refused.value.status_code == 503
        return
    result = asyncio.run(read)
    if mode == "farm_only":
        assert not {"model_history", "owner_release"} & result.keys()
        with pytest.raises(HTTPException) as refused:
            asyncio.run(
                router.register_model_activation_request_boundary(
                    router.ModelActivationRequest(
                        promotion_decision_id="p",
                        target_environment="staging",
                        idempotency_key="k",
                    ),
                    user=user,
                )
            )
        assert refused.value.status_code == 403
    else:
        assert result["owner_release"] == data["owner_release"]
