"""Governed soil products must belong to the requested tenant and field."""

import asyncio
from datetime import UTC, datetime

import httpx
import pytest
from api import soil_hydraulic_client as client
from api.irrigation_recommendation_policy import recommend_irrigation

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("kind", ["drainage-assessment", "hydraulic-profile"])
@pytest.mark.parametrize(
    "identity", ["match", "other_field", "other_tenant", "missing_field", "missing_tenant"]
)
def test_governed_product_identity(monkeypatch, kind, identity):
    tenant, field = "tenant-a", "pivot-north"
    payload = {
        "tenant_id": tenant,
        "field_id": field,
        "product_id": "dap_1",
        "profile_id": "hp_1",
        "generated_at": "2026-11-01T00:00:00Z",
        "waterlogging_risk": 0.8,
        "drainage_need": "combined",
    }
    if identity == "other_field":
        payload["field_id"] = "pivot-south"
    elif identity == "other_tenant":
        payload["tenant_id"] = "tenant-b"
    elif identity == "missing_field":
        del payload["field_id"]
    elif identity == "missing_tenant":
        del payload["tenant_id"]

    def reply(request):
        assert request.url.path == f"/v1/fields/{field}/soil/{kind}"
        assert request.headers["X-Tenant-Id"] == tenant
        assert request.headers["X-Agent-Token"] == "synthetic-test-token"
        return httpx.Response(200, json=payload)

    original = httpx.AsyncClient
    monkeypatch.setattr(client, "_soil_token", lambda: "synthetic-test-token")
    monkeypatch.setattr(
        client.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(reply), **kw),
    )
    if kind == "hydraulic-profile":
        result = asyncio.run(client.get_soil_hydraulic_profile(tenant_id=tenant, field_id=field))
        assert result == (payload if identity == "match" else None)
    else:
        result = asyncio.run(client.get_field_waterlogging(tenant, field))
        recommendation = recommend_irrigation(
            et0_mm=6.0,
            crop="wheat",
            stage="mid",
            rain_recent_mm=0.0,
            forecast_rain_mm=0.0,
            depletion_mm=60.0,
            taw_mm=100.0,
            raw_fraction=0.5,
            policy="water_saving",
            waterlogging=result,
            force_net_only=False,
            now=datetime(2026, 11, 8, 12, 0, tzinfo=UTC),
        )
        if identity == "match":
            assert result["assessment_id"] == "dap_1"
            assert recommendation["waterlogging_hold"] is True
        else:
            assert result is None
            assert recommendation["waterlogging_hold"] is False
            assert "drainage_unknown" in recommendation["limitations"]
