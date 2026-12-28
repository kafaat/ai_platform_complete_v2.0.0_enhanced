"""A warning that is still open does not hold back the critical alert that follows it.

Both writers of a field's alerts, as the restricted role on the real schema: the rules that read the
forecast, and the weather route. The second had never stored an alert: the table refused its types.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.integration

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

ADMIN = (os.getenv("TEST_DATABASE_ADMIN_URL") or "").strip()
APP = (os.getenv("TEST_DATABASE_URL") or "").strip()


async def _refused(call):
    try:
        await call
    except HTTPException as exc:
        return exc.status_code
    return None


def test_a_frost_that_turns_critical_is_told_again(monkeypatch):
    asyncpg = pytest.importorskip("asyncpg")
    if not ADMIN or not APP:
        if os.getenv("FRESHNESS_CERTIFICATION_REQUIRED"):
            pytest.fail("this step certifies the live database, and its DSNs are missing")
        pytest.skip("declared skip (not a pass): no live PostgreSQL admin and app DSNs")

    from api import platform_runtime, weather_service_client
    from api.routers import fields, weather
    from core.canonical_schemas import UserRole, UserSchema

    tenant, field_id = str(uuid.uuid4()), f"asr_{uuid.uuid4().hex[:10]}"
    user = UserSchema(user_id="7", tenant_id=tenant, role=UserRole.OWNER, name_ar="u")
    sky = {"tmin": 1.5, "now": 1.0}
    daily = dict.fromkeys(
        ("temp_max_c", "precipitation_mm", "et0_mm", "sunshine_hours", "wind_max_ms")
    )
    absent = ("wind_speed_ms", "wind_direction_deg", "wind_direction_source", "wind_gusts_ms")
    absent += ("precipitation_mm", "cloud_cover_pct", "weather_code", "is_day", "timestamp")

    async def current(lat, lon):
        return weather_service_client.CurrentReading(
            temperature_c=12.0, humidity_pct=40.0, **dict.fromkeys(absent)
        )

    async def forecast(lat, lon, days):
        reading = weather_service_client.DailyReading
        return [reading(date=None, temp_min_c=sky["tmin"], weather_code=None, **daily)]

    async def no_history(lat, lon, fallback):
        return fallback

    async def plan(**_asked):
        return {}

    async def sample(*_asked):
        return {"temperature_2m_c": sky["now"], "relative_humidity_2m_pct": 40}, "live", 0, None

    monkeypatch.setattr(weather_service_client, "current_reading", current)
    monkeypatch.setattr(weather_service_client, "forecast_readings", forecast)
    monkeypatch.setattr(platform_runtime, "_historical_rain_3d_mm", no_history)
    monkeypatch.setattr(weather, "weather_operation_plan", plan)
    monkeypatch.setattr(weather, "_get_weather_sample_cached", sample)
    ask = weather.WeatherAlertsNotifyRequest(field_id=field_id, lat=15.0, lon=44.0)

    async def scenario():
        admin = await asyncpg.connect(ADMIN)
        pool = await asyncpg.create_pool(APP, min_size=1, max_size=3)
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)

        async def stored():
            rows = await admin.fetch(
                "SELECT severity, status FROM alerts WHERE field_id = $1"
                " AND alert_type = 'frost_risk' ORDER BY created_at",
                field_id,
            )
            return [tuple(r) for r in rows]

        async def evaluated():
            return [
                a.severity
                for a in (await fields.evaluate_field_alerts_endpoint(field_id, user)).created
            ]

        async def notified():
            made = (await weather.weather_alerts_notify(ask, user))["alerts"]
            return [a["severity"] for a in made if a["alert_type"] == "frost_risk"]

        said = []
        try:
            async with admin.transaction():
                await admin.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                await admin.execute(
                    "INSERT INTO fields (field_id, name, tenant_id, lat, lon)"
                    " VALUES ($1, $1, $2::uuid, 15.0, 44.0)",
                    field_id,
                    tenant,
                )
            for tmin in (1.5, 1.5, -3.0, -3.0, 1.5):
                sky["tmin"] = tmin
                said.append(await evaluated())
            rules = await stored()
            await admin.execute("DELETE FROM alerts WHERE field_id = $1", field_id)
            # A field of someone else, and one that is not there: the same answer, nothing stored.
            stranger = UserSchema(
                user_id="8", tenant_id=str(uuid.uuid4()), role=UserRole.OWNER, name_ar="s"
            )
            nowhere = ask.model_copy(update={"field_id": f"none_{field_id}"})
            refusals = [
                await _refused(weather.weather_alerts_notify(ask, stranger)),
                await _refused(weather.weather_alerts_notify(nowhere, user)),
            ]
            assert refusals == [404, 404] and await stored() == []
            # Several at once tell it once.
            sky["now"] = 1.0
            said.append(sorted(sum(await asyncio.gather(*(notified() for _ in range(3))), [])))
            for now in (-3.0, -3.0):
                sky["now"] = now
                said.append(await notified())
            route = await stored()
            # One is asked while another is still writing the same alert: it waits, then says nothing.
            sky["now"] = 1.0
            await admin.execute("DELETE FROM alerts WHERE field_id = $1", field_id)
            async with pool.acquire() as writer, writer.transaction():
                await writer.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                assert await platform_runtime._active_alerts(writer, tenant, field_id) == []
                asked = asyncio.create_task(notified())
                await writer.execute(
                    "INSERT INTO alerts (alert_id, tenant_id, field_id, alert_type, severity,"
                    " title_ar, message_ar, status) SELECT $1, $2::uuid, $3, 'frost_risk',"
                    " 'critical', 't', 'm', 'active'",
                    f"alr_{uuid.uuid4().hex[:12]}",
                    tenant,
                    field_id,
                )
                done, _ = await asyncio.wait({asked}, timeout=1.0)
                assert not done, "the lock of the field was not waited for"
            waited = await asked
            # What a person has acknowledged is no longer active: it is told when it is seen again.
            await admin.execute(
                "UPDATE alerts SET status = 'acknowledged' WHERE field_id = $1", field_id
            )
            again = await notified()
            assert (waited, again) == ([], ["warning"])
            events = await admin.fetch(
                "SELECT payload FROM events WHERE tenant_id = $1::uuid"
                " AND event_type = 'alert.created' AND payload->>'alert_type' = 'frost_risk'"
                " ORDER BY occurred_at",
                tenant,
            )
            told = [json.loads(e["payload"])["severity"] for e in events]
            return said, rules, route, told
        finally:
            await pool.close()
            for table in ("alerts", "fields"):
                await admin.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", tenant)
            await admin.close()

    said, rules, route, told = asyncio.run(scenario())
    both = [("warning", "active"), ("critical", "active")]
    assert said == [["warning"], [], ["critical"], [], [], ["warning"], ["critical"], []]
    assert rules == route == both  # the first is not lost, nor told twice
    assert told == [*["warning", "critical"] * 2, "warning"]
