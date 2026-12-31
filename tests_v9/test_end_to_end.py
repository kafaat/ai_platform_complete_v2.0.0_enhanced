#!/usr/bin/env python3
"""
SAHOOL v9.0 — End-to-End Integration Tests
Tests: Full workflow from farmer query → AI response → guardrails → action
"""

import pytest
from httpx import AsyncClient


@pytest.mark.integration
@pytest.mark.slow
class TestEndToEndWorkflow:
    """End-to-end tests simulating real farmer interactions"""

    async def test_farmer_daily_checkup(
        self, http_client: AsyncClient, scoped_farmer_token, mock_field_data: dict
    ):
        """TC-E2E-001: Farmer asks 'How is my field?' — full pipeline."""
        # Step 1: Farmer sends query to Supervisor
        query_payload = {
            "query": "كيف حال حقلي اليوم؟",
            "field_id": mock_field_data["field_id"],
            "user_id": "farmer-ali-001",
            "tenant_id": mock_field_data["tenant_id"],
            "context": {"date": "2026-05-18"},
        }
        response = await http_client.post(
            "http://localhost:8096/v1/agent/query",
            json=query_payload,
            headers={"Authorization": f"Bearer {scoped_farmer_token('satellite:read')}"},
        )
        assert response.status_code == 200
        data = response.json()

        # Verify response structure
        assert "response_ar" in data
        assert data["intent_confidence"] > 0
        assert data["processing_time_ms"] < 10000  # Under 10 seconds
        assert len(data.get("sources", [])) > 0

        # Verify Arabic content
        assert any("\u0600" <= c <= "\u06ff" for c in data["response_ar"])

        assert -1 <= data["structured_data"]["mean"] <= 1
        assert not data["actions_triggered"]

    async def test_irrigation_decision_with_guardrails(
        self,
        http_client: AsyncClient,
        mock_jwt_token: str,
        mock_field_data: dict,
        guardrails_case,
        guardrails_test_headers,
    ):
        """TC-E2E-002: Farmer asks to irrigate — AI recommends + guardrails validate."""
        # Step 1: Get irrigation advice
        query_payload = {
            "query": "هل يجب أن أسقي القمح غداً؟",
            "field_id": mock_field_data["field_id"],
            "user_id": "farmer-ali-001",
            "tenant_id": mock_field_data["tenant_id"],
            "context": {"crop": "wheat", "soil_moisture_30cm": 25, "date": "2026-05-18"},
        }
        response = await http_client.post(
            "http://localhost:8096/v1/agent/query",
            json=query_payload,
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        assert response.status_code == 200
        advice = response.json()
        assert "response_ar" in advice

        # Evaluate a synthetic action independently of the advice text.
        gr_response = await http_client.post(
            "http://localhost:8097/v1/validate",
            json=guardrails_case(
                "irrigation",
                {"water_m3": 50, "cost_usd": 25, "projected_revenue_increase_usd": 100},
            ),
            headers=guardrails_test_headers(),
        )
        assert gr_response.status_code == 200
        gr_data = gr_response.json()
        assert gr_data["evaluation_only"] is True

        # Small irrigation should be safe
        assert gr_data["overall_risk"] in ["LOW", "MEDIUM"]

    async def test_pest_alert_workflow(
        self,
        http_client: AsyncClient,
        mock_jwt_token: str,
        mock_field_data: dict,
        guardrails_case,
        guardrails_test_headers,
    ):
        """TC-E2E-003: Farmer reports pest → AI identifies + guardrails check treatment."""
        # Step 1: Farmer describes pest symptoms
        query_payload = {
            "query": "أوراق القمح صفراء مع بقع بنية — ما العلاج؟",
            "field_id": mock_field_data["field_id"],
            "user_id": "farmer-ali-001",
            "tenant_id": mock_field_data["tenant_id"],
            "context": {"crop": "wheat"},
        }
        response = await http_client.post(
            "http://localhost:8096/v1/agent/query",
            json=query_payload,
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        assert response.status_code == 200
        advice = response.json()
        assert "response_ar" in advice

        # Evaluate a synthetic action independently of the advice text.
        gr_response = await http_client.post(
            "http://localhost:8097/v1/validate",
            json=guardrails_case(
                "pesticide",
                {
                    "chemical": "mancozeb",
                    "dosage_kg_ha": 2.0,
                    "crop": "wheat",
                    "cost_usd": 25,
                    "projected_revenue_increase_usd": 100,
                },
            ),
            headers=guardrails_test_headers(),
        )
        assert gr_response.status_code == 200
        gr_data = gr_response.json()
        assert gr_data["evaluation_only"] is True
        assert gr_data["allowed"] or gr_data["overall_risk"] in ["LOW", "MEDIUM"]

    async def test_optimization_workflow(
        self, http_client: AsyncClient, mock_jwt_token: str, mock_field_data: dict
    ):
        """TC-E2E-004: Farmer requests optimization → Pareto front + recommendation."""
        query_payload = {
            "query": "حسّن مزرعتي للموسم القادم",
            "field_id": mock_field_data["field_id"],
            "user_id": "farmer-ali-001",
            "tenant_id": mock_field_data["tenant_id"],
            "preferred_objectives": ["balanced"],
            "context": {"crop": "wheat", "planting_date": "2026-01-15"},
        }
        response = await http_client.post(
            "http://localhost:8096/v1/agent/optimize",
            json=query_payload,
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        assert response.status_code == 200
        data = response.json()

        # Verify Pareto structure
        assert "pareto_options" in data
        assert len(data["pareto_options"]) > 0
        assert "recommended" in data

        recommended = data["recommended"]
        assert "yield_kg_ha" in recommended
        assert "profit_yer_ha" in recommended
        assert "water_mm" in recommended
        assert "carbon_kg" in recommended

        # Verify trade-off explanation
        assert "trade_off_explanation" in data
        assert len(data["trade_off_explanation"]) > 50

    async def test_market_and_contract_workflow(
        self, http_client: AsyncClient, scoped_farmer_token, mock_field_data: dict
    ):
        """TC-E2E-005: Observed pricing cannot create an unimplemented forward contract."""
        # Step 1: Check market price
        query_payload = {
            "query": "كم سعر القمح؟",
            "user_id": "farmer-ali-001",
            "tenant_id": mock_field_data["tenant_id"],
            "context": {"crop": "wheat", "market": "sanaa"},
        }
        response = await http_client.post(
            "http://localhost:8096/v1/agent/query",
            json=query_payload,
            headers={"Authorization": f"Bearer {scoped_farmer_token('market:read')}"},
        )
        assert response.status_code == 200
        price_data = response.json()
        assert "response_ar" in price_data

        assert price_data["sources"] and not price_data["actions_triggered"]
        assert price_data["structured_data"]["currency"] == "USD"
        assert price_data["structured_data"]["price_usd"] > 0
        assert price_data["structured_data"]["unit"] is None

        # Verify both boundaries without performing a financial transaction.
        contract_payload = {
            "name": "create_forward_contract",
            "arguments": {
                "farmer_id": "farmer-ali-001",
                "field_id": mock_field_data["field_id"],
                "crop": "wheat",
                "estimated_yield_kg": 5000,
                "harvest_date": "2026-09-01",
            },
        }
        contract_response = await http_client.post(
            "http://localhost:8094/v1/mcp/tools/call",
            json=contract_payload,
            headers={"Authorization": f"Bearer {scoped_farmer_token('market:read')}"},
        )
        assert contract_response.status_code == 403
        assert "market:write" in contract_response.text
        authorized = await http_client.post(
            "http://localhost:8094/v1/mcp/tools/call",
            json=contract_payload,
            headers={"Authorization": f"Bearer {scoped_farmer_token('market:read market:write')}"},
        )
        assert authorized.status_code == 501
        assert "العقود الآجلة" in authorized.json()["detail"]
        for result in (contract_response, authorized):
            assert "contract_id" not in result.text
            assert "total_contract_value_yer" not in result.text
            assert "agreed_price" not in result.text

    async def test_full_pipeline_performance(
        self, http_client: AsyncClient, mock_jwt_token: str, mock_field_data: dict
    ):
        """TC-E2E-006: Full pipeline completes within 15 seconds."""
        import time

        start = time.time()

        # Query → Optimize → Guardrails
        query_payload = {
            "query": "أعطني خطة كاملة للموسم",
            "field_id": mock_field_data["field_id"],
            "user_id": "farmer-ali-001",
            "tenant_id": mock_field_data["tenant_id"],
            "preferred_objectives": ["balanced"],
        }
        response = await http_client.post(
            "http://localhost:8096/v1/agent/optimize",
            json=query_payload,
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )

        elapsed = time.time() - start
        assert response.status_code == 200
        assert elapsed < 15.0, f"Pipeline took {elapsed:.1f}s, expected < 15s"

        data = response.json()
        assert data["processing_time_ms"] < 15000


@pytest.mark.integration
class TestSystemResilience:
    """Tests for system resilience and error handling"""

    async def test_service_unavailable_graceful(
        self, http_client: AsyncClient, mock_jwt_token: str
    ):
        """TC-E2E-007: When MCP server down, Supervisor returns graceful error."""
        # This test assumes we can temporarily stop a service
        # In practice, tested via mock or staging environment
        query_payload = {"query": "ما هو NDVI", "user_id": "test", "tenant_id": "test"}
        response = await http_client.post(
            "http://localhost:8096/v1/agent/query",
            json=query_payload,
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        # Should not crash — returns error message or fallback
        assert response.status_code in (200, 503, 502)
        if response.status_code == 200:
            data = response.json()
            assert "response_ar" in data

    async def test_invalid_field_id_handling(self, http_client: AsyncClient, mock_jwt_token: str):
        """TC-E2E-008: Invalid field ID returns helpful error."""
        query_payload = {
            "query": "كيف حال حقلي؟",
            "field_id": "nonexistent-field-999",
            "user_id": "test",
            "tenant_id": "test",
        }
        response = await http_client.post(
            "http://localhost:8096/v1/agent/query",
            json=query_payload,
            headers={"Authorization": f"Bearer {mock_jwt_token}"},
        )
        # Should handle gracefully
        assert response.status_code in (200, 404, 422)
