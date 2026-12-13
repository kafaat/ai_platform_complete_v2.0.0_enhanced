"""The P4 action route consumes the owner's canonical layers, not caller assertions."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import main
import pytest
import soil_store
from fastapi import FastAPI
from fastapi.testclient import TestClient
from routers.p4_workflow import router

from shared.contracts.soil.profile import SoilProfileSnapshot

pytestmark = pytest.mark.unit
TENANT = "synthetic-tenant-a"
FIELD = "synthetic-pivot-a"
TOKEN = "synthetic-token"


@pytest.fixture
def owner_client(monkeypatch):
    monkeypatch.setattr(main, "AGENT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "_pool", object())
    monkeypatch.setattr(main, "_require_field_tenant", AsyncMock(return_value=TENANT))
    read = AsyncMock()
    monkeypatch.setattr(soil_store, "get_current_snapshot", read)
    app = FastAPI()
    app.include_router(router)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        token = main._REQ_TENANT.set(TENANT)
        try:
            return await call_next(request)
        finally:
            main._REQ_TENANT.reset(token)

    with TestClient(app, headers={"X-Agent-Token": TOKEN}) as client:
        yield client, read


def snapshot():
    now = datetime.now(UTC) - timedelta(minutes=5)
    props = {
        key: dict(
            value=1,
            evidence_class="measured",
            selected_source="laboratory",
            confidence=0.9,
            observed_at=now,
        )
        for key in (
            "ph",
            "ec",
            "organic_matter",
            "nitrogen",
            "phosphorus",
            "potassium",
            "field_capacity",
            "wilting_point",
            "infiltration",
            "esp",
            "cec",
        )
    }
    return SoilProfileSnapshot(
        profile_id="synthetic-profile",
        profile_hash="a" * 64,
        tenant_id=TENANT,
        field_id=FIELD,
        effective_at=now,
        data_available_at=now,
        status="verified",
        evidence_level="lab_verified",
        completeness_score=1,
        quality_gate={"passed": True},
        selection_policy_version="synthetic",
        layers=[
            {"depth_from_cm": 0, "depth_to_cm": 30, "properties": props},
            {"depth_from_cm": 30, "depth_to_cm": 60, "properties": props},
        ],
    ).model_dump(mode="json")


def call(owner_client, action, payload, owner):
    client, read = owner_client
    read.reset_mock()
    read.return_value = owner
    return client.post(f"/v1/fields/{FIELD}/soil/actions/{action}/evaluate", json=payload)


def test_canonical_owner_drives_fertilizer(owner_client):
    result = call(owner_client, "fertilizer_rate", {}, snapshot())
    assert result.status_code == 200 and result.json()["allowed"] is True
    owner_client[1].assert_awaited_once_with(main._pool, tenant_id=TENANT, field_id=FIELD)


@pytest.mark.parametrize("case", ["missing", "foreign", "field", "forged", "unknown"])
def test_owner_scope_and_action(owner_client, case):
    owner = snapshot()
    payload = {}
    action = "fertilizer_rate"
    expected = 503
    if case == "missing":
        owner = None
        expected = 404
    elif case == "foreign":
        owner["tenant_id"] = "synthetic-tenant-b"
    elif case == "field":
        owner["field_id"] = "synthetic-pivot-b"
    elif case == "forged":
        payload["soil_profile"] = {**owner, "profile_hash": "b" * 64}
        expected = 409
    else:
        action = "unknown-action"
        expected = 422
    assert call(owner_client, action, payload, owner).status_code == expected


@pytest.mark.parametrize("case", ["gap", "proxy", "no_time", "stale", "future", "no_value"])
def test_insufficient_evidence_blocks_irrigation(owner_client, case):
    owner = snapshot()
    prop = owner["layers"][1]["properties"]["field_capacity"]
    if case == "gap":
        owner["layers"][1]["depth_from_cm"] = 40
    elif case == "proxy":
        prop["evidence_class"] = "proxy"
    elif case == "no_time":
        prop["observed_at"] = None
    elif case == "stale":
        prop["observed_at"] = (datetime.now(UTC) - timedelta(days=400)).isoformat()
    elif case == "future":
        prop["observed_at"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    else:
        prop["value"] = None
    result = call(owner_client, "irrigation_guidance", {}, owner)
    assert result.status_code == 200 and result.json()["allowed"] is False
    assert (
        "field_capacity" in result.json()["missing_properties"] + result.json()["stale_properties"]
    )


def test_water_and_drainage_claims_cannot_grant_authority(owner_client):
    owner = snapshot()
    result = call(owner_client, "gypsum_rate", {"water_profile_approved": True}, owner)
    assert result.status_code == 200 and result.json()["allowed"] is False
    assert "approved_water_profile_required" in result.json()["reasons"]
    result = call(
        owner_client,
        "reclamation_execution",
        {"water_profile_approved": True, "drainage_verified": True},
        owner,
    )
    assert result.status_code == 200 and result.json()["allowed"] is False
    assert "drainage_verification_required" in result.json()["reasons"]


def test_fresh_contiguous_layers_enable_irrigation_guidance(owner_client):
    owner = snapshot()
    result = call(owner_client, "irrigation_guidance", {"soil_profile": owner}, owner)
    assert result.status_code == 200 and result.json()["allowed"] is True


def test_invalid_owner_snapshot_fails_closed(owner_client):
    owner = snapshot()
    owner["layers"] = []
    assert call(owner_client, "sampling_plan", {}, owner).status_code == 503
