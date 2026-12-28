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
from datetime import UTC, datetime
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


def test_many_newer_notices_do_not_push_out_an_older_critical_alert(monkeypatch):
    """The priority queue kept the newest twenty and ordered those by severity; the dashboard
    counted the fifty it listed."""
    asyncpg = pytest.importorskip("asyncpg")
    if not ADMIN or not APP:
        if os.getenv("FRESHNESS_CERTIFICATION_REQUIRED"):
            pytest.fail("this step certifies the live database, and its DSNs are missing")
        pytest.skip("declared skip (not a pass): no live PostgreSQL admin and app DSNs")

    from api import platform_runtime
    from api.routers import field_ai_context, field_priority_queue, indicators, nl_gis
    from core.canonical_schemas import UserRole, UserSchema

    tenant, name = str(uuid.uuid4()), f"asq_{uuid.uuid4().hex[:10]}"
    user = UserSchema(user_id="7", tenant_id=tenant, role=UserRole.OWNER, name_ar="u")

    async def scenario():
        admin = await asyncpg.connect(ADMIN)
        pool = await asyncpg.create_pool(APP, min_size=1, max_size=3)
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        try:
            async with admin.transaction():
                await admin.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                await admin.execute(
                    "INSERT INTO farms (farm_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
                    name,
                    tenant,
                )
                await admin.execute(
                    "INSERT INTO fields (field_id, name, tenant_id, farm_id)"
                    " VALUES ($1, $1, $2::uuid, $1)",
                    name,
                    tenant,
                )

            async def packed():
                async with platform_runtime.tenant_connection(user) as conn:
                    answers = [
                        await read(conn, name, tenant)
                        for read in (
                            field_ai_context._optional_alerts,
                            field_ai_context._optional_drawings,
                            field_ai_context._optional_recommendations,
                        )
                    ]
                assert [warning for _, warning in answers] == [None] * 3
                shown = [len(a.get("items", a.get("features"))) for a, _ in answers]
                return [
                    (a["total"], a["omitted_by_budget"] + n)
                    for (a, _), n in zip(answers, shown, strict=True)
                ]

            async def open_alerts():
                board = await indicators.indicators_dashboard(user)
                return next(k["value"] for k in board["kpis"] if k["id"] == "open_alerts")

            # A field with nothing recorded has none of each: that is an answer, not a failure.
            assert (await packed(), await open_alerts()) == ([(0, 0)] * 3, 0)
            await admin.execute(
                "INSERT INTO alerts (alert_id, tenant_id, field_id, alert_type, severity,"
                " title_ar, message_ar, status) VALUES ($1 || 'one', $2::uuid, $1, 'other',"
                " 'info', 't', 'm', 'active')",
                name,
                tenant,
            )
            assert (await packed(), await open_alerts()) == ([(1, 1), (0, 0), (0, 0)], 1)
            await admin.execute("DELETE FROM alerts WHERE tenant_id = $1::uuid", tenant)
            async with admin.transaction():
                await admin.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                await admin.execute(
                    "INSERT INTO alerts (alert_id, tenant_id, field_id, alert_type, severity,"
                    " title_ar, message_ar, status, created_at)"
                    " SELECT $1 || n, $2::uuid, $1, 'other',"
                    " CASE n WHEN 0 THEN 'critical' WHEN 1 THEN 'warning' ELSE 'info' END, 't',"
                    " 'm', 'active', now() - interval '9 days' + n * interval '1 minute'"
                    " FROM generate_series(0, 119) n",
                    name,
                    tenant,
                )
                await admin.execute(
                    "INSERT INTO alerts (alert_id, tenant_id, field_id, alert_type, severity,"
                    " title_ar, message_ar, status) VALUES ($1 || 'done', $2::uuid, $1, 'other',"
                    " 'critical', 't', 'm', 'resolved')",
                    name,
                    tenant,
                )
                await admin.execute(
                    "INSERT INTO drawing_features (feature_id, tenant_id, field_id, kind, geometry)"
                    " SELECT $1 || n, $2::uuid, $1, 'note', '{}' FROM generate_series(1, 203) n",
                    name,
                    tenant,
                )
                await admin.execute(
                    "INSERT INTO recommendations (rec_id, tenant_id, field_id, crop, issued_at)"
                    " SELECT $1 || n, $2::uuid, $1, 'wheat', now() FROM generate_series(1, 57) n",
                    name,
                    tenant,
                )
            # More of each than one read takes: the pack says how many there are, and what it left.
            assert await packed() == [(121, 121), (203, 203), (57, 57)]
            top = [f"{name}0", f"{name}1", f"{name}119"]
            queue = await field_priority_queue.field_priority_queue(name, 20, user)
            assert [i["id"] for i in queue["items"]][:2] == top[:2], queue["items"][:3]
            queue = await field_priority_queue.farm_priority_queue(name, 30, user)
            assert [i["id"] for i in queue["items"]][:2] == top[:2]
            board = await indicators.indicators_dashboard(user)
            assert [a["alert_id"] for a in board["alerts"]][:3] == top
            kpi = next(k for k in board["kpis"] if k["id"] == "open_alerts")
            assert (kpi["value"], len(board["alerts"])) == (120, 50)
            async with platform_runtime.tenant_connection(user) as conn:
                pack, warning = await field_ai_context._optional_alerts(conn, name, tenant)
                asked = await nl_gis._dispatch_alert_filter(conn, {})
            assert warning is None and [a["alert_id"] for a in pack["items"]][:3] == top
            assert [i["severity"] for i in asked["items"]][:3] == ["critical", "warning", "info"]
            # Fifty old warnings are what is read; the notice they push out still says how fresh
            # the list is, by its creation and by its last edit alike.
            old, now = "now() - interval '300 days'", "now()"
            for created, updated in ((now, old), (old, now)):
                async with admin.transaction():  # a trigger dates every other edit today
                    await admin.execute("SET LOCAL session_replication_role = 'replica'")
                    await admin.execute(
                        f"UPDATE alerts SET severity = 'warning', created_at = {old},"
                        f" updated_at = {old} WHERE tenant_id = $1::uuid AND alert_id <> $2",
                        tenant,
                        top[2],
                    )
                    await admin.execute(
                        f"UPDATE alerts SET created_at = {created}, updated_at = {updated}"
                        " WHERE alert_id = $1",
                        top[2],
                    )
                async with platform_runtime.tenant_connection(user) as conn:
                    pack, _ = await field_ai_context._optional_alerts(conn, name, tenant)
                assert top[2] not in [a["alert_id"] for a in pack["items"]]
                assert pack["freshness_score"] == 1.0, (created, updated)
            # Alerts of one moment keep one order: the same fifty are shown at every read.
            async with admin.transaction():
                await admin.execute("SET LOCAL session_replication_role = 'replica'")
                await admin.execute(
                    "UPDATE alerts SET severity = 'warning', created_at = $2"
                    " WHERE tenant_id = $1::uuid",
                    tenant,
                    datetime(2026, 12, 1, tzinfo=UTC),
                )
            board = await indicators.indicators_dashboard(user)
            same = sorted(f"{name}{n}" for n in range(120))
            assert [a["alert_id"] for a in board["alerts"]] == same[:50]
            # A low task ranks beside a notice, a medium one beside a warning.
            ranks = field_priority_queue._SEVERITY_RANK
            assert ranks["critical"] < ranks["high"] < ranks["warning"] == ranks["medium"]
            assert ranks["medium"] < ranks["low"] == ranks["info"]
        finally:
            await pool.close()
            await admin.execute("SET session_replication_role = 'replica'")  # append-only table
            for table in ("recommendations", "drawing_features", "alerts", "fields", "farms"):
                await admin.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", tenant)
            await admin.close()

    asyncio.run(scenario())
