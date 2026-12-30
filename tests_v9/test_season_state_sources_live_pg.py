"""The field-season state reads its platform sources from a migrated Postgres (live PG).

An archived season is read by its own dates: the 7/14-day water deficit window ends at the
season end, not today, and a closed season reports no open operations. After the decision
cutover, outcomes come only from decision-service, and only when its reply is authoritative
and scoped to this tenant, field and season; otherwise the reconciliation is unavailable,
never a platform fallback. Before cutover, an optional source that fails (here the water
ledger, unreadable for the runtime role) rolls back its own savepoint, so the outcome reads
that follow in the same transaction still succeed. Before cutover the platform does not read
decision_record (S5-EXEC-01 freezes that surface), and outcome_record has no season of its
own: decision outcomes are reported unbound (counted, never reconciled into the season), and
only recommendation_outcomes, which carry season_id, feed the platform summary.

These were asserted against connection doubles (``SimpleNamespace(fetchrow, transaction)``
and a patched ``tenant_connection``), which cannot show what a failed statement does to the
enclosing transaction. Here the router runs against the real schema through a pool that
runs as a NOBYPASSRLS role. Only the HTTP owner (decision-service) and the raster scene
lookup are replaced.

Rows are seeded by the schema owner (``TEST_DATABASE_ADMIN_URL`` when set); the router runs on
``TEST_DATABASE_URL``, which the certifying CI step points at the restricted NOBYPASSRLS role,
and the platform's ``tenant_connection`` sets the tenant GUC exactly as it does in production.
The savepoint test needs a runtime role whose grants it can narrow without touching the shared
CI app role: the owner creates it, and when DSN is itself restricted it is granted membership so
the pool's ``SET ROLE`` reaches it.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import uuid
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = [pytest.mark.integration]

# Switch read before any import (test_certification_switch_precedes_importorskip): on the
# certifying CI step a missing dependency or an unusable database fails the run, not a skip.
_CERTIFICATION_REQUIRED = os.getenv("SEASON_STATE_SOURCES_CERTIFICATION_REQUIRED") == "1"


def _require(module: str):
    """Import ``module``; under the certification switch a missing one fails the run."""
    if _CERTIFICATION_REQUIRED:
        return importlib.import_module(module)
    return pytest.importorskip(module)


asyncpg = _require("asyncpg")
_require("fastapi")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
# Setup (seed, cleanup, runtime role) runs as the schema owner when one is given; the code under
# test always runs through DSN.
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", DSN)
START = date(2024, 11, 1)
END = date(2025, 3, 20)
TABLES = ("seasons", "water_ledger", "decision_record", "outcome_record", "recommendation_outcomes")


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        for table in TABLES:
            if await conn.fetchval("SELECT to_regclass($1)", f"public.{table}") is None:
                return f"schema not migrated ({table} missing)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        f"SEASON_STATE_SOURCES_CERTIFICATION_REQUIRED=1 but the live database is unusable: {_WHY}"
    )
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main
    from api import decision_service_client, decision_sor_mode
    from api.routers import seasons

    return main, seasons, decision_service_client, decision_sor_mode


def _user(tenant: str):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(
        user_id=f"u-{uuid.uuid4().hex[:8]}", tenant_id=tenant, role=UserRole.OWNER, name_ar="مالك"
    )


class Live:
    """Owner connection (ADMIN_DSN) for setup + a pool on DSN that runs as a NOBYPASSRLS role.

    ``own_role``: run the pool as a dedicated runtime role even when DSN is already
    restricted, so a test may revoke grants from it without touching the shared app role.
    """

    def __init__(self, *, own_role: bool = False):
        self.tenant = str(uuid.uuid4())
        tag = uuid.uuid4().hex[:10]
        self.field_id = f"ss-field-{tag}"
        self.season_id = f"ss-season-{tag}"
        self.own_role = own_role
        self.role: str | None = None

    async def __aenter__(self):
        self.owner = await asyncpg.connect(ADMIN_DSN)
        app_conn = await asyncpg.connect(DSN)
        try:
            app_user, privileged = await app_conn.fetchrow(
                "SELECT current_user, rolsuper OR rolbypassrls FROM pg_roles"
                " WHERE rolname = current_user"
            )
        finally:
            await app_conn.close()
        if privileged or self.own_role:
            can_create = await self.owner.fetchval(
                "SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user"
            )
            if can_create:
                self.role = f"ss_rls_{uuid.uuid4().hex[:10]}"
                await self.owner.execute(
                    f'CREATE ROLE "{self.role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                    f'GRANT USAGE ON SCHEMA public TO "{self.role}";'
                    f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{self.role}";'
                    f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{self.role}";'
                    f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{self.role}";'
                )
                if not privileged:
                    # The restricted login switches to the runtime role on each connection.
                    await self.owner.execute(f'GRANT "{self.role}" TO "{app_user}"')
            elif privileged:
                raise RuntimeError(
                    "DSN bypasses RLS and the owner cannot create a NOBYPASSRLS runtime role"
                )
        role = self.role

        async def setup(conn):
            if role:
                await conn.execute(f'SET ROLE "{role}"')

        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2, setup=setup)
        o = self.owner
        await o.execute(
            "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, 'Season field', $2::uuid)",
            self.field_id,
            self.tenant,
        )
        await o.execute(
            """INSERT INTO seasons (season_id, tenant_id, field_id, crops, cultivar, sowing_date,
                                    season_end, status)
               VALUES ($1, $2::uuid, $3, $4::jsonb, 'الحبيب', $5, $6, 'closed')""",
            self.season_id,
            self.tenant,
            self.field_id,
            json.dumps(["wheat"]),
            START,
            END,
        )
        # Days 7..20 March fall in the 14-day window ending at the season end; 14..20 in the
        # 7-day one. Days 6 and 21 lie outside both and must not be summed.
        for day, deficit in ((6, 100.0), (7, 1.0), (13, 2.0), (14, 3.0), (20, 4.0), (21, 100.0)):
            await o.execute(
                "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, deficit_mm)"
                " VALUES ($1::uuid, $2, $3, $4)",
                self.tenant,
                self.field_id,
                date(2025, 3, day),
                deficit,
            )
        return self

    async def platform_outcomes(self):
        """A failed decision outcome of this season (bound only through its decision), and an
        accepted, not yet matured recommendation of this season."""
        o = self.owner
        decision_id = f"d-{uuid.uuid4().hex[:10]}"
        await o.execute(
            """INSERT INTO decision_record (decision_id, tenant_id, field_id, decision_type,
                                            decision_value)
               VALUES ($1, $2::uuid, $3, 'irrigation', $4::jsonb)""",
            decision_id,
            self.tenant,
            self.field_id,
            json.dumps({"season_id": self.season_id}),
        )
        await o.execute(
            """INSERT INTO outcome_record (outcome_id, tenant_id, decision_id, field_id, region,
                                           planned, actual, metrics, success)
               VALUES ($1, $2::uuid, $3, $4, 'jawf', '{}', '{}', '{}', false)""",
            f"o-{uuid.uuid4().hex[:10]}",
            self.tenant,
            decision_id,
            self.field_id,
        )
        await o.execute(
            """INSERT INTO recommendation_outcomes (tenant_id, field_id, farm_id, season_id, crop,
                   recommendation_id, predicted_yield_t_ha, actual_yield_t_ha, accepted,
                   matured_within_lag, issued_at)
               VALUES ($1::uuid, $2, 'farm', $3, 'wheat', 'r', 2, 3, true, false, now())""",
            self.tenant,
            self.field_id,
            self.season_id,
        )

    async def __aexit__(self, *exc):
        o = self.owner
        try:
            for table in ("recommendation_outcomes", "outcome_record", "decision_record"):
                await o.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", self.tenant)
            await o.execute("DELETE FROM water_ledger WHERE field_id = $1", self.field_id)
            await o.execute("DELETE FROM seasons WHERE field_id = $1", self.field_id)
            await o.execute("DELETE FROM fields WHERE field_id = $1", self.field_id)
        finally:
            await self.pool.close()
            if self.role:
                await o.execute(f'DROP OWNED BY "{self.role}"; DROP ROLE "{self.role}"')
            await o.close()


def _run(monkeypatch, *, platform_writes_required, case, own_role=False, scene=None):
    main, seasons, client, sor_mode = _platform()
    monkeypatch.setattr(seasons, "_season_state_scene", scene or AsyncMock(return_value={}))
    monkeypatch.setattr(
        sor_mode,
        "get_platform_decision_sor_mode",
        lambda: SimpleNamespace(platform_writes_required=platform_writes_required),
    )

    async def body():
        async with Live(own_role=own_role) as live:
            monkeypatch.setattr(main, "_DB_POOL", live.pool)
            await case(live, seasons, client)

    asyncio.run(body())


@pytest.mark.parametrize(
    "variant", ["confirmed", "empty", "unavailable", "other_season", "other_tenant", "mirror"]
)
def test_archived_season_reads_its_own_window_and_uses_the_owner_after_cutover(
    monkeypatch, variant
):
    from fastapi import HTTPException

    async def case(live, seasons, client):
        payload = {
            "tenant_id": live.tenant,
            "field_id": live.field_id,
            "season_id": live.season_id,
            "authoritative": True,
            "outcome_records": [],
            "recommendation_outcomes": [],
        }
        if variant == "confirmed":
            payload["outcome_records"] = [
                {
                    "outcome_id": "o",
                    "tenant_id": live.tenant,
                    "field_id": live.field_id,
                    "success": False,
                }
            ]
        if variant == "other_season":
            payload["season_id"] = "another-season"
        if variant == "other_tenant":
            payload["outcome_records"] = [
                {"tenant_id": str(uuid.uuid4()), "field_id": live.field_id, "success": True}
            ]
        if variant == "mirror":
            payload["authoritative"] = False
        caller = AsyncMock(
            side_effect=HTTPException(503) if variant == "unavailable" else None,
            return_value=payload,
        )
        monkeypatch.setattr(client, "decision_get_json", caller)
        result = await seasons.field_season_state_endpoint(
            live.field_id, live.season_id, _user(live.tenant)
        )
        caller.assert_awaited_once_with(
            "/v1/outcomes/reconciled",
            tenant_id=live.tenant,
            params={
                "field_id": live.field_id,
                "season_id": live.season_id,
                "season_inputs": "true",
            },
        )
        assert result["as_of"] == END.isoformat()
        assert result["days_after_sowing"] == (END - START).days
        assert result["open_operations"] is None
        assert (result["water_deficit_7d_mm"], result["water_deficit_14d_mm"]) == (7.0, 10.0)
        summary = result["outcome_reconciliation"]
        assert summary["source"] == "decision-service"
        assert summary["available"] == (variant in ("confirmed", "empty"))
        assert summary["complete"] == (variant in ("confirmed", "empty"))
        assert summary["missing_sources"] == (
            []
            if variant in ("confirmed", "empty")
            else ["outcome_record", "recommendation_outcomes"]
        )
        assert summary["unbound_outcome_records"] is None
        assert summary["total"] == {"confirmed": 1, "empty": 0}.get(variant)
        assert summary["success_rate"] == (0.0 if variant == "confirmed" else None)

    _run(monkeypatch, platform_writes_required=False, case=case)


def test_failed_optional_water_read_rolls_back_its_savepoint_and_keeps_platform_outcomes(
    monkeypatch,
):
    async def case(live, seasons, _client):
        if not live.role:
            if _CERTIFICATION_REQUIRED:
                raise AssertionError(
                    "certifying run needs a DSN role that can create a runtime role"
                )
            pytest.skip("declared skip (not a pass): the DSN role cannot create a runtime role")
        await live.platform_outcomes()
        # The runtime role cannot read the water ledger: that statement fails inside the
        # tenant transaction. Without its savepoint the outcome reads after it would fail too.
        await live.owner.execute(f'REVOKE SELECT ON water_ledger FROM "{live.role}"')
        result = await seasons.field_season_state_endpoint(
            live.field_id, live.season_id, _user(live.tenant)
        )
        assert (result["water_deficit_7d_mm"], result["water_deficit_14d_mm"]) == (None, None)
        summary = result["outcome_reconciliation"]
        # Both outcome reads ran after the failed water read: without its savepoint they
        # would fail too and the summary would be unavailable with null counts.
        assert summary["available"] is True
        assert summary["source"] == "platform"
        # The failed decision outcome exists for this field but has no season without its
        # decision: it is counted as unbound and never reconciled into this season.
        assert summary["complete"] is False
        assert summary["missing_sources"] == ["outcome_record"]
        assert summary["unbound_outcome_records"] == 1
        assert summary["by_source"] == {"recommendation_outcomes": 1}
        assert (summary["total"], summary["failed"], summary["pending"]) == (1, 0, 1)
        assert "outcomes" in result["evidence_used"]

    _run(monkeypatch, platform_writes_required=True, case=case, own_role=True)


def test_another_tenants_season_is_404(monkeypatch):
    from fastapi import HTTPException

    async def case(live, seasons, _client):
        with pytest.raises(HTTPException) as caught:
            await seasons.field_season_state_endpoint(
                live.field_id, live.season_id, _user(str(uuid.uuid4()))
            )
        assert caught.value.status_code == 404

    _run(monkeypatch, platform_writes_required=False, case=case)


@pytest.mark.parametrize("weather_up", [True, False])
def test_active_season_state_reads_thermal_time_from_weather_service(monkeypatch, weather_up):
    """W1-09 (crop-2, weather-12): after the DB read the route asks weather-service for the
    archive, the engine GDD at the crop-card base and a 7-day forecast. With weather available
    the state carries a non-null accumulated_gdd and a thermal stage; without it the stage
    falls back to the calendar and says why. The weather client functions are the only stubs.
    """
    from datetime import UTC, datetime, timedelta

    from api import weather_service_client as wsc
    from fastapi import HTTPException

    today = datetime.now(UTC).date()
    sowing = today - timedelta(days=60)
    calls: list[str] = []

    async def historical(lat, lon, *, start_date, end_date, tenant_id=None):
        calls.append("historical")
        if not weather_up:
            raise HTTPException(status_code=502, detail="weather-service down")
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        n = (end - start).days + 1
        return {
            "derived_from": "canonical_weather_state",
            "canonical_state_id": "cws",
            "source_snapshot_id": "snap",
            "quality_status": "validated",
            "coverage": {
                "period_start": start_date,
                "period_end": end_date,
                "expected_days": n,
                "observed_days": n,
                "missing_days": 0,
                "coverage_ratio": 1.0,
            },
            "days": [
                {
                    "date": (start + timedelta(days=i)).isoformat(),
                    "temp_min_c": 6.0,
                    "temp_max_c": 24.0,
                }
                for i in range(n)
            ],
        }

    async def gdd(*, daily_t_min, base_c, upper_cutoff_c, method, start_date, end_date, **_kw):
        calls.append(f"gdd:{base_c}")
        n = len(daily_t_min)
        return {
            "valid_period": {"start_date": start_date, "end_date": end_date, "days": n},
            "thresholds_used": {
                "base_c": base_c,
                "upper_cutoff_c": upper_cutoff_c,
                "method": method,
            },
            "daily_gdd": [15.0] * n,
            "accumulated_gdd": 15.0 * n,
            "quality_status": "validated",
            "calculation_version": "gdd/daily/1.0.0",
        }

    async def forecast(lat, lon, *, days=7):
        calls.append("forecast")
        if not weather_up:
            raise HTTPException(status_code=502, detail="weather-service down")
        return {
            "days": [
                {
                    "date": (today + timedelta(days=i)).isoformat(),
                    "temp_min_c": 9.0,
                    "temp_max_c": 25.0,
                    "precipitation_mm": 0.0,
                }
                for i in range(days)
            ]
        }

    monkeypatch.setattr(wsc, "get_weather_historical", historical)
    monkeypatch.setattr(wsc, "get_gdd_product", gdd)
    monkeypatch.setattr(wsc, "get_weather_forecast", forecast)

    async def case(live, seasons, _client):
        await live.owner.execute(
            "UPDATE fields SET lat = 15.3, lon = 44.2 WHERE field_id = $1", live.field_id
        )
        await live.owner.execute(
            "UPDATE seasons SET status = 'active', sowing_date = $2, season_end = NULL "
            "WHERE season_id = $1",
            live.season_id,
            sowing,
        )
        result = await seasons.field_season_state_endpoint(
            live.field_id, live.season_id, _user(live.tenant)
        )
        assert calls[0] == "historical", f"the archive is read after the DB read: {calls}"
        if weather_up:
            assert result["accumulated_gdd"] is not None, "season state must carry GDD"
            assert result["stage_source"] == "gdd", "with weather the stage is thermal"
            assert "gdd:0.0" in calls, f"GDD is requested at the wheat card base 0.0: {calls}"
            assert result["accumulated_gdd_through"] is not None, "GDD coverage is declared"
            assert result["weather_inputs"]["unavailable"] == [], "every source answered"
            assert result["critical_window"]["source"] != "calendar_fallback", (
                "the critical window is projected from thermal time, not the calendar"
            )
        else:
            assert result["accumulated_gdd"] is None, "no GDD when weather-service is down"
            assert result["stage_source"] == "days", "the stage falls back to the calendar"
            assert result["stage_fallback_reason"] == "accumulated_gdd_missing", (
                "the fallback names its reason"
            )
            assert "weather_historical_unavailable" in result["weather_inputs"]["unavailable"], (
                "the weather failure is declared, not hidden"
            )

    _run(monkeypatch, platform_writes_required=True, case=case)


def test_the_seasons_sowing_depth_reads_the_fields_own_records_and_stays_on_hold(monkeypatch):
    """Two thousand sensor rows must not push out the one measured depth nor the laboratory's ECe,
    another tenant's record is not read, and a replaced record is not told."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)

    async def record(live, tenant, prop, value, unit, days, **more):
        row = {
            "source": "laboratory",
            "to": 5,
            "procedure": "lab",
            "calibration": None,
            "says": {},
            "quality": "accepted",
        } | more
        name = f"so-{uuid.uuid4().hex}"
        await live.owner.execute(
            """INSERT INTO soil_observations (observation_id, contract_version, tenant_id, field_id,
                   property, value_json, unit, depth_from_cm, depth_to_cm, observed_at, received_at,
                   source_type, source_id, procedure_id, calibration_id, quality_status, confidence,
                   idempotency_key, provenance)
               VALUES ($1, 'soil-observation.v1', $2::uuid, $3, $4, $5::jsonb, $6, 0, $7, $8, $8,
                       $9, 'src', $10, $11, $13, 0.98, $1, $12::jsonb)""",
            name,
            tenant,
            live.field_id,
            prop,
            json.dumps(value),
            unit,
            row["to"],
            now - timedelta(days=days),
            row["source"],
            row["procedure"],
            row["calibration"],
            json.dumps(row["says"]),
            row["quality"],
        )
        return name

    async def case(live, seasons, _client):
        async def ask(user=None):
            return await seasons.field_season_state_endpoint(
                live.field_id,
                live.season_id,
                user or _user(live.tenant),
                include_sowing_depth=True,
            )

        closed = (await ask())["sowing_depth"]
        assert "requested_season_not_sole_active" in closed["field_context"]["hold_reasons"]
        assert closed["field_context"]["observations"] == []
        await live.owner.execute(
            "UPDATE seasons SET status = 'active', season_end = NULL WHERE season_id = $1",
            live.season_id,
        )
        placement = {
            "source": "field",
            "procedure": "manual-seed-placement.v1",
            "says": {
                "season_id": live.season_id,
                "surface_reference": "finished_mineral_soil_surface",
            },
        }
        ece = {"says": {"method_code": "saturated_paste"}}
        placed = await record(live, live.tenant, "sowing_depth", 31, "mm", 40, **placement)
        wrong = await record(live, live.tenant, "sowing_depth", 44, "mm", 30, **placement)
        analysis = await record(live, live.tenant, "ec", 1.5, "dS/m", 90, **ece)
        foreign = await record(live, str(uuid.uuid4()), "ec", 9, "dS/m", 1, **ece)
        await live.owner.execute(
            """INSERT INTO soil_observations (observation_id, contract_version, tenant_id, field_id,
                   property, value_json, unit, depth_from_cm, depth_to_cm, observed_at, received_at,
                   source_type, source_id, calibration_id, quality_status, confidence,
                   idempotency_key)
               SELECT 'sm-' || $1 || p || depth || '-' || i, 'soil-observation.v1', $1::uuid, $2, p,
                      '0.2'::jsonb, CASE p WHEN 'ec' THEN 'dS/m' ELSE 'm3/m3' END, 0, depth,
                      now() - make_interval(secs => i), now(), 'sensor', 'probe', 'cal', 'accepted',
                      0.9, 'sm-' || $1 || p || depth || '-' || i
                 FROM generate_series(1, 500) i, unnest(ARRAY['ec', 'soil_moisture']) p,
                      unnest(ARRAY[5, 30]) depth""",
            live.tenant,
            live.field_id,
        )
        named = {**placement["says"], "custody_status": "authenticated_operator_report_unverified"}
        new = await record(
            live, live.tenant, "sowing_depth", 33, "mm", 30, **{**placement, "says": named}
        )
        await live.owner.execute(
            """INSERT INTO soil_observation_supersessions
                   (tenant_id, superseded_observation_id, replacement_observation_id, reason)
               VALUES ($1::uuid, $2, $3, 'misread')""",
            live.tenant,
            wrong,
            new,
        )
        result = await ask()
        depth, context = result["sowing_depth"], result["sowing_depth"]["field_context"]
        told = {o["observation_id"]: o for o in context["observations"]}
        assert {told[placed]["value"], told[new]["value"]} == {31, 33}
        assert told[placed]["status"] == told[analysis]["status"] == "recorded_context"
        assert told[placed]["custody_status"] == "legacy_report_unverified"
        assert told[new]["custody_status"] == "authenticated_operator_report_unverified"
        assert wrong not in told and foreign not in told
        assert depth["reference_range_mm"] == {"min": 20, "max": 40}
        assert (depth["recommended_depth_mm"], depth["candidate_range_mm"]) == (None, None)
        assert context["status"] == "hold" and depth["operational_eligible"] is False
        assert not {
            "seed_placement_measurement_missing",
            "current_seedbed_salinity_missing",
            "current_seedbed_moisture_missing",
        } & set(context["hold_reasons"])
        assert "observation_limit_reached" in context["hold_reasons"]
        assert len(context["hold_reasons_ar"]) == len(context["hold_reasons"])

        assert "recorded_conditions_not_judged" in context["hold_reasons"]

        # Thirty newer rows of each kind that cannot serve do not hide the ones that can.
        other = {**placement, "says": {**placement["says"], "season_id": "another"}}
        for i in range(30):
            await record(live, live.tenant, "sowing_depth", 50, "mm", i / 100, **other)
            await record(live, live.tenant, "ec", 2, "dS/m", i / 100)
            await record(live, live.tenant, "ec", 2, "dS/m", i / 100, **ece, quality="suspect")
            await record(live, live.tenant, "ec", 2, "dS/m", -1 - i / 100, **ece)
            await record(live, live.tenant, "ec", 2, "dS/m", i / 100, **ece, procedure=None)
            # What only the judgement sees: a unit or a value it cannot read.
            await record(live, live.tenant, "ec", 2, "mS/m", i / 100, **ece)
            await record(live, live.tenant, "sowing_depth", 90, "mm", i / 100, **placement)
        ahead = await record(live, live.tenant, "texture", "loam", "class", -100 / 86400)
        context = (await ask())["sowing_depth"]["field_context"]
        told = {o["observation_id"]: o for o in context["observations"]}
        assert {told[k]["status"] for k in (placed, new, analysis, ahead)} == {"recorded_context"}
        assert len(told) < 13 * 25 and "observation_limit_reached" in context["hold_reasons"]

        plain = await seasons.field_season_state_endpoint(
            live.field_id, live.season_id, _user(live.tenant)
        )
        assert "sowing_depth" not in plain

    _run(monkeypatch, platform_writes_required=True, case=case)


def test_a_seed_depth_is_forwarded_only_for_a_running_season_of_the_callers_field(monkeypatch):
    """The platform proves field and season on its own database, and holds no connection while
    soil-service answers."""
    import httpx
    from fastapi import HTTPException, Request

    _platform()
    from api.routers import service_proxy

    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", uuid.uuid4().hex)

    async def case(live, _seasons, _client):
        forwarded = []

        class Upstream:
            def __init__(self, **_kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                pass

            async def request(self, _method, _url, *, content, headers, **_kw):
                forwarded.append(
                    (
                        json.loads(content),
                        headers["X-Actor-Id"],
                        live.pool.get_size() - live.pool.get_idle_size(),
                    )
                )
                return httpx.Response(201, json={"status": "created"})

        monkeypatch.setattr(service_proxy.httpx, "AsyncClient", Upstream)

        refusals: list = []  # the web form chooses its words by these

        async def send(user=None, raw=None, **changes):
            body = {
                "property": "sowing_depth",
                "field_id": live.field_id,
                "provenance": {"season_id": live.season_id},
                "observed_at": f"{START}T07:00:00Z",
                **changes,
            }
            raw = raw or json.dumps(body).encode()

            async def receive():
                return {"type": "http.request", "body": raw, "more_body": False}

            scope = {
                "type": "http",
                "method": "POST",
                "path": "/api/soil/v1/soil/observations",
                "query_string": b"",
                "headers": [(b"content-type", b"application/json"), (b"x-actor-id", b"spoofed")],
            }
            user = user or _user(live.tenant)
            try:
                answer = await service_proxy.proxy_soil(
                    "v1/soil/observations", Request(scope, receive), user
                )
            except HTTPException as exc:
                refusals.append(exc.detail)
                return exc.status_code
            return answer.status_code, user.user_id

        assert await send() == 409  # the fixture's season is closed
        await live.owner.execute(
            "UPDATE seasons SET status = 'active', season_end = NULL WHERE season_id = $1",
            live.season_id,
        )
        for claims in ({}, {"season_id": " "}, {"season_id": 4}, None, "s"):
            assert await send(provenance=claims) == 422
        assert await send(field_id=None) == 422
        for time in (
            None,
            1767225600,
            "yesterday",
            f"{START}T07:00:00",
            "0001-01-01T00:00:00+14:00",
        ):
            assert await send(observed_at=time) == 422, time
            assert refusals[-1] == "placement_time_without_zone"
        untimed = {
            "property": "sowing_depth",
            "field_id": live.field_id,
            "provenance": {"season_id": live.season_id},
        }
        assert await send(raw=json.dumps(untimed).encode()) == 422
        assert refusals[-1] == "placement_time_without_zone"
        assert await send(provenance={"season_id": "another"}) == 409
        # Dug up under the crop before this one. The first hours of the farm's sowing day are
        # still the day before in UTC.
        before = START - timedelta(days=1)
        assert await send(observed_at=f"{before - timedelta(days=1)}T23:59:59Z") == 409
        assert refusals[-1] == "placement_time_before_sowing"
        assert not forwarded
        assert (await send(observed_at=f"{before}T21:30:00Z"))[0] == 201
        assert (await send(observed_at=f"{START}T00:30:00+03:00"))[0] == 201
        await live.owner.execute(
            "UPDATE seasons SET sowing_date = NULL WHERE season_id = $1", live.season_id
        )
        forwarded.clear()
        for day in (before - timedelta(days=9), START):
            assert await send(observed_at=f"{day}T07:00:00Z") == 409
            assert refusals[-1] == "placement_sowing_date_required"
        assert not forwarded
        await live.owner.execute(
            "UPDATE seasons SET sowing_date = $2 WHERE season_id = $1", live.season_id, START
        )
        forwarded.clear()
        # Neither does the running season of another field of the same tenant.
        beside = f"{live.field_id}-b"
        await live.owner.execute(
            "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, 'Beside', $2::uuid)",
            beside,
            live.tenant,
        )
        await live.owner.execute(
            "INSERT INTO seasons (season_id, tenant_id, field_id, crops, sowing_date, status)"
            " VALUES ($1, $2::uuid, $1, '[\"wheat\"]'::jsonb, $3, 'active')",
            beside,
            live.tenant,
            START,
        )
        try:
            assert await send(provenance={"season_id": beside}) == 409
        finally:
            await live.owner.execute("DELETE FROM seasons WHERE season_id = $1", beside)
            await live.owner.execute("DELETE FROM fields WHERE field_id = $1", beside)
        assert await send(user=_user(str(uuid.uuid4()))) in (403, 404)
        assert await send(field_id="no-such-field") in (403, 404)
        # With farm scope on, a person who was given no farm cannot write on this field.
        from core.canonical_schemas import UserRole, UserSchema

        def farmless():
            return UserSchema(
                user_id=f"u-{uuid.uuid4().hex[:8]}",
                tenant_id=live.tenant,
                role=UserRole.AGRONOMIST,
                name_ar="مهندس",
            )

        with monkeypatch.context() as switched:
            switched.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "true")
            assert await send(user=farmless()) in (403, 404)
        assert await send(raw=b"[" * 100_000) == await send(raw=b"{") == 422
        # A database that does not answer proves nothing, so nothing is written.
        await live.owner.execute(f'REVOKE SELECT ON seasons FROM "{live.role}"')
        assert await send() == 503
        await live.owner.execute(f'GRANT SELECT ON seasons TO "{live.role}"')
        assert forwarded == []

        status, actor = await send(user=farmless())
        assert status == 201
        ((body, told_actor, busy),) = forwarded
        assert (body["field_id"], told_actor, busy) == (live.field_id, actor, 0)

        # Another property keeps the route it had.
        assert (await send(property="soil_moisture", provenance={}))[0] == 201

    _run(monkeypatch, platform_writes_required=True, case=case, own_role=True)


@pytest.mark.parametrize("imagery", ["none", "ndvi", "ndmi"])
def test_unread_imagery_is_named_and_leaves_the_rest_of_the_state(monkeypatch, imagery):
    from fastapi import HTTPException

    day = END.isoformat()
    scene = {
        "none": AsyncMock(return_value={}),
        "ndvi": AsyncMock(side_effect=HTTPException(503, "raster_lookup_failed")),
        "ndmi": AsyncMock(
            return_value={
                "datetime": day,
                "mean": 0.6,
                "ndmi": None,
                "ndmi_unavailable": "raster_image_unreadable",
            }
        ),
    }[imagery]
    named = {
        "none": {},
        "ndvi": {"ndvi": "raster_lookup_failed"},
        "ndmi": {"ndmi": "raster_image_unreadable"},
    }[imagery]

    async def case(live, seasons, client):
        monkeypatch.setattr(client, "decision_get_json", AsyncMock(side_effect=HTTPException(503)))
        state = await seasons.field_season_state_endpoint(
            live.field_id, live.season_id, _user(live.tenant)
        )
        assert state["imagery_unavailable"] == named
        assert state["imagery_acquisition_date"] == (day if imagery == "ndmi" else None)
        assert state["water_deficit_7d_mm"] == 7.0

    _run(monkeypatch, platform_writes_required=False, case=case, scene=scene)
