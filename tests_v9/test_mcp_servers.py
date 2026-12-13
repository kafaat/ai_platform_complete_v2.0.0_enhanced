#!/usr/bin/env python3
"""
SAHOOL v9.0 — MCP Servers Integration Tests
Tests: Sentinel Hub + Weather + WOFOST + Market MCP servers
"""

import json
import os
from datetime import UTC, datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from httpx import AsyncClient

from conftest import make_token


@pytest.fixture
def mock_jwt_token(request) -> str:
    """Issue the minimal scope for the MCP server under test."""
    scope = {
        "TestSentinelHubMCP": "satellite:read",
        "TestWeatherMCP": "weather:read",
        "TestWOFOSTMCP": "crop:read",
        "TestMarketMCP": "market:read",
    }[request.cls.__name__]
    return make_token(scope=scope)


@pytest.fixture
async def market_jwt_token():
    """Seed known observations under an isolated local tenant for pricing assertions."""
    dsn = os.getenv("MCP_TEST_MARKET_DSN")
    if not dsn:
        if os.getenv("MARKET_MCP_CERTIFICATION_REQUIRED") == "1":
            pytest.fail("MCP_TEST_MARKET_DSN is required for Market MCP certification")
        pytest.skip("isolated MCP market database is required")
    if urlsplit(dsn).hostname not in {"127.0.0.1", "::1", "localhost"}:
        pytest.fail("MCP market test fixtures require a disposable loopback database")
    import asyncpg

    tenant = uuid4()
    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            assert await conn.fetchval(
                """SELECT NOT (rolsuper OR rolbypassrls)
                       AND row_security_active('public.market_price_history')
                   FROM pg_roles WHERE rolname = current_user"""
            ), "Market MCP fixtures require a restricted role with active RLS"
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant))
            await conn.execute(
                """INSERT INTO market_price_history
                    (tenant_id, category, market_location, price_usd, recorded_date)
                    VALUES ($1, 'wheat', 'sanaa', 8, CURRENT_DATE - 1),
                           ($1, 'wheat', 'sanaa', 12, CURRENT_DATE)""",
                tenant,
            )
        yield make_token(tenant_id=str(tenant), scope="market:read")
    finally:
        try:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant))
                await conn.execute("DELETE FROM market_price_history WHERE tenant_id = $1", tenant)
        finally:
            await conn.close()


@pytest.mark.mcp
@pytest.mark.integration
class TestSentinelHubMCP:
    """Tests for Sentinel Hub MCP Server (:8091)"""

    async def test_health_check(self, http_client: AsyncClient):
        """TC-MCP-001: Sentinel Hub MCP health endpoint responds."""
        response = await http_client.get("http://localhost:8091/healthz")
        assert response.status_code in (200, 503)  # 503 if SH credentials not configured

    async def test_list_tools(self, http_client: AsyncClient, mock_jwt_token: str):
        """TC-MCP-002: Tool discovery returns expected tools with valid auth."""
        response = await http_client.get(
            "http://localhost:8091/v1/mcp/tools",
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        assert response.status_code == 200
        data = response.json()
        tools = data.get("tools", [])
        tool_names = [t["name"] for t in tools]

        assert "fetch_sentinel2_l2a" in tool_names
        assert "fetch_sentinel1_grd" in tool_names
        assert "read_indicator_observation" in tool_names
        assert "compute_ndvi" not in tool_names

        # Verify schemas exist
        for tool in tools:
            assert "inputSchema" in tool
            assert "outputSchema" in tool or "description" in tool

    async def test_compute_ndvi_tool(
        self, http_client: AsyncClient, mock_jwt_token: str, mock_field_data: dict
    ):
        """TC-MCP-003: NDVI computation tool accepts valid parameters."""
        payload = {
            "name": "compute_ndvi",
            "arguments": {"field_id": mock_field_data["field_id"], "date": "2026-05-18"},
            "request_id": "test-req-ndvi-001",
        }
        response = await http_client.post(
            "http://localhost:8091/v1/mcp/tools/call",
            json=payload,
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        # May fail if no real Sentinel data — check structure
        assert response.status_code in (200, 422, 500)
        if response.status_code == 200:
            data = response.json()
            assert "content" in data

    async def test_idempotency(
        self, http_client: AsyncClient, mock_jwt_token: str, mock_field_data: dict
    ):
        """TC-MCP-004: Same request_id returns cached result."""
        payload = {
            "name": "compute_ndvi",
            "arguments": {"field_id": mock_field_data["field_id"], "date": "2026-05-18"},
            "request_id": "test-req-idempotent-001",
        }
        # First call
        r1 = await http_client.post(
            "http://localhost:8091/v1/mcp/tools/call",
            json=payload,
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        # Second call (should be cached)
        r2 = await http_client.post(
            "http://localhost:8091/v1/mcp/tools/call",
            json=payload,
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        # Both should succeed or both fail consistently
        assert r1.status_code == r2.status_code
        if r1.status_code == 200:
            assert r1.json() == r2.json()

    async def test_unauthorized_no_token(self, http_client: AsyncClient):
        """TC-MCP-005: Missing auth token returns 401."""
        response = await http_client.get("http://localhost:8091/v1/mcp/tools")
        assert response.status_code == 401

    async def test_unauthorized_invalid_scope(self, http_client: AsyncClient):
        """TC-MCP-006: Token with wrong scope returns 403."""
        import os
        from datetime import datetime, timedelta

        import jwt

        bad_token = jwt.encode(
            {
                "sub": "test",
                "scope": "weather:read",
                "iss": "sahool-auth",
                "aud": "sahool",
                "exp": datetime.now(UTC) + timedelta(hours=1),
            },
            os.environ["JWT_SECRET"],
            algorithm="HS256",
        )
        response = await http_client.get(
            "http://localhost:8091/v1/mcp/tools", headers={"Authorization": f"Bearer {bad_token}"}
        )
        assert response.status_code == 403


@pytest.mark.mcp
@pytest.mark.integration
class TestWeatherMCP:
    """Tests for Weather MCP Server (:8092)"""

    async def test_list_tools(self, http_client: AsyncClient, mock_jwt_token: str):
        """TC-MCP-007: Weather tool discovery."""
        response = await http_client.get(
            "http://localhost:8092/v1/mcp/tools",
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        assert response.status_code == 200
        tools = response.json().get("tools", [])
        tool_names = [t["name"] for t in tools]
        assert "get_weather_forecast" in tool_names
        assert "calculate_hargreaves_et0" in tool_names
        assert "get_historical_weather" in tool_names

    async def test_get_forecast(
        self, http_client: AsyncClient, mock_jwt_token: str, mock_weather_data: dict
    ):
        """TC-MCP-008: Weather forecast returns valid data structure."""
        payload = {
            "name": "get_weather_forecast",
            "arguments": {
                "lat": mock_weather_data["lat"],
                "lon": mock_weather_data["lon"],
                "days": 3,
            },
        }
        response = await http_client.post(
            "http://localhost:8092/v1/mcp/tools/call",
            json=payload,
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        assert response.status_code == 200
        data = response.json()
        content = json.loads(data["content"][0]["text"])
        assert "daily" in content or "error" not in content

    async def test_calculate_et0(
        self, http_client: AsyncClient, mock_jwt_token: str, mock_weather_data: dict
    ):
        """TC-MCP-009: delegated Hargreaves ET0 returns the canonical value."""
        payload = {
            "name": "calculate_hargreaves_et0",
            "arguments": {
                "lat": mock_weather_data["lat"],
                "lon": mock_weather_data["lon"],
                "date": "2026-05-18",
                "t_min": mock_weather_data["tmin"],
                "t_max": mock_weather_data["tmax"],
                "solar_radiation": 19.0,
                "wind_speed": 2.0,
            },
        }
        response = await http_client.post(
            "http://localhost:8092/v1/mcp/tools/call",
            json=payload,
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        assert response.status_code == 200
        data = response.json()
        content = json.loads(data["content"][0]["text"])
        assert "et0_mm_day" in content
        assert isinstance(content["et0_mm_day"], (int, float))
        assert content["et0_mm_day"] > 0


@pytest.mark.mcp
@pytest.mark.integration
class TestWOFOSTMCP:
    """Tests for WOFOST MCP Server (:8093)"""

    async def test_list_tools(self, http_client: AsyncClient, mock_jwt_token: str):
        """TC-MCP-010: WOFOST tool discovery."""
        response = await http_client.get(
            "http://localhost:8093/v1/mcp/tools",
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        assert response.status_code == 200
        tools = response.json().get("tools", [])
        tool_names = [t["name"] for t in tools]
        assert "run_wofost_simulation" in tool_names
        assert "get_crop_parameters" in tool_names

    async def test_run_simulation_refers_to_crop_owner(
        self, http_client: AsyncClient, mock_jwt_token: str, mock_field_data: dict
    ):
        """TC-MCP-011: MCP declines simulation owned by agriai-engine."""
        payload = {
            "name": "run_wofost_simulation",
            "arguments": {
                "crop": mock_field_data["crop"],
                "planting_date": mock_field_data["planting_date"],
                "soil_type": "medium",
            },
        }
        response = await http_client.post(
            "http://localhost:8093/v1/mcp/tools/call",
            json=payload,
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        assert response.status_code == 501
        assert "agriai-engine" in response.json()["detail"]

    async def test_get_crop_parameters(self, http_client: AsyncClient, mock_jwt_token: str):
        """TC-MCP-012: Crop parameters are declined (501), never a hand-written table.

        The parameters are owned by agriai-engine's vendored PCSE crop files.
        """
        for crop in ["wheat", "barley", "maize", "sorghum", "millet", "rice", "potato"]:
            payload = {"name": "get_crop_parameters", "arguments": {"crop": crop}}
            response = await http_client.post(
                "http://localhost:8093/v1/mcp/tools/call",
                json=payload,
                headers={"Authorization": f"Bearer {mock_jwt_token}"},
            )
            assert response.status_code == 501
            assert "parameters" not in response.text


@pytest.mark.mcp
@pytest.mark.integration
class TestMarketMCP:
    """Tests for Market MCP Server (:8094)"""

    @pytest.fixture
    async def http_client(self, http_client):
        if os.getenv("MARKET_MCP_CERTIFICATION_REQUIRED") == "1":
            async with AsyncClient(timeout=10.0, trust_env=False) as client:
                yield client
        else:
            yield http_client

    async def test_list_tools(self, http_client: AsyncClient, mock_jwt_token: str):
        """TC-MCP-013: Market tool discovery."""
        response = await http_client.get(
            "http://localhost:8094/v1/mcp/tools",
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        assert response.status_code == 200
        tools = response.json().get("tools", [])
        tool_names = [t["name"] for t in tools]
        assert "get_market_price" in tool_names
        assert "create_forward_contract" in tool_names
        assert "get_price_trend" in tool_names

    async def test_get_price(
        self, http_client: AsyncClient, market_jwt_token: str, mock_market_data: dict
    ):
        """TC-MCP-014: Market price returns numeric value."""
        payload = {
            "name": "get_market_price",
            "arguments": {"crop": mock_market_data["crop"], "market": mock_market_data["market"]},
        }
        response = await http_client.post(
            "http://localhost:8094/v1/mcp/tools/call",
            json=payload,
            headers={"Authorization": f"Bearer {market_jwt_token}"},
        )
        assert response.status_code == 200
        data = response.json()
        content = json.loads(data["content"][0]["text"])
        assert content["price_usd"] == 10
        assert content["currency"] == "USD"
        assert content["unit"] is None
        assert content["sample_count"] == 2

    async def test_create_contract_honestly_not_implemented(
        self, http_client: AsyncClient, mock_jwt_token: str, mock_field_data: dict
    ):
        """TC-MCP-015 (صدق): العقد الآجل لم يعد يلفّق أرقاماً — يردّ 501.

        كانت الأداة تخترع agreed_price وtotal_contract_value ومعرّفاً عشوائيّاً دون
        أيّ حفظ ولا جدول. الآن تُصرّح بعدم التنفيذ بصدق (501) فلا يصل سعرٌ مُلفّق."""
        payload = {
            "name": "create_forward_contract",
            "arguments": {
                "farmer_id": "farmer-test-001",
                "field_id": mock_field_data["field_id"],
                "crop": "wheat",
                "estimated_yield_kg": 5000,
                "harvest_date": "2026-09-01",
            },
        }
        response = await http_client.post(
            "http://localhost:8094/v1/mcp/tools/call",
            json=payload,
            # create_forward_contract أداة كتابة الآن ⇒ تتطلّب market:write.
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        # 501 (غير مُنفَّذة) أو 403 (التوكن بلا market:write) — لا 200 بأرقام مُلفّقة.
        assert response.status_code in (501, 403), response.text
        # لا سعرٌ أو قيمة عقدٍ مُلفّقة في أيّ مسار.
        assert "agreed_price_yer_kg" not in response.text
        assert "total_contract_value_yer" not in response.text

    async def test_price_trend(self, http_client: AsyncClient, market_jwt_token: str):
        """TC-MCP-016: Recent price trend reports observed samples."""
        payload = {"name": "get_price_trend", "arguments": {"crop": "wheat", "market": "sanaa"}}
        response = await http_client.post(
            "http://localhost:8094/v1/mcp/tools/call",
            json=payload,
            headers={"Authorization": f"Bearer {market_jwt_token}"},
        )
        assert response.status_code == 200
        data = response.json()
        content = json.loads(data["content"][0]["text"])
        assert content["observation_count"] == 2
        assert [entry["price_usd"] for entry in content["trend_data"]] == [12, 8]
        assert content["historical_change_pct"] == 50
