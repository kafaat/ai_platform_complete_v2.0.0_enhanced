"""Cross-consumer integration: real SQL + HTTP, isolated from external imagery and forecasts."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_field_measurement_events_live_pg import (
    command,
    review,
    scenario,
    send,
    submission,
    workspace,
)

pytestmark = pytest.mark.integration


async def _weather_writer(db, sql, *args):
    # Use the fixture owner only to model the scheduler. Restore the disposable
    # restricted role before any HTTP call, with all changes under outer rollback.
    role = await db.fetchval("SELECT current_user")
    assert role.startswith("live_") and role[5:].isalnum()
    await db.execute("RESET ROLE")
    await db.execute(sql, *args)
    await db.execute("SELECT set_config('role',$1,true)", role)
    assert await db.fetchval("SELECT current_user") == role


async def _sensor_data(db, tenant, field, now):
    device = str(uuid4())
    await db.execute(
        """INSERT INTO iot_devices (device_id,tenant_id,name,type,field_id,created_at)
           VALUES ($1,$2::uuid,'station','weather_station',$3,CURRENT_DATE-3)""",
        device,
        tenant,
        field,
    )
    await db.execute(
        """INSERT INTO weather_observations
              (station_id,tenant_id,field_id,source,obs_date,tmin_c,tmax_c,rainfall_mm,solar_rad_mj)
           VALUES ($1,$2::uuid,$3,'station_daily_v1',$4,12,28,NULL,14.5)""",
        device,
        tenant,
        field,
        now.date() - timedelta(days=1),
    )
    for source, rain in (("station_daily_v1", 0), ("station", 65)):
        station_id = str(uuid4())
        await db.execute(
            """INSERT INTO iot_devices (device_id,tenant_id,name,type,field_id,created_at)
               VALUES ($1,$2::uuid,'gauge','weather_station',$3,CURRENT_DATE-3)""",
            station_id,
            tenant,
            field,
        )
        await db.execute(
            """INSERT INTO weather_observations (station_id,tenant_id,field_id,source,obs_date,rainfall_mm)
               VALUES ($1,$2::uuid,$3,$4,$5,$6)""",
            station_id,
            tenant,
            field,
            source,
            now.date() - timedelta(days=1),
            rain,
        )
    # A unique cell inside this rolled-back fixture. Never overwrite an existing cache row.
    lat = 14 + int(uuid4().hex[:6], 16) % 999 / 1000
    lon = 40 + int(uuid4().hex[:6], 16) % 999 / 1000
    cell = f"{round(lat, 3)},{round(lon, 3)}"
    await db.execute("UPDATE fields SET lat=$1,lon=$2 WHERE field_id=$3", lat, lon, field)
    await db.execute(
        """INSERT INTO weather_automation_locations (location_key,field_id,lat,lon)
           VALUES ($1,$2,$3,$4)""",
        cell,
        field,
        lat,
        lon,
    )
    payload = {
        "humidity_pct": 84,
        "wind_speed_ms": 0,
        "cloud_cover_pct": 23,
        "quality_status": "validated",
        "source": "weather-service",
        "canonical_state_id": "wx-6",
        "observed_at": (now - timedelta(minutes=5)).isoformat(),
        "location_basis": "rounded_cell_v1",
    }
    await _weather_writer(
        db,
        """INSERT INTO weather_automation_cache (location_key,data_json,fetched_at) VALUES ($1,$2::jsonb,statement_timestamp())""",
        cell,
        json.dumps(payload),
    )
    for prop, value, unit in (
        ("soil_moisture", "0.27", "m3/m3"),
        ("soil_temperature", "22", "degC"),
    ):
        await db.execute(
            """INSERT INTO soil_observations
            (observation_id,contract_version,tenant_id,field_id,property,value_json,unit,
             depth_from_cm,depth_to_cm,observed_at,received_at,source_type,source_id,
             calibration_id,quality_status,confidence,idempotency_key,provenance)
            VALUES ($1,'soil-observation.v1',$2::uuid,$3,$4,$5::jsonb,$6,0,30,$7,$7,'sensor',
                    'probe','calibration','accepted',1,$1,'{"observed_at_source":"sensor"}')""",
            str(uuid4()),
            tenant,
            field,
            prop,
            value,
            unit,
            now,
        )
    return cell, payload


def test_real_station_weather_and_soil_readers_manual_override_fallback_and_timeout(monkeypatch):
    if not os.getenv("TEST_DATABASE_ADMIN_URL"):
        pytest.skip("needs a rollback-only weather writer fixture")
    monkeypatch.setenv("TEST_DATABASE_URL", os.environ["TEST_DATABASE_ADMIN_URL"])

    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, _season):
            from api import field_readiness as measurement_sources

            now = datetime.now(UTC)
            cell, payload = await _sensor_data(db, actor.tenant_id, field, now)
            view = await workspace(client, field)
            readings = view["facts"]
            for code, expected in {
                "C2": 84,
                "C3": 0,
                "C4": 14.5,
                "C5": 0,
                "C6": 23,
                "C7": 16,
                "S1": 27,
                "S2": 22,
            }.items():
                assert readings[code]["source"] == ("derived" if code == "C7" else "auto"), (
                    readings[code]
                )
                assert readings[code]["values"]["value"] == pytest.approx(expected)
            assert readings["C1"]["values"] == {"min": 12, "max": 28}
            item = submission(view, "C2", {"value": 66})
            await send(client, item)
            actor.user_id = str(uuid4())
            await send(client, review(await workspace(client, field), item))
            view = await workspace(client, field)
            assert view["facts"]["C2"]["values"] == {"value": 84}
            await send(client, command(view, "C2", "configure", mode="manual"))
            view = await workspace(client, field)
            assert view["facts"]["C2"]["values"] == {"value": 66}
            await send(client, command(view, "C2", "configure", mode="auto"))
            payload["observed_at"] = (now - timedelta(hours=5)).isoformat()
            await _weather_writer(
                db,
                "UPDATE weather_automation_cache SET data_json=$1::jsonb WHERE location_key=$2",
                json.dumps(payload),
                cell,
            )
            data = (await workspace(client, field))["facts"]
            assert data["C2"]["automatic_status"] == "stale"
            assert data["C2"]["source"] == "manual"
            assert data["C3"]["status"] == "stale"
            monkeypatch.setattr(
                measurement_sources, "_weather", AsyncMock(side_effect=TimeoutError)
            )
            data = (await workspace(client, field))["facts"]
            assert data["C2"]["source"] == "manual"
            assert data["C2"]["automatic_status"] == "unavailable"
            assert data["C6"]["status"] == "unavailable"
            assert data["S1"]["source"] == "auto"
            assert data["C5"]["values"] == {"value": 0}

    asyncio.run(run())


def test_approved_humidity_reaches_both_posts_engines_and_advisor_without_client_or_raw_proof(
    monkeypatch,
):
    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, season):
            from api import platform_runtime
            from api import recommendations_hub as recommendation_context_loader
            from api.routers import field_ai_context, recommendations
            from fastapi import FastAPI
            from httpx import ASGITransport, AsyncClient

            async def partial_weather(ctx, *_):
                ctx.temp_c, ctx.rain_mm_3d = 22, 24
                return False, frozenset({"humidity_pct", "forecast_rain_mm"})

            monkeypatch.setattr(recommendation_context_loader, "load_weather", partial_weather)
            monkeypatch.setattr(
                field_ai_context, "_owner_reads", AsyncMock(return_value=({}, {}, {}, {}))
            )
            monkeypatch.setattr(
                field_ai_context, "read_reclamation_context", AsyncMock(return_value=None)
            )
            app = FastAPI()
            app.include_router(recommendations.router)
            app.include_router(field_ai_context.router)
            app.dependency_overrides[platform_runtime.get_current_user] = lambda: actor
            path = f"/api/v1/fields/{field}"
            item = submission(await workspace(client, field), "C2", {"value": 91})
            await send(client, item)
            before = await client.get(path + "/recommendations")
            assert before.status_code == 200, before.text
            previous = before.json()["field_facts"]
            assert "C2" in previous["missing"]
            actor.user_id = str(uuid4())
            await send(client, review(await workspace(client, field), item))
            response = await client.get(path + "/recommendations")
            assert response.status_code == 200, response.text
            listing = response.json()
            results = {e["id"]: e for e in listing["engine_results"]}
            assert results["disease"]["status"] == "ready", results
            assert results["irrigation"]["status"] in {"missing_data", "unavailable"}
            assert listing["requires_review"]
            facts = listing["field_facts"]
            assert facts["facts_id"] != previous["facts_id"]
            assert facts["observed"]["C2"]["values"] == {"value": 91}
            assert "C2" not in facts["missing"]
            assert {"S3", "S4", "I3", "L3"} <= set(facts["blocking"])
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as other:
                pack = await other.get(path + "/ai-context-pack")
                assert pack.status_code == 200, pack.text
                assert pack.json()["active_season"]["season_id"] == season
                assert pack.json()["field_facts"] == facts
                for suffix in ("", "/for-field"):
                    body = {
                        "field_id": field,
                        "crop": "wheat",
                        "current_indicators": {"humidity_pct": 1},
                    }
                    if not suffix:
                        body.update(
                            tenant_id=actor.tenant_id,
                            validation={"quality_grade": "HIGH", "available_count": 62},
                        )
                    receipt = await other.post("/api/v1/recommendations" + suffix, json=body)
                    assert receipt.status_code == 200, receipt.text
                    data = receipt.json()
                    assert data["evidence_status"]["field_facts"] == facts
                    assert not data["evidence_status"]["unsupported"]
                    assert (
                        data["persisted"] and data["recommendation"]["quality_grade"] == "BLOCKED"
                    )
                    provenance = await db.fetchval(
                        "SELECT provenance FROM recommendations WHERE rec_id=$1", data["rec_id"]
                    )
                    if isinstance(provenance, str):
                        provenance = json.loads(provenance)
                    assert provenance["input_snapshot"]["humidity_pct"] == 91
                    assert provenance["facts_id"] == facts["facts_id"]
                    assert (
                        provenance["input_snapshot"]["canonical_agronomic_context"]["field_facts"]
                        == facts
                    )
                    assert item["evidence_ref"] not in receipt.text
                assert item["evidence_ref"] not in pack.text
            await send(
                client, command(await workspace(client, field), "C2", "configure", mode="disabled")
            )
            changed = (await client.get(path + "/recommendations")).json()
            assert changed["field_facts"]["withheld"]["C2"] == "disabled"
            assert changed["field_facts"]["facts_id"] != facts["facts_id"]
            states = {e["id"]: e["status"] for e in changed["engine_results"]}
            assert states["disease"] != "ready" and states["yield"] == "ready"

    asyncio.run(run())


def test_chat_uses_the_platform_pack_and_records_the_exact_fact_receipt_in_postgres(monkeypatch):
    """Join the two ASGI services. Substitute auth fixtures and external providers only."""

    async def run():
        async with scenario(monkeypatch) as (client, db, actor, field, season):
            import httpx
            from api import canonical_soil_state, canonical_spectral_state, weather_service_client
            from api.routers import field_ai_context
            from api.routers import internal_service as service
            from fastapi import FastAPI

            from services.ai_agronomist import ai_evidence_runtime as runtime
            from services.ai_agronomist import main

            item = submission(await workspace(client, field), "C2", {"value": 87})
            await send(client, item)
            actor.user_id = str(uuid4())
            await send(client, review(await workspace(client, field), item))

            app = FastAPI()
            app.include_router(service.router)
            app.dependency_overrides[service._require_service_token] = lambda: None
            app.dependency_overrides[service._require_field_state_service] = lambda: None
            monkeypatch.setattr(service, "verify_platform_internal_tenant", lambda *_: None)
            monkeypatch.setattr(service, "_internal_actor", lambda *_, **kw: actor)
            monkeypatch.setattr(
                field_ai_context, "_owner_reads", AsyncMock(return_value=({}, {}, {}, {}))
            )
            monkeypatch.setattr(
                field_ai_context, "read_reclamation_context", AsyncMock(return_value=None)
            )
            for module, fn in (
                (canonical_soil_state, "resolve_canonical_soil_state"),
                (canonical_spectral_state, "resolve_canonical_spectral_state"),
                (weather_service_client, "get_canonical_field_weather"),
            ):
                monkeypatch.setattr(module, fn, AsyncMock(return_value=None))

            monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
            monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "fixture-agent")
            monkeypatch.setattr(runtime, "AGENT_TOKEN", "fixture-agent")
            monkeypatch.setattr(
                runtime, "_platform_tenant_headers", lambda *args: {"X-Tenant-Id": actor.tenant_id}
            )
            direct = httpx.AsyncClient
            owner = direct(transport=httpx.ASGITransport(app=app), base_url="http://platform")
            receipts = []
            packs = []

            async def route(request):
                if request.url.path == "/v1/edges":
                    return httpx.Response(200, json={"edges": []})
                if request.url.path == "/v1/search":
                    return httpx.Response(200, json={"annotations": []})
                assert request.url.path in {
                    f"/internal/fields/{field}/state",
                    "/internal/events/ai-advice",
                }
                response = await owner.request(
                    request.method,
                    request.url.raw_path.decode(),
                    headers=request.headers,
                    content=request.content,
                )
                assert response.status_code == 200, response.text
                if request.method == "GET":
                    packs.append(response.json()["ai_context_pack"]["field_facts"])
                else:
                    receipts.append(response.json())
                return httpx.Response(200, json=response.json())

            monkeypatch.setattr(
                httpx,
                "AsyncClient",
                lambda **kwargs: direct(transport=httpx.MockTransport(route), **kwargs),
            )
            async with (
                owner,
                direct(
                    transport=httpx.ASGITransport(app=main.app), base_url="http://advisor"
                ) as advisor,
            ):
                response = await advisor.post(
                    "/v1/chat",
                    headers={"X-Tenant-Id": actor.tenant_id},
                    json={"field_id": field, "question": "ما الرطوبة النسبية C2؟"},
                )
                assert response.status_code == 200, response.text
                answer = response.json()
                assert len(packs) == 1 and packs[0]["season_id"] == season
                digest = packs[0]["facts_id"]
                visible = answer["annotations"]["canonical_field_state"]["ai_context_pack"][
                    "field_facts"
                ]
                assert (
                    visible["facts_id"] == digest and "الرطوبة النسبية 87 %" in answer["answer_ar"]
                )
                assert answer["advisory"]["requires_human_review"]
                assert "gap:missing_measurement_L3" in answer["advisory"]["evidence_missing"]
                assert len(receipts) == 1 and receipts[0]["persisted"] and receipts[0]["receipt_id"]
                payload = await db.fetchval(
                    """SELECT payload FROM events WHERE tenant_id=$1::uuid AND entity_id=$2
                                        AND event_id::text=$3 AND event_type='ai.suggestion.generated'""",
                    actor.tenant_id,
                    field,
                    receipts[0]["receipt_id"],
                )
                payload = json.loads(payload) if isinstance(payload, str) else payload
                assert payload["evidence_ids"] == answer["evidence_ids"]
                assert f"field-memory:{field}:facts:{digest}" in payload["evidence_ids"]
                from api.platform_runtime import tenant_connection

                from shared.ai.advice_audit_receipt import FIELD_CHANGED, AdviceReceiptRefused

                args = {
                    "tenant_id": actor.tenant_id,
                    "field_id": field,
                    "receipt_id": receipts[0]["receipt_id"],
                }
                async with tenant_connection(actor) as conn:
                    # A stamp attests to the persisted answer. It is not a dispatch permit.
                    stamp = await service.verify_advice_receipt(conn, **args)
                    assert stamp["event_id"] == args["receipt_id"]
                    with pytest.raises(AdviceReceiptRefused, match="field_mismatch"):
                        await service.verify_advice_receipt(
                            conn, **{**args, "field_id": str(uuid4())}
                        )
                    await conn.execute(
                        "UPDATE seasons SET cultivar='changed' WHERE season_id=$1", season
                    )
                    with pytest.raises(AdviceReceiptRefused, match=FIELD_CHANGED):
                        await service.verify_advice_receipt(conn, **args)
                assert item["evidence_ref"] not in response.text

    asyncio.run(run())
