"""PERF-05 — an all-fields alert run reads the tenant policy and the NDVI means once.

Each field used to re-read the same tenant-wide policy row and its own NDVI row. The run now
reads both in one statement each. The reads carry no tenant predicate of their own, so this
runs them as the restricted application role against the real schema: row security alone
must keep another tenant's rows out.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

ADMIN = (os.getenv("TEST_DATABASE_ADMIN_URL") or "").strip()
APP = (os.getenv("TEST_DATABASE_URL") or "").strip()


@pytest.mark.unit
def test_the_run_passes_its_shared_context_to_every_field_and_the_single_field_path_does_not():
    from api import platform_runtime
    from api.routers import automation, fields

    run = inspect.getsource(automation.automation_run_alerts_endpoint)
    assert "run_context = await alert_run_context(conn)" in run
    assert "_evaluate_field_alerts_persist(user, fid, run_context)" in run
    assert "_evaluate_field_alerts_persist(user, field_id)" in inspect.getsource(fields)
    evaluate = inspect.getsource(platform_runtime._evaluate_field_alerts_persist)
    shared, per_field = evaluate.split("else:", 1)[0], evaluate.split("else:", 1)[1]
    assert 'run_context["ndvi"].get(field_id)' in shared and "conn.fetch" not in shared[-200:]
    assert "FROM imagery_automation_fields WHERE field_id = $1" in per_field
    assert "{_CURRENT_NDVI}" in per_field and "last_ndvi_mean" not in per_field.split('"""')[0]


@pytest.mark.integration
def test_the_shared_context_holds_only_the_callers_tenant_under_row_security():
    try:
        import asyncpg
    except ImportError:  # pragma: no cover
        asyncpg = None
    if asyncpg is None or not ADMIN or not APP:
        pytest.skip("declared skip (not a pass): no live PostgreSQL admin and app DSNs")

    from api.evidence_policy import current_ndvi
    from api.platform_runtime import alert_run_context
    from api.routers.field_completeness import _ndvi_present

    mine, other = str(uuid.uuid4()), str(uuid.uuid4())
    tag = uuid.uuid4().hex[:10]
    # (field, tenant, NDVI, days since its image); the limit is the platform's own.
    rows = [
        (f"p5_{tag}_a", mine, 0.61, 14),
        (f"p5_{tag}_b", mine, None, 0),
        (f"p5_{tag}_old", mine, 0.3, 15),
        (f"p5_{tag}_undated", mine, 0.3, None),
        (f"p5_{tag}_tomorrow", mine, 0.4, -1),  # a day of clock difference
        (f"p5_{tag}_ahead", mine, 0.4, -2),
        (f"p5_{tag}_x", other, 0.2, 0),
    ]

    async def as_tenant(conn, tenant):
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)

    async def scenario():
        admin = await asyncpg.connect(ADMIN)
        app = await asyncpg.connect(APP)
        try:
            for field_id, tenant, ndvi, age in rows:
                async with admin.transaction():
                    await as_tenant(admin, tenant)
                    await admin.execute(
                        "INSERT INTO imagery_automation_fields (field_id, tenant_id, bbox_west,"
                        " bbox_south, bbox_east, bbox_north, last_ndvi_mean, last_ndvi_date)"
                        " VALUES ($1, $2::uuid, 44, 15, 44.1, 15.1, $3, CURRENT_DATE - $4::int)",
                        field_id,
                        tenant,
                        ndvi,
                        age,
                    )
            for tenant, value in (
                (mine, {"low_moisture_pct": 20}),
                (other, {"low_moisture_pct": 99}),
            ):
                async with admin.transaction():
                    await as_tenant(admin, tenant)
                    await admin.execute(
                        "INSERT INTO settings (setting_id, tenant_id, scope, key, value)"
                        " VALUES ($1, $2::uuid, 'platform', 'alert_thresholds', $3::jsonb)",
                        f"p5_{tag}_{tenant[:8]}",
                        tenant,
                        json.dumps(value),
                    )
            role = await app.fetchrow(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
            assert not role["rolsuper"] and not role["rolbypassrls"]
            async with app.transaction():
                await as_tenant(app, mine)
                context = await alert_run_context(app)
                # The other two readers of the stored value keep the same limits.
                for field_id, _tenant, ndvi, age in rows[:-1]:
                    assert await _ndvi_present(app, field_id) is (
                        context["ndvi"][field_id] is not None
                    ), field_id
                    taken = None if age is None else date.today() - timedelta(days=age)
                    assert current_ndvi(ndvi, taken) == context["ndvi"][field_id], field_id
                return context
        finally:
            await admin.execute(
                "DELETE FROM imagery_automation_fields WHERE field_id LIKE $1", f"p5_{tag}_%"
            )
            await admin.execute("DELETE FROM settings WHERE setting_id LIKE $1", f"p5_{tag}_%")
            await admin.close()
            await app.close()

    context = asyncio.run(scenario())
    assert context["policy"] == {"low_moisture_pct": 20}
    # An NDVI of another stage of the crop, or of an unknown day, is not the current one.
    assert context["ndvi"] == {
        f"p5_{tag}_a": 0.61,
        f"p5_{tag}_b": None,
        f"p5_{tag}_old": None,
        f"p5_{tag}_undated": None,
        f"p5_{tag}_tomorrow": 0.4,
        f"p5_{tag}_ahead": None,
    }


@pytest.mark.integration
def test_both_alert_routes_name_the_plant_stress_nobody_could_look_at(monkeypatch):
    """Without a recent approved image "no alert" is not "healthy", and the screens read this."""
    try:
        import asyncpg
    except ImportError:  # pragma: no cover
        asyncpg = None
    if asyncpg is None or not ADMIN or not APP:
        pytest.skip("declared skip (not a pass): no live PostgreSQL admin and app DSNs")

    from api import platform_runtime, weather_service_client
    from api.routers import automation, fields
    from core.canonical_schemas import UserRole, UserSchema

    tenant, tag = str(uuid.uuid4()), uuid.uuid4().hex[:10]
    seen, unseen = f"p5_{tag}_seen", f"p5_{tag}_unseen"
    user = UserSchema(user_id="7", tenant_id=tenant, role=UserRole.OWNER, name_ar="u")
    absent = ("wind_speed_ms", "wind_direction_deg", "wind_direction_source", "wind_gusts_ms")
    absent += ("precipitation_mm", "cloud_cover_pct", "weather_code", "is_day", "timestamp")

    async def current(lat, lon):
        return weather_service_client.CurrentReading(
            temperature_c=22.0, humidity_pct=40.0, **dict.fromkeys(absent)
        )

    async def forecast(lat, lon, days):
        return []

    async def no_history(lat, lon, fallback):
        return fallback

    monkeypatch.setattr(weather_service_client, "current_reading", current)
    monkeypatch.setattr(weather_service_client, "forecast_readings", forecast)
    monkeypatch.setattr(platform_runtime, "_historical_rain_3d_mm", no_history)

    async def scenario():
        admin = await asyncpg.connect(ADMIN)
        pool = await asyncpg.create_pool(APP, min_size=1, max_size=3)
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        try:
            async with admin.transaction():
                await admin.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                for field_id, age in ((seen, 3), (unseen, 15)):
                    await admin.execute(
                        "INSERT INTO fields (field_id, name, tenant_id, lat, lon)"
                        " VALUES ($1, $1, $2::uuid, 15.0, 44.0)",
                        field_id,
                        tenant,
                    )
                    await admin.execute(
                        "INSERT INTO seasons (season_id, tenant_id, field_id, crops, sowing_date,"
                        " status) VALUES ($1, $2::uuid, $1, $3::jsonb, CURRENT_DATE - 60, 'active')",
                        field_id,
                        tenant,
                        json.dumps(["wheat"]),
                    )
                    await admin.execute(
                        "INSERT INTO imagery_automation_fields (field_id, tenant_id, bbox_west,"
                        " bbox_south, bbox_east, bbox_north, last_ndvi_mean, last_ndvi_date)"
                        " VALUES ($1, $2::uuid, 44, 15, 44.1, 15.1, 0.65, CURRENT_DATE - $3::int)",
                        field_id,
                        tenant,
                        age,
                    )
            one = {f: await fields.evaluate_field_alerts_endpoint(f, user) for f in (seen, unseen)}
            return one, await automation.automation_run_alerts_endpoint(user)
        finally:
            await pool.close()
            for table in ("imagery_automation_fields", "alerts", "seasons", "fields"):
                await admin.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", tenant)
            await admin.close()

    one, run = asyncio.run(scenario())
    # Neither field has a boundary or a complete weather record.
    missing_risks = ["drought_risk", "flood_risk"]
    assert one[seen].not_evaluated == missing_risks
    assert one[unseen].not_evaluated == ["vegetation_stress", *missing_risks]
    assert one[unseen].assessment["freshness"]["ndvi"]["age_days"] == 15
    assert one[unseen].assessment["freshness"]["ndvi"]["is_stale"] is True
    said = {row["field_id"]: row.get("not_evaluated") for row in run["per_field"]}
    assert said == {seen: missing_risks, unseen: ["vegetation_stress", *missing_risks]}
    assert (run["fields_evaluated"], run["fields_not_fully_evaluated"]) == (2, 2)
