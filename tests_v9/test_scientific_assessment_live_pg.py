"""Signed archive → weather-service ET0 → stored day → platform GET/POSTs."""

import asyncio
import json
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
from test_weather_station_archive_live_pg import archive, station_scenario  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.security]


async def _register(db, actor, field):
    station = str(uuid4())
    await db.execute(
        """INSERT INTO iot_devices(device_id,tenant_id,field_id,type,name,created_at)
           VALUES($1,$2::uuid,$3,'weather_station','weather',clock_timestamp()-interval '5 days')""",
        station,
        actor.tenant_id,
        field,
    )
    return station


async def _listing(client, field):
    response = await client.get(f"/api/v1/fields/{field}/recommendations")
    assert response.status_code == 200, response.text
    body = response.json()
    assessment = body["scientific_assessment"]
    assert assessment["facts_id"] == body["field_facts"]["facts_id"]
    assert assessment["decision_authority"] == "none" and not assessment["calibrated"]
    assert body["requires_review"]
    assert {"S3", "S4", "I3"} <= set(body["field_facts"]["blocking"])
    return body, {a["engine"]: a for a in assessment["analyses"]}


def _values(analysis):
    return {o["key"]: o["value"] for o in analysis["outputs"]}


def _offline(monkeypatch):
    from api import recommendations_hub as recommendation_context_loader

    monkeypatch.setattr(
        recommendation_context_loader,
        "load_weather",
        AsyncMock(
            return_value=(
                False,
                frozenset({"temp_c", "humidity_pct", "forecast_rain_mm", "rain_mm_3d"}),
            )
        ),
    )


def test_reviewed_station_and_manual_meter_through_real_routes(monkeypatch, archive):
    async def run():
        importer, bind, sign = archive
        async with station_scenario(monkeypatch) as (client, db, actor, field, _):
            from api import platform_runtime
            from api.routers import recommendations
            from fastapi import FastAPI
            from httpx import ASGITransport, AsyncClient

            _offline(monkeypatch)
            station = await _register(db, actor, field)
            report = {
                **bind(actor.tenant_id, field, station),
                "schema": "station_daily_pm_v1",
                "tmin_c": 12.3,
                "tmax_c": 21.5,
                "solar_rad_mj_m2": 16.13,
                "rh_mean_pct": 70.56,
                "wind_2m_ms": 2.078,
                "calibration_id": "reviewed-C4",
            }
            receipt = await importer.import_station_archive(db, *sign(report))
            assert receipt["status"] == "created" and receipt["pm_status"] == "available"
            assert (await importer.import_station_archive(db, *sign(report)))[
                "status"
            ] == "duplicate"
            with pytest.raises(importer.ArchiveRejected, match="conflict"):
                await importer.import_station_archive(db, *sign({**report, "wind_2m_ms": 2.01}))

            item = submission(await workspace(client, field), "I1", {"value": 130})
            await send(client, item)
            actor.user_id = str(uuid4())
            await send(client, review(await workspace(client, field), item))
            body, analyses = await _listing(client, field)
            assert _values(analyses["irrigation_depth"]) == {"gross_depth_mm": 6.5}
            # The archived day feeds C1 and C4. No row claims a station reference while no
            # calibrated device can be bound to a channel (ADR-0065).
            assert not ({"station_et0", "crop_etc"} & set(analyses))
            assert {"C1", "C4"} <= set(body["field_facts"]["observed"])
            science = body["scientific_assessment"]
            assert "reviewed-C4" not in json.dumps(science) and station not in json.dumps(science)
            assert not ({"C2", "C3"} & set(body["field_facts"]["observed"]))
            assert not body["weather_available"]
            app = FastAPI()
            app.include_router(recommendations.router)
            app.dependency_overrides[platform_runtime.get_current_user] = lambda: actor
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as other:
                for suffix in ("", "/for-field"):
                    data = {
                        "field_id": field,
                        "crop": "wheat",
                        "current_indicators": {"humidity_pct": 3},
                    }
                    if not suffix:
                        data["tenant_id"] = actor.tenant_id
                    response = await other.post("/api/v1/recommendations" + suffix, json=data)
                    assert response.status_code == 200, response.text
                    result = response.json()
                    assert result["evidence_status"]["scientific_assessment"] == science
                    assert result["requires_review"]
                    assert result["recommendation"]["quality_grade"] == "BLOCKED"
            await send(
                client, command(await workspace(client, field), "C2", "configure", mode="disabled")
            )
            _, suppressed = await _listing(client, field)
            assert suppressed["irrigation_depth"] == analyses["irrigation_depth"]
            assert not await db.fetchval(
                "SELECT EXISTS(SELECT 1 FROM water_ledger WHERE field_id=$1)", field
            )

    asyncio.run(run())


def test_an_incomplete_station_day_keeps_the_channels_it_reports(monkeypatch, archive):
    async def run():
        importer, bind, sign = archive
        async with station_scenario(monkeypatch) as (client, db, actor, field, _):
            _offline(monkeypatch)
            station = await _register(db, actor, field)
            report = {
                **bind(actor.tenant_id, field, station),
                "schema": "station_daily_pm_v1",
                "tmin_c": 10,
                "tmax_c": 24,
                "solar_rad_mj_m2": 17.0,
                "rh_mean_pct": 56,
                "rainfall_mm": 0,
                "calibration_id": "CAL-445",
            }
            receipt = await importer.import_station_archive(db, *sign(report))
            assert receipt["pm_status"] == "missing"
            data, _ = await _listing(client, field)
            assert data["field_facts"]["observed"]["C5"]["values"]["value"] == 0
            assert data["field_facts"]["observed"]["C4"]["values"]["value"] == 17

    asyncio.run(run())


def test_meter_and_harvest_reviews_preserve_other_engines_when_station_offline(monkeypatch):
    async def run():
        async with scenario(monkeypatch) as (client, _, actor, field, _season):
            _offline(monkeypatch)
            view = await workspace(client, field)
            pressure = submission(view, "I2", {"value": 2})
            await send(client, pressure)
            sample = submission(await workspace(client, field), "G2", {"wet_kg": 4, "dry_kg": 3})
            await send(client, sample)
            actor.user_id = str(uuid4())
            await send(client, review(await workspace(client, field), pressure))
            before, analyses = await _listing(client, field)
            assert _values(analyses["pressure_head"])["pressure_head_m"] == 20.394
            assert "sample_balance" not in analyses
            await send(client, review(await workspace(client, field), sample))
            after, rows = await _listing(client, field)
            assert before["field_facts"]["facts_id"] != after["field_facts"]["facts_id"]
            assert _values(rows["sample_balance"])["dry_pct"] == 75
            assert analyses["pressure_head"] == rows["pressure_head"]

    asyncio.run(run())
