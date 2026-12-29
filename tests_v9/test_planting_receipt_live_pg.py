"""Arabic planting chat through the advisor and platform ASGI routes and a real PostgreSQL.

Only the canonical soil context and reference lookup are fixtures. Generation is off.
"""

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from tests_v9 import test_decision_advice_receipt_live_pg as live
from tests_v9.test_advisor_shows_measurements import owner_state, reading, rehash, soil

# Import the certification suite first so that a missing driver fails a required run.
pytestmark = [pytest.mark.integration, *live.pytestmark]
httpx = live.httpx


def test_planting_receipts(monkeypatch):
    async def probe():
        from api.persisted_canonical_repositories import field_material_digest

        from services.ai_agronomist import ai_evidence_runtime as runtime
        from services.ai_agronomist import main as advisor

        async with live._world(monkeypatch) as w:
            real_client = httpx.AsyncClient
            platform = httpx.ASGITransport(app=w.main.app)
            active = await live._Field(w).season(
                sowing_date=(datetime.now(UTC).date() - timedelta(days=20)).isoformat()
            )
            original = await field_material_digest(w.admin, tenant_id=w.a, field_id=w.field)
            stamp = (datetime.now(UTC) - timedelta(minutes=45)).isoformat()
            measured = 3.0
            failed = False

            class Upstreams(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request):
                    path = request.url.path
                    if path == live.ADVICE_PATH and failed:
                        return httpx.Response(503, json={}, request=request)
                    if path.startswith("/internal/fields/") and "canonical" in request.url.params:
                        surface = reading(measured, "dS/m", at=stamp)
                        current = owner_state(soil=soil((0, 30, {"ec": surface})))
                        current.update(field_id=w.field, season_id=active, as_of_time=stamp)
                        current.pop("ai_context_pack")
                        return httpx.Response(
                            200,
                            json={
                                "projection_mode": "read_only",
                                "field_material_digest": original,
                                "canonical_field_state": rehash(current),
                                "ai_context_pack": live._context_pack(w),
                            },
                            request=request,
                        )
                    if path.startswith("/internal/"):
                        return await platform.handle_async_request(request)
                    assert path in ("/v1/search", "/v1/edges"), path
                    return httpx.Response(
                        200, json={"annotations": [], "edges": []}, request=request
                    )

            monkeypatch.setattr(runtime, "AGENT_TOKEN", live.TOKEN)
            monkeypatch.setenv("SAHOOL_ADVISOR_ENGINE_PROPOSALS", "0")
            monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
            runtime.TENANT_POLICY.set_policy(
                w.a,
                {
                    "ai_generation_allowed": False,
                    "allowed_capabilities": [
                        "can_read_field_data",
                        "can_send_recommendations",
                    ],
                },
            )
            question = "ماذا أزرع؟"
            async with real_client(
                transport=httpx.ASGITransport(app=advisor.app),
                base_url="http://advisor",
            ) as client:
                monkeypatch.setattr(
                    httpx,
                    "AsyncClient",
                    lambda **kw: real_client(**{**kw, "transport": Upstreams()}),
                )

                async def chat():
                    r = await client.post(
                        "/v1/chat",
                        headers={"X-Tenant-Id": w.a, "X-User-Id": "farmer-1"},
                        json={"field_id": w.field, "question": question},
                    )
                    assert r.status_code == 200, r.status_code
                    return r.json()

                ids = []
                for ec in (3.0, 3.0, 4.8):
                    measured = ec
                    result = await chat()
                    audit = result["audit_event"]
                    assert audit["persisted"] is True, audit.get("status")
                    text = result["answer_ar"]
                    assert "اختيار المحصول" in text and "الشعير" in text and "القمح" in text, text
                    assert ("يتجاوز" in text) == (ec > 4.5)
                    assert result["advisory"]["requires_human_review"]
                    assert not result.get("pending_approvals")
                    assert not result.get("generation_surfaced")
                    receipt = audit["receipt_id"]
                    ids.append(receipt)
                    assert audit["deduplicated"] is (len(ids) == 2)
                    rows = await w.admin.fetch(
                        "SELECT payload::text FROM events WHERE event_id=$1::uuid "
                        "AND tenant_id=$2::uuid AND entity_id=$3 AND event_type='ai.suggestion.generated'",
                        receipt,
                        w.a,
                        w.field,
                    )
                    assert len(rows) == 1
                    payload = json.loads(rows[0][0])
                    assert payload["question"] == question
                    assert payload["answer_digest"] == hashlib.sha256(text.encode()).hexdigest()
                    assert payload["evidence_ids"] == result["evidence_ids"]
                    print(
                        f"PASS ECe={ec} dS/m digest and evidence match persisted event, deduplicated={audit['deduplicated']}"
                    )
                assert ids[0] == ids[1] != ids[2]
                assert await w.events(question) == 2
                for tenant, field in [(w.a, w.field2), (w.b, w.field_b)]:
                    code, body, stored = await w.record(
                        {"advice_receipt_id": ids[2]}, tenant=tenant, field=field
                    )
                    assert code == 422 and stored is None, (code, body)
                print(
                    "PASS another field and another tenant rejected with HTTP 422, no decision stored"
                )
                failed = True
                response = await chat()
                assert response["audit_event"].get("persisted") is not True
                assert "4.8" not in response["answer_ar"] and "يتجاوز" not in response["answer_ar"]
                assert await w.events(question) == 2
                print("PASS simulated owner HTTP 503 withheld the screening values, no new event")

    asyncio.run(probe())
