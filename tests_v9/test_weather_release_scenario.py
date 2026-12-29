"""Scenario running exclusively on the temporary cluster created by simulate_release.sh."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from datetime import timedelta
from uuid import uuid4

import asyncpg
import pytest

from shared.actuation_duration import open_duration_refusal


def require(ok, case):
    if not ok:
        raise RuntimeError(f"simulation failed: {case}")


@pytest.mark.unit
def test_irrigation_durations():
    for duration in (None, 0, -1, 1801, float("nan"), True):
        require(open_duration_refusal(duration) is not None, "unsafe irrigation duration")
    require(open_duration_refusal(300) is None, "normal duration")


async def run():
    from api.water_balance import _effective_rain
    from overlay_writer import project

    loader = importlib.util.spec_from_file_location(
        "weather_signals_sim", "services/weather-signal-engine/src/main.py"
    )
    engine = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(engine)

    def pool(user, key):
        return asyncpg.create_pool(
            host="127.0.0.1",
            port=int(os.environ["SIM_PG_PORT"]),
            user=user,
            password=os.environ[key],
            database="sim_data",
            min_size=1,
            max_size=2,
        )

    tenant, other = uuid4(), uuid4()
    async with (
        pool("sim_owner", "POSTGRES_PASSWORD") as admin,
        pool("sahool_app", "APP_DB_PASSWORD") as app,
        pool("sahool_jobs", "JOBS_DB_PASSWORD") as jobs,
    ):
        require((await engine.run_cycle(jobs, app)).state == "no_overlay_data", "empty")
        t = await admin.fetchval("SELECT date_trunc('hour',now())")
        await admin.execute(
            """INSERT INTO fields(field_id,tenant_id,name,lat,lon,geometry)
            VALUES ('demo-field',$1,'Simulation',15.5,44.5,ST_AsGeoJSON(ST_MakeEnvelope(44,15,45,16,4326))::jsonb)""",
            tenant,
        )
        for i in range(3):
            await admin.execute(
                """INSERT INTO weather_grid VALUES ($1,'simulation',0.1,15.3,$2,ST_SetSRID(ST_Point($2,15.3),4326))""",
                f"cell-{i}",
                44.3 + i * 0.5,
            )

        async def seed(lo, hi):
            await admin.execute(
                """INSERT INTO weather_forecasts
             (time,grid_id,forecast_reference_time,source,temperature_2m_c,humidity_percent,
              wind_speed_10m_ms,precipitation_mm,precipitation_probability,et0_mm,delta_t_c)
             SELECT $1::timestamptz + h*interval '1 hour',g.grid_id,$1,'simulation',
               CASE WHEN g.grid_id='cell-2' THEN 55 WHEN h<6 THEN -5 ELSE 12 END,
               40,1,0.5,50,0.1,1 FROM weather_grid g CROSS JOIN generate_series($2::int,$3::int) h""",
                t,
                lo,
                hi,
            )

        await seed(0, 22)
        async with app.acquire() as db:

            async def expect_rejected(who, stamp, reason, field="demo-field"):
                try:
                    await project(db, who, field, "simulation", stamp)
                except ValueError as exc:
                    require(reason in str(exc), reason)
                    return
                raise RuntimeError("invalid forecast was accepted")

            await expect_rejected(tenant, t, "observation")
            await expect_rejected(tenant, t - timedelta(hours=2), "current UTC")
            await expect_rejected(tenant, t + timedelta(hours=1), "current UTC")
            await seed(23, 23)
            await expect_rejected(other, t, "no eligible")
            for expected in ("inserted", "already_recorded"):
                require(
                    await project(db, tenant, "demo-field", "simulation", t) == expected, expected
                )
            async with db.transaction():
                await db.execute("SELECT set_config('app.current_tenant',$1,true)", str(other))
                require(
                    await db.fetchval("SELECT count(*) FROM field_weather_overlay") == 0,
                    "RLS isolation",
                )
        rec = await admin.fetchrow("SELECT * FROM field_weather_overlay")
        require(
            rec["grid_cells_count"] == 2
            and rec["frost_evaluable_hours"] == 24
            and rec["frost_risk_hours"] == 6,
            "cell coverage",
        )
        require(rec["precipitation_sum_mm"] == 12 and rec["et0_sum_mm"] == 2.4, "depth units")
        for _ in range(2):
            result = await engine.run_cycle(jobs, app)
            require(result.failed == 0 and result.signals == 1, "signal engine")
        # Six active emissions one hour and a minute apart must converge to one.
        # Seed five earlier issue IDs before replaying the fresh issue under RLS.
        await admin.execute(
            """INSERT INTO weather_signals
               (tenant_id,field_id,signal_type,confidence_score,time,valid_until,payload,id)
               SELECT tenant_id,field_id,signal_type,confidence_score,
                      time-n*interval '61 minutes',valid_until-n*interval '61 minutes',
                      payload || jsonb_build_object('forecast_issued_at',
                        (payload->>'forecast_issued_at')::timestamptz-n*interval '61 minutes'),
                      gen_random_uuid()
               FROM weather_signals CROSS JOIN generate_series(1,5) AS series(n)"""
        )
        require(
            await admin.fetchval("SELECT count(*) FROM weather_signals WHERE valid_until>now()")
            == 6,
            "six active rows",
        )
        cycle = await engine.run_cycle(jobs, app)
        require(cycle.failed == 0 and cycle.signals == 1, "61 minute replay")
        events = await admin.fetch("SELECT * FROM weather_signals")
        require(
            len(events) == 1
            and events[0]["tenant_id"] == tenant
            and events[0]["signal_type"] == "frost_imminent",
            "signal identity",
        )
        confidence = events[0]["confidence_score"]
        require(0 < confidence < 0.25, "confidence must reflect exposure")
        # A boundary edit that leaves the same grid centres covered must still
        # invalidate the issued overlay and retire its previously active signal.
        await admin.execute(
            "INSERT INTO fields(field_id,tenant_id,name,lat,lon,geometry) "
            "VALUES ('edited-field',$1,'Editable',15.5,44.5,"
            "ST_AsGeoJSON(ST_MakeEnvelope(44,15,45,16,4326))::jsonb)",
            other,
        )
        async with app.acquire() as db:
            await project(db, other, "edited-field", "simulation", t)
            both = await engine.run_cycle(jobs, app)
            require(both.signals == 2 and both.failed == 0, "second tenant active")
            signal_query = "SELECT id,valid_until FROM weather_signals WHERE tenant_id=$1 AND field_id='edited-field'"
            before = await admin.fetchrow(signal_query, other)
            require(before is not None, "original boundary warning")
            await admin.execute(
                "UPDATE fields SET geometry=ST_AsGeoJSON(ST_MakeEnvelope(44,15,44.95,16,4326))"
                "::jsonb WHERE tenant_id=$1 AND field_id='edited-field'",
                other,
            )
            # A stale snapshot cannot be used even when the same cells remain covered.
            stale = await engine.run_cycle(jobs, app)
            require(stale.failed == 0 and stale.unevaluable == 1, "boundary invalidation")
            require(not await admin.fetch(signal_query, other), "obsolete warning retained")
            for expected in ("inserted", "already_recorded"):
                require(
                    await project(db, other, "edited-field", "simulation", t) == expected,
                    "same-hour reprojection",
                )
                fresh = await engine.run_cycle(jobs, app)
                require(fresh.failed == 0 and fresh.signals == 2, "replacement signal")
                current = await admin.fetch(signal_query, other)
                require(
                    len(current) == 1
                    and current[0]["id"] != before["id"]
                    and current[0]["valid_until"] == before["valid_until"],
                    "revised boundary identity or expiry",
                )
                if expected == "inserted":
                    replacement = current[0]["id"]
                else:
                    require(current[0]["id"] == replacement, "replacement replay")
            # Moving beyond the measured grid must still remove the warning.
            await admin.execute(
                "UPDATE fields SET geometry=ST_AsGeoJSON(ST_MakeEnvelope(46,15,47,16,4326))"
                "::jsonb WHERE tenant_id=$1 AND field_id='edited-field'",
                other,
            )
            await expect_rejected(other, t, "no eligible", "edited-field")
        stale = await engine.run_cycle(jobs, app)
        require(stale.failed == 0 and stale.unevaluable == 1, "boundary invalidation")
        remaining = await admin.fetch("SELECT id FROM weather_signals")
        require(len(remaining) == 1 and remaining[0]["id"] == events[0]["id"], "stale signal")
        # When the next forecast is late we may only retire stale geometry.
        # The two-hour-old overlay is still inside the signal's lifetime.
        late_tenant = uuid4()
        await admin.execute(
            "INSERT INTO fields(field_id,tenant_id,name,lat,lon,geometry) "
            "VALUES ('late-field',$1,'Delayed',15.5,44.5,"
            "ST_AsGeoJSON(ST_MakeEnvelope(44,15,45,16,4326))::jsonb)",
            late_tenant,
        )
        async with app.acquire() as db:
            await project(db, late_tenant, "late-field", "simulation", t)
        initial = await engine.run_cycle(jobs, app)
        require(initial.failed == 0 and initial.signals == 2, "fresh and delayed tenants")
        await admin.execute(
            "UPDATE field_weather_overlay SET time=time-interval '2 hours' WHERE tenant_id=$1",
            late_tenant,
        )
        await admin.execute(
            """UPDATE weather_signals SET time=time-interval '2 hours',
               valid_until=valid_until-interval '2 hours',
               payload=payload || jsonb_build_object('forecast_issued_at',
                    (payload->>'forecast_issued_at')::timestamptz-interval '2 hours')
               WHERE tenant_id=$1""",
            late_tenant,
        )
        before = await engine.run_cycle(jobs, app)
        require(before.failed == 0 and before.signals == 1, "old overlay must not emit")
        require(
            await admin.fetchval("SELECT count(*) FROM weather_signals WHERE valid_until>now()")
            == 2,
            "valid signal must survive a late feed",
        )
        await admin.execute(
            "UPDATE fields SET geometry=ST_AsGeoJSON(ST_MakeEnvelope(44,15,44.95,16,4326))"
            "::jsonb WHERE tenant_id=$1 AND field_id='late-field'",
            late_tenant,
        )
        retired = await engine.run_cycle(jobs, app)
        require(retired.failed == 0 and retired.signals == 1, "cleanup must not issue")
        survivors = await admin.fetch("SELECT id FROM weather_signals")
        require(
            len(survivors) == 1 and survivors[0]["id"] == events[0]["id"],
            "old boundary still active",
        )
        test_irrigation_durations()
        return {
            "delayed_boundary_cleanup": True,
            "same_issue_changed_boundary_reprojected": True,
            "uncovered_boundary_rejected": True,
            "active_after_six_issues_61min_apart": len(events),
            "hours": 24,
            "cells_in_field": 2,
            "cells_excluded": 1,
            "frost_hours": 6,
            "frost_signal_count": len(events),
            "confidence": confidence,
            "rain_mm": 12,
            "rejected": ["incomplete", "stale", "future", "other_tenant"],
            "duration_checks": 7,
            "hardware_commands_sent": 0,
            "rain_sensitivity_mm": {
                "daily_sum": round(10 * _effective_rain(10), 2),
                "monthly": _effective_rain(100),
            },
        }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run())))
