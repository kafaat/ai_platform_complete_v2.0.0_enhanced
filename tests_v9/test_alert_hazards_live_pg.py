"""Private tenant fixture. Real PostGIS inclusion, field alerts, event trace and reviewed writes."""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))
pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_hazards_and_reviewed_notifications_under_rls(monkeypatch):
    asyncpg = pytest.importorskip("asyncpg")
    admin_dsn, app_dsn = os.getenv("TEST_DATABASE_ADMIN_URL"), os.getenv("TEST_DATABASE_URL")
    if not admin_dsn or not app_dsn:
        pytest.skip("requires a migrated private database and restricted application role")

    from api import platform_runtime
    from api import weather_service_client as wc
    from api.alert_exposure import field_exposure
    from api.field_context import _field_season_context
    from api.routers import fields, weather
    from core.canonical_schemas import UserRole, UserSchema

    tenant = str(uuid.uuid4())
    field = "haz_" + uuid.uuid4().hex[:12]
    user = UserSchema(user_id="8", tenant_id=tenant, role=UserRole.OWNER, name_ar="owner")
    now = datetime.now(UTC)
    weather_days = {"past": 0.0, "next": 0.0}

    def days(n, amount):
        return wc.daily_from_view(
            {
                "days": [
                    {
                        "date": (now.date() + timedelta(days=n + i)).isoformat(),
                        "precipitation_mm": amount if i == 0 else 0.0,
                    }
                    for i in range(3)
                ]
            }
        )

    async def forecast(*args, **kwargs):
        return days(0, weather_days["next"])

    async def historical(*args, **kwargs):
        return days(-3, weather_days["past"])

    async def evaluate():
        return await fields.evaluate_field_alerts_endpoint(field, user)

    def geometry(*, hole=False):
        outer = [[44, 15], [44.01, 15], [44.01, 15.01], [44, 15.01], [44, 15]]
        inner = [
            [44.004, 15.004],
            [44.004, 15.006],
            [44.006, 15.006],
            [44.006, 15.004],
            [44.004, 15.004],
        ]
        return json.dumps({"type": "Polygon", "coordinates": [outer, inner] if hole else [outer]})

    monkeypatch.setattr(wc, "forecast_readings", forecast)
    monkeypatch.setattr(wc, "historical_readings", historical)
    monkeypatch.setattr(
        wc,
        "current_reading",
        AsyncMock(
            return_value=wc.current_from_view(
                {
                    "temperature_c": 24,
                    "humidity_pct": 45,
                    "valid_time": (now - timedelta(hours=8)).isoformat(),
                }
            )
        ),
    )
    admin = await asyncpg.connect(admin_dsn)
    pool = await asyncpg.create_pool(app_dsn, min_size=1, max_size=2)
    monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
    try:
        async with admin.transaction():
            await admin.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            await admin.execute(
                """INSERT INTO fields (field_id, name, tenant_id, lat, lon, geometry)
                   VALUES ($1,$1,$2::uuid,15.005,44.005,$3::jsonb)""",
                field,
                tenant,
                geometry(hole=True),
            )
            await admin.execute(
                """INSERT INTO seasons (season_id,tenant_id,field_id,crops,sowing_date)
                   VALUES ($1,$2::uuid,$1,'["wheat"]',current_date-7)""",
                field,
                tenant,
            )
            await admin.execute(
                """INSERT INTO soil_observations
                   (observation_id, contract_version, tenant_id, field_id, property, value_json, unit,
                   depth_from_cm, depth_to_cm, observed_at, received_at, source_type, source_id,
                   quality_status, confidence, idempotency_key)
                   VALUES ($1,'soil-observation.v1',$2::uuid,$1,'soil_moisture','22','available_pct',
                   0,30,now(),now(),'sensor','probe','accepted',1,$1)""",
                field,
                tenant,
            )
        async with platform_runtime.tenant_connection(user) as conn:
            with pytest.raises(weather.HTTPException) as missing:
                await field_exposure(conn, str(uuid.uuid4()), field)
            assert missing.value.status_code == 404
            lat, lon, crop, _, _ = await _field_season_context(conn, field)
            assert (lat, lon, crop) == (15.005, 44.005, "wheat")
        result = await evaluate()
        assert result.assessment["scope"]["point_covered"] is False
        assert result.assessment["missing_inputs"]["drought_risk"] == ["point_outside_field"]
        assert "drought_risk" in result.not_evaluated
        await admin.execute(
            "UPDATE fields SET geometry=$2::jsonb WHERE field_id=$1", field, geometry()
        )

        async def change_field_during_forecast(*args, **kwargs):
            await admin.execute(
                "UPDATE fields SET geometry=$2::jsonb WHERE field_id=$1", field, geometry(hole=True)
            )
            return await forecast(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(wc, "forecast_readings", change_field_during_forecast)
            with pytest.raises(weather.HTTPException) as conflict:
                await evaluate()
            assert conflict.value.status_code == 409
        assert not await admin.fetchval(
            "SELECT 1 FROM alerts WHERE tenant_id=$1::uuid AND alert_type='drought_risk'", tenant
        )
        await admin.execute(
            "UPDATE fields SET geometry=$2::jsonb WHERE field_id=$1", field, geometry()
        )
        result = await evaluate()
        assert [(a.alert_type, a.severity) for a in result.created] == [("drought_risk", "watch")]
        assert result.assessment["scope"]["season_id"] == field
        assert result.assessment["scope"]["field_area_ha"] > 0
        assert result.assessment["scope"]["affected_area_ha"] is None
        assert result.assessment["freshness"]["weather"]["is_stale"]
        assert result.assessment["freshness"]["soil"]["used"]
        assert not (await evaluate()).created
        for amount, grade in ((20, "watch"), (45, "warning")):
            weather_days.update(past=25.0, next=amount)
            assessed = await evaluate()
            assert [a.severity for a in assessed.created if a.alert_type == "flood_risk"] == [grade]
        escalation = await admin.fetchval(
            """SELECT payload FROM events WHERE tenant_id=$1::uuid AND event_type='alert.created'
                  AND payload->>'alert_type'='flood_risk' AND payload->>'severity'='warning'""",
            tenant,
        )
        data = json.loads(escalation)
        assert data["previous_severity"] == "watch"
        assert (
            data["assessment"]["scope"]["geometry_digest"]
            == result.assessment["scope"]["geometry_digest"]
        )

        sample = {"temperature_2m_c": 41, "relative_humidity_2m_pct": 45}
        monkeypatch.setattr(weather, "weather_operation_plan", AsyncMock(return_value={}))
        monkeypatch.setattr(
            weather,
            "_get_weather_sample_cached",
            AsyncMock(return_value=(sample, "fresh", 0, None)),
        )
        req = weather.WeatherAlertsNotifyRequest(
            field_id=field, lat=15.005, lon=44.005, dry_run=True
        )
        preview = await weather.weather_alerts_notify(req, user)
        req.dry_run = False
        req.expected_preview_digest = preview["preview_digest"]
        sample["relative_humidity_2m_pct"] = 46
        with pytest.raises(weather.HTTPException) as changed:
            await weather.weather_alerts_notify(req, user)
        assert changed.value.status_code == 409
        sample["relative_humidity_2m_pct"] = 45
        receipt = await weather.weather_alerts_notify(req, user)
        assert receipt["reviewed"] and receipt["notified"] == len(preview["would_notify"]) > 0
        assert receipt["preview_digest"] == preview["preview_digest"]
        payloads = await admin.fetch(
            """SELECT payload FROM events WHERE tenant_id=$1::uuid AND event_type='alert.created'
                  AND payload->>'source'='weather_alerts'""",
            tenant,
        )
        assert len(payloads) == receipt["notified"]
        for row in payloads:
            data = json.loads(row["payload"])
            assert data["preview_digest"] == preview["preview_digest"]
            assert data["evidence"] == preview["evidence"]
            assert data["reviewed"] is True
    finally:
        await pool.close()
        async with admin.transaction():
            await admin.execute("SET LOCAL session_replication_role = 'replica'")
            await admin.execute(
                """DELETE FROM event_outbox WHERE event_id IN
                   (SELECT event_id FROM events WHERE tenant_id=$1::uuid)""",
                tenant,
            )
            for relation in ("events", "soil_observations", "alerts", "seasons", "fields"):
                await admin.execute(f"DELETE FROM {relation} WHERE tenant_id=$1::uuid", tenant)
        await admin.close()
