"""The daily water-ledger worker against a migrated Postgres (W0-10, weather-7; live PG).

The worker (``phase_runtime_workers.run_water_ledger_once``) runs on the real schema through a
pool whose role mirrors the production jobs role (``sahool_jobs``: NOSUPERUSER, BYPASSRLS).
Only the HTTP owners are replaced at the store-function level: weather-service (forecast,
archive, ET0) and the decision bridge. What is measured on the rows:

* ET0 is requested at the field's elevation (``fields.elevation_m``), not at sea level, and a
  field without an elevation gets no entry (a declared skip, never a sea-level value).
* Each entry records ``et0_method``, ``et0_quality``, ``weather_snapshot_id`` and
  ``rain_source='forecast'`` (v279).
* Forecast rain is re-recorded from the archive before today's entry is built on it:
  ``rain_source`` becomes ``reanalysis`` (v285: the archive is the ERA5 reanalysis, not a gauge)
  and that day's depletion is rebuilt from the day before,
  so today's balance starts from water that fell, not water that was forecast. The archive
  (ERA5) lags about five days, so the worker re-checks a window of recent forecast rows on
  every cycle: a row the archive fills days later is still re-recorded, and the rows after it
  are rebuilt from it (their own rain kept, forecast until observed).
* Each entry stores the root-zone TAW/RAW it was computed against, and a rebuild uses them.
* A degraded Penman-Monteith (elevation rejected, sea-level default) is not reference ET0: the
  entry carries ``et0_reference_unavailable`` and the lowered confidence.
* v279 is idempotent, its CHECK constraints refuse an unknown rain source, and its .down.sql
  removes the columns and can be followed by v279 again (and v285 after it).
* v285 (WATER-LEDGER-RAIN-SOURCE-REANALYSIS-LABEL-01) is idempotent, widens the rain-source CHECK
  to forecast/reanalysis/station_observed/field_measured/observed and still refuses an unknown
  value, relabels only the worker's own archive rows, refuses a role subject to RLS, and its
  .down.sql maps reanalysis back to observed but refuses (changing nothing) while a row holds a
  gauge value the v279 CHECK has no name for.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import sys
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

pytestmark = [pytest.mark.integration]

# Switch read before any import (test_certification_switch_precedes_importorskip): on the
# certifying CI step a missing asyncpg or an unusable database fails the run, not a green skip.
_CERTIFICATION_REQUIRED = os.getenv("WATER_LEDGER_ET0_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", "")
TZ = "Asia/Aden"
UP = ROOT / "migrations" / "v279_water_ledger_et0_rain_provenance.sql"
DOWN = ROOT / "migrations" / "v279_water_ledger_et0_rain_provenance.down.sql"
UP_285 = ROOT / "migrations" / "v285_water_ledger_rain_source_reanalysis.sql"
DOWN_285 = ROOT / "migrations" / "v285_water_ledger_rain_source_reanalysis.down.sql"
UP_304 = ROOT / "migrations" / "v304_water_ledger_rain_provenance.sql"
DOWN_304 = ROOT / "migrations" / "v304_water_ledger_rain_provenance.down.sql"
_RAIN_CHECK_DEF = (
    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'water_ledger'::regclass"
    " AND conname = 'water_ledger_rain_source_check'"
)


async def _probe() -> str:
    if not ADMIN_DSN:
        return "TEST_DATABASE_ADMIN_URL not set"
    try:
        conn = await asyncpg.connect(ADMIN_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        if not await conn.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
            return "admin URL is not a superuser (cannot create the jobs-like role)"
        cols = await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns WHERE table_name = 'water_ledger'"
            " AND column_name IN ('et0_method', 'et0_quality', 'weather_snapshot_id',"
            " 'rain_source', 'taw_mm', 'raw_mm', 'rain_provenance')"
        )
        if cols != 7:
            return "schema not migrated (v279/v304 columns missing)"
        if "model_archive" not in (await conn.fetchval(_RAIN_CHECK_DEF) or ""):
            return "schema not migrated (v304 rain-source CHECK missing)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        f"WATER_LEDGER_ET0_CERTIFICATION_REQUIRED=1 but the live database is unusable: {_WHY}"
    )
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _today() -> dt.date:
    return dt.datetime.now(ZoneInfo(TZ)).date()


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    from api import phase_runtime_workers, water_decision_bridge, weather_service_client

    return phase_runtime_workers, weather_service_client, water_decision_bridge


def _pm_product(quality: str = "validated") -> dict:
    return {
        "product": "et0",
        "unit": "mm/day",
        "et0_mm": 5.0,
        "method": "fao56_penman_monteith",
        "quality_status": quality,
        "formula_version": "et0/fao56-pm/1.0.0",
        "valid_time": None,
        "weather_snapshot_id": f"wsnap/test/{quality}",
        "input_completeness": 1.0 if quality == "validated" else 0.75,
        "missing_inputs": [] if quality == "validated" else ["elevation_m"],
        "invalid_inputs": [],
        "limitations": [] if quality == "validated" else ["elevation defaulted to 0 m (sea level)"],
    }


class _World:
    """One tenant, a jobs-like BYPASSRLS role and the HTTP owners stubbed per test."""

    def __init__(
        self, monkeypatch, *, et0_quality: str = "validated", archive_rain=0.0, archive_model="era5"
    ):
        self.mp = monkeypatch
        self.tenant = str(uuid.uuid4())
        self.role = f"wl_jobs_{uuid.uuid4().hex[:10]}"
        self.et0_calls: list[dict] = []
        self.archive_calls: list[dict] = []
        self.et0_quality = et0_quality
        self.archive_rain = archive_rain
        self.archive_model = archive_model
        self.fields: list[str] = []

    async def __aenter__(self):
        self.admin = await asyncpg.connect(ADMIN_DSN)
        await self.admin.execute(
            f'CREATE ROLE "{self.role}" NOLOGIN NOSUPERUSER BYPASSRLS;'
            f'GRANT USAGE ON SCHEMA public TO "{self.role}";'
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{self.role}";'
            f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{self.role}";'
            f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{self.role}";'
        )
        role = self.role

        async def setup(conn):
            await conn.execute(f'SET ROLE "{role}"')

        self.pool = await asyncpg.create_pool(ADMIN_DSN, min_size=1, max_size=2, setup=setup)
        workers, wsc, bridge = _platform()
        self.workers = workers
        today = _today()

        async def forecast(lat, lon, *, days=7, model="best_match"):
            return {
                "source": "open-meteo",
                "model": model,
                "source_kind": "model_grid_cell",
                "source_snapshot_id": "forecast-test-snapshot",
                "days": [
                    {
                        "date": (today + dt.timedelta(days=k)).isoformat(),
                        "temp_max_c": 28.0,
                        "temp_min_c": 12.0,
                        "precipitation_mm": 0.0,
                        "rh_mean_pct": 30.0,
                        "wind_mean_10m_ms": 3.0,
                        "solar_radiation_mj_m2": 24.0,
                    }
                    for k in (-1, 0, 1)
                ],
            }

        async def historical(lat, lon, *, start_date, end_date, tenant_id=None):
            self.archive_calls.append({"start": start_date, "end": end_date, "tenant": tenant_id})
            identity = {
                "source": "open-meteo-archive",
                "model": self.archive_model,
                "source_kind": "model_grid_cell",
                "source_snapshot_id": "archive-test-snapshot",
            }
            if not isinstance(self.archive_rain, dict):  # every day in the range observed
                return {
                    **identity,
                    "days": [{"date": start_date, "precipitation_mm": self.archive_rain}],
                }
            first, last = dt.date.fromisoformat(start_date), dt.date.fromisoformat(end_date)
            return {
                **identity,
                "days": [
                    {"date": d.isoformat(), "precipitation_mm": rain}
                    for d, rain in sorted(self.archive_rain.items())
                    if first <= d <= last
                ],
            }

        async def et0(**kw):
            self.et0_calls.append(kw)
            return _pm_product(self.et0_quality)

        async def bridge_off(**_kw):
            return {"status": "disabled"}

        self.mp.setattr(wsc, "get_weather_forecast", forecast)
        self.mp.setattr(wsc, "get_weather_historical", historical)
        self.mp.setattr(wsc, "get_et0_product", et0)
        self.mp.setattr(bridge, "process_water_deficit", bridge_off)
        self.mp.setenv("WATER_LEDGER_AUTO_ENABLED", "1")
        self.mp.setenv("WATER_LEDGER_TIMEZONE", TZ)
        return self

    async def field(self, *, elevation, lat=15.35) -> str:
        field_id = f"wl-{uuid.uuid4().hex[:12]}"
        await self.admin.execute(
            "INSERT INTO fields (field_id, name, tenant_id, crop, lat, lon, elevation_m)"
            " VALUES ($1, $1, $2::uuid, 'maize', $3, 44.2, $4)",
            field_id,
            self.tenant,
            lat,
            elevation,
        )
        await self.admin.execute(
            "INSERT INTO seasons (season_id, tenant_id, field_id, crops, sowing_date, status)"
            " VALUES ($1, $2::uuid, $3, $4::jsonb, $5, 'active')",
            f"s-{field_id}",
            self.tenant,
            field_id,
            json.dumps(["maize"]),
            _today() - dt.timedelta(days=60),
        )
        self.fields.append(field_id)
        return field_id

    async def ledger(self, field_id, day, **cols):
        names = ["tenant_id", "field_id", "ledger_date", *cols]
        marks = ["$1::uuid", "$2", "$3", *(f"${i}" for i in range(4, 4 + len(cols)))]
        await self.admin.execute(
            f"INSERT INTO water_ledger ({', '.join(names)}) VALUES ({', '.join(marks)})",
            self.tenant,
            field_id,
            day,
            *cols.values(),
        )

    async def row(self, field_id, day):
        return await self.admin.fetchrow(
            "SELECT * FROM water_ledger WHERE field_id = $1 AND ledger_date = $2", field_id, day
        )

    async def __aexit__(self, *exc):
        await self.pool.close()
        await self.admin.execute("DELETE FROM settings WHERE tenant_id = $1::uuid", self.tenant)
        for field_id in self.fields:
            await self.admin.execute("DELETE FROM water_ledger WHERE field_id = $1", field_id)
            await self.admin.execute("DELETE FROM seasons WHERE field_id = $1", field_id)
            await self.admin.execute("DELETE FROM fields WHERE field_id = $1", field_id)
        await self.admin.execute(
            f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{self.role}";'
            f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{self.role}";'
            f'REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM "{self.role}";'
            f'REVOKE ALL ON SCHEMA public FROM "{self.role}";'
            f'DROP ROLE "{self.role}"'
        )
        await self.admin.close()


def _kc_today() -> float:
    from api.water_ledger_inputs import daily_kc

    return daily_kc("maize", _today() - dt.timedelta(days=60), _today()).kc


def test_elevation_reaches_et0_provenance_is_stored_and_yesterdays_rain_is_observed(
    monkeypatch, capsys
):
    async def run():
        async with _World(monkeypatch, archive_rain=0.0) as w:
            today = _today()
            highland = await w.field(elevation=2300.0, lat=15.35)
            unknown = await w.field(elevation=None, lat=15.99)
            # The day before yesterday: start of yesterday's balance.
            await w.ledger(
                highland,
                today - dt.timedelta(days=2),
                depletion_mm=20.0,
                created_by="water-balance-auto",
                decision="auto:irrigation_unobserved",
                rain_source="observed",
            )
            # Yesterday: 10 mm forecast that did not fall (archive: 0 mm).
            from api.water_balance import _effective_rain

            forecast_depletion = round(20.0 + 6.0 - _effective_rain(10.0), 2)
            await w.ledger(
                highland,
                today - dt.timedelta(days=1),
                et0_mm=5.0,
                kc=1.2,
                etc_mm=6.0,
                rain_mm=10.0,
                irrigation_mm=0.0,
                depletion_mm=forecast_depletion,
                deficit_mm=0.0,
                confidence=0.4,
                decision="auto:irrigation_unobserved",
                created_by="water-balance-auto",
                rain_source="forecast",
                taw_mm=120.0,
                raw_mm=60.0,
            )
            processed = await w.workers.run_water_ledger_once(w.pool)
            mine = [c for c in w.et0_calls if c["lat_deg"] in (15.35, 15.99)]
            # ADR-0049: a pass under the jobs role stores since when reports have a time.
            assert (
                await w.admin.fetchval(
                    "SELECT count(*) FROM settings WHERE tenant_id = $1::uuid AND scope = 'irrigation'"
                    " AND key = 'water_report_times_since'",
                    w.tenant,
                )
                == 1
            )
            return (
                processed,
                mine,
                list(w.archive_calls),
                await w.row(highland, today),
                await w.row(highland, today - dt.timedelta(days=1)),
                await w.row(unknown, today),
                forecast_depletion,
            )

    processed, et0_calls, archive, today_row, yday, unknown_row, forecast_dep = asyncio.run(run())
    today = _today()
    assert processed >= 1, "the worker wrote no entry for the field with an elevation"
    assert len(et0_calls) == 1, f"ET0 must be requested once (highland only): {et0_calls}"
    assert et0_calls[0]["elevation_m"] == 2300.0, (
        f"ET0 not requested at the field's elevation: {et0_calls[0].get('elevation_m')!r}"
    )
    assert et0_calls[0]["valid_time"] == today.isoformat(), "ET0 not bound to the ledger day"
    assert unknown_row is None, "a field without an elevation got an entry (sea-level ET0)"
    assert "field_elevation_missing" in capsys.readouterr().out, "the skip was not declared"

    assert today_row is not None, "today's entry missing"
    assert (today_row["et0_method"], today_row["et0_quality"]) == (
        "fao56_penman_monteith",
        "validated",
    ), f"ET0 provenance not stored: {today_row['et0_method']}/{today_row['et0_quality']}"
    assert today_row["weather_snapshot_id"] == "wsnap/test/validated", "snapshot id not stored"
    assert today_row["rain_source"] == "forecast", "today's rain must be declared a forecast"
    assert today_row["taw_mm"] is not None and today_row["raw_mm"] is not None, (
        "the root-zone TAW/RAW the entry was computed against was not stored"
    )

    yesterday = today - dt.timedelta(days=1)
    assert archive == [
        {
            "start": yesterday.isoformat(),
            "end": yesterday.isoformat(),
            "tenant": archive[0]["tenant"],
        }
    ], f"the archive was not asked for yesterday only: {archive}"
    assert yday["rain_source"] == "reanalysis", (
        f"yesterday's forecast rain was not re-recorded as reanalysis: {yday['rain_source']}"
    )
    assert yday["rain_mm"] == 0.0, f"observed rain not stored: {yday['rain_mm']}"
    assert yday["depletion_mm"] == 26.0, (
        f"yesterday's depletion not rebuilt from the day before with observed rain: "
        f"{yday['depletion_mm']} (forecast-based was {forecast_dep})"
    )
    assert yday["decision"] == "auto:irrigation_unobserved", "yesterday's flags were lost"
    expected_today = round(26.0 + round(_kc_today() * 5.0, 2), 2)
    assert today_row["depletion_mm"] == pytest.approx(expected_today, abs=0.01), (
        f"today's balance did not start from the observed day: {today_row['depletion_mm']} "
        f"!= {expected_today}"
    )


def test_a_row_the_lagging_archive_fills_days_later_is_re_recorded_and_the_chain_rebuilt(
    monkeypatch,
):
    """Review: on day D the ERA5 archive has nothing for D-1 (about five days' lag).

    Cycle 1: the archive has no day in the window, so every row stays ``forecast`` (no zero is
    read from absence). Cycle 2 (the archive has since filled D-5): D-5 becomes ``observed``
    with its depletion rebuilt from D-6, D-4..D-1 are rebuilt from it with their own rain
    (still ``forecast``), and today's entry starts from the rebuilt D-1.
    """
    from api.water_balance import _effective_rain

    phantom = round(20.0 + 6.0 - _effective_rain(10.0), 2)

    async def run():
        async with _World(monkeypatch, archive_rain={}) as w:
            today = _today()
            field_id = await w.field(elevation=2300.0, lat=15.47)
            await w.ledger(
                field_id,
                today - dt.timedelta(days=6),
                depletion_mm=20.0,
                created_by="water-balance-auto",
                decision="auto:irrigation_unobserved",
                rain_source="observed",
            )
            for k in (5, 4, 3, 2, 1):
                await w.ledger(
                    field_id,
                    today - dt.timedelta(days=k),
                    et0_mm=5.0,
                    kc=1.2,
                    etc_mm=6.0,
                    rain_mm=10.0 if k == 5 else 0.0,
                    irrigation_mm=0.0,
                    depletion_mm=round(phantom + 6.0 * (5 - k), 2),
                    deficit_mm=0.0,
                    confidence=0.4,
                    decision="auto:irrigation_unobserved",
                    created_by="water-balance-auto",
                    rain_source="forecast",
                    taw_mm=120.0,
                    raw_mm=60.0,
                )
            await w.workers.run_water_ledger_once(w.pool)
            first_cycle = [await w.row(field_id, today - dt.timedelta(days=k)) for k in (5, 1)]
            first_calls = list(w.archive_calls)
            w.archive_rain = {today - dt.timedelta(days=5): 0.0}  # the archive filled D-5
            await w.workers.run_water_ledger_once(w.pool)
            rows = [await w.row(field_id, today - dt.timedelta(days=k)) for k in (5, 4, 3, 2, 1)]
            return first_cycle, first_calls, rows, await w.row(field_id, today)

    first_cycle, first_calls, rows, today_row = asyncio.run(run())
    today = _today()
    assert first_calls and first_calls[0]["start"] == (today - dt.timedelta(days=5)).isoformat(), (
        f"the archive was not asked from the oldest forecast row in the window: {first_calls}"
    )
    assert first_calls[0]["end"] == (today - dt.timedelta(days=1)).isoformat(), (
        f"the archive was not asked up to yesterday: {first_calls}"
    )
    assert [r["rain_source"] for r in first_cycle] == ["forecast", "forecast"], (
        "a day the archive did not have was declared observed"
    )
    assert first_cycle[0]["depletion_mm"] == phantom, "a row was rebuilt with no observation"

    d5 = rows[0]
    assert (d5["rain_source"], d5["rain_mm"], d5["depletion_mm"]) == ("reanalysis", 0.0, 26.0), (
        f"the row the archive filled five days later was not re-recorded: "
        f"{d5['rain_source']}/{d5['rain_mm']}/{d5['depletion_mm']} (phantom {phantom})"
    )
    assert [r["rain_source"] for r in rows[1:]] == ["forecast"] * 4, (
        "rows the archive has not filled yet were declared observed"
    )
    assert [r["depletion_mm"] for r in rows[1:]] == [32.0, 38.0, 44.0, 50.0], (
        f"the chain after the observed day was not rebuilt: {[r['depletion_mm'] for r in rows]}"
    )
    expected_today = round(50.0 + round(_kc_today() * 5.0, 2), 2)
    assert today_row["depletion_mm"] == pytest.approx(expected_today, abs=0.01), (
        f"today's balance did not start from the rebuilt yesterday: {today_row['depletion_mm']}"
        f" != {expected_today}"
    )


def test_a_degraded_penman_monteith_is_not_reference_and_lowers_confidence(monkeypatch):
    async def run():
        async with _World(monkeypatch, et0_quality="degraded") as w:
            field_id = await w.field(elevation=9999.0, lat=15.41)  # engine rejects it
            await w.workers.run_water_ledger_once(w.pool)
            return await w.row(field_id, _today())

    row = asyncio.run(run())
    assert row is not None, "the entry was not written"
    assert row["et0_quality"] == "degraded", "the degraded quality was not stored"
    assert "et0_reference_unavailable" in (row["decision"] or ""), (
        f"degraded PM counted as reference ET0: {row['decision']}"
    )
    assert row["confidence"] == 0.4, f"degraded ET0 kept full confidence: {row['confidence']}"


def test_a_manual_or_already_observed_yesterday_is_not_rewritten(monkeypatch):
    async def run():
        async with _World(monkeypatch, archive_rain=0.0) as w:
            today = _today()
            field_id = await w.field(elevation=1200.0, lat=15.43)
            await w.ledger(
                field_id,
                today - dt.timedelta(days=1),
                etc_mm=6.0,
                rain_mm=10.0,
                irrigation_mm=0.0,
                depletion_mm=12.0,
                decision="farmer note",
                created_by="farmer-1",
                rain_source="forecast",
            )
            await w.workers.run_water_ledger_once(w.pool)
            return list(w.archive_calls), await w.row(field_id, today - dt.timedelta(days=1))

    archive, yday = asyncio.run(run())
    assert archive == [], "the archive was fetched for a manual entry"
    assert (yday["rain_mm"], yday["rain_source"], yday["depletion_mm"]) == (
        10.0,
        "forecast",
        12.0,
    ), "a person's entry was rewritten by the worker"


def test_v278_is_idempotent_constrained_and_reversible():
    async def run():
        admin = await asyncpg.connect(ADMIN_DSN)
        try:
            await admin.execute(UP.read_text(encoding="utf-8"))  # second application: no-op
            tenant = str(uuid.uuid4())
            with pytest.raises(asyncpg.CheckViolationError):
                await admin.execute(
                    "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, rain_source)"
                    " VALUES ($1::uuid, 'v279-probe', CURRENT_DATE, 'guess')",
                    tenant,
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await admin.execute(
                    "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, et0_quality)"
                    " VALUES ($1::uuid, 'v279-probe', CURRENT_DATE, 'reference')",
                    tenant,
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await admin.execute(
                    "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, taw_mm, raw_mm)"
                    " VALUES ($1::uuid, 'v279-probe', CURRENT_DATE, 40, 50)",
                    tenant,
                )
            await admin.execute(DOWN.read_text(encoding="utf-8"))
            await admin.execute(DOWN.read_text(encoding="utf-8"))  # idempotent rollback
            after_down = await admin.fetchval(
                "SELECT count(*) FROM information_schema.columns WHERE table_name='water_ledger'"
                " AND column_name IN ('et0_method','et0_quality','weather_snapshot_id',"
                "'rain_source','taw_mm','raw_mm')"
            )
            await admin.execute(UP.read_text(encoding="utf-8"))
            # v279 again restores its own narrow CHECK; v285 (later in the manifest) widens it.
            narrow = await admin.fetchval(_RAIN_CHECK_DEF)
            await admin.execute(UP_285.read_text(encoding="utf-8"))
            after_up = await admin.fetchval(
                "SELECT count(*) FROM pg_constraint WHERE conrelid='water_ledger'::regclass"
                " AND conname LIKE 'water_ledger_%_check' AND conname IN"
                " ('water_ledger_et0_method_check','water_ledger_et0_quality_check',"
                "'water_ledger_rain_source_check','water_ledger_root_zone_check')"
            )
            return after_down, after_up, narrow, await admin.fetchval(_RAIN_CHECK_DEF)
        finally:
            # Leave the schema as the manifest leaves it, whatever failed above.
            await admin.execute(UP_285.read_text(encoding="utf-8"))
            await admin.execute(UP_304.read_text(encoding="utf-8"))
            await admin.close()

    after_down, after_up, narrow, wide = asyncio.run(run())
    assert after_down == 0, f"v279.down left {after_down} provenance column(s)"
    assert after_up == 4, f"v279 after a rollback did not restore its constraints: {after_up}"
    assert "reanalysis" not in narrow, f"v279 itself was changed to the v285 CHECK: {narrow}"
    assert "reanalysis" in wide, f"v285 after v279 did not widen the CHECK: {wide}"


def test_v285_relabels_only_proven_archive_rows_refuses_unknown_values_and_rolls_back_safely():
    """v285 (WATER-LEDGER-RAIN-SOURCE-REANALYSIS-LABEL-01) on the migrated schema.

    Three legacy ``observed`` rows: the worker's own archive row (``water-balance-auto`` with a
    ``rain_mm``) becomes ``reanalysis``; a row without a figure and a person's row stay
    ``observed`` (origin not proven). The rollback refuses while a gauge value exists and changes
    nothing, then maps ``reanalysis`` back to v279's ``observed`` and restores the narrow CHECK.
    """
    tenant = str(uuid.uuid4())
    suffix = uuid.uuid4().hex[:8]
    archive, bare, person, gauge = (
        f"v285-{k}-{suffix}" for k in ("archive", "bare", "person", "gauge")
    )
    role = f"wl_rls_{suffix}"

    async def sources(admin):
        rows = await admin.fetch(
            "SELECT field_id, rain_source FROM water_ledger WHERE field_id = ANY($1::text[])",
            [archive, bare, person, gauge],
        )
        return {r["field_id"]: r["rain_source"] for r in rows}

    async def insert(admin, field_id, source, *, created_by="water-balance-auto", rain=0.0):
        await admin.execute(
            "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, rain_mm, rain_source,"
            " created_by) VALUES ($1::uuid, $2, CURRENT_DATE, $3, $4, $5)",
            tenant,
            field_id,
            rain,
            source,
            created_by,
        )

    async def run():
        admin = await asyncpg.connect(ADMIN_DSN)
        out = {}
        try:
            # Rows as v279 left them: relabel needs the old CHECK, so roll v285 back first.
            await admin.execute(DOWN_285.read_text(encoding="utf-8"))
            out["v279_refuses_reanalysis"] = False
            try:
                await insert(admin, gauge, "reanalysis")
            except asyncpg.CheckViolationError:
                out["v279_refuses_reanalysis"] = True
            await insert(admin, archive, "observed", rain=3.5)
            await insert(admin, bare, "observed", rain=None)
            await insert(admin, person, "observed", created_by="farmer-1", rain=2.0)

            await admin.execute(UP_285.read_text(encoding="utf-8"))
            out["after_up"] = await sources(admin)
            await admin.execute(UP_285.read_text(encoding="utf-8"))  # second application: no-op
            out["after_second_up"] = await sources(admin)
            out["wide"] = await admin.fetchval(_RAIN_CHECK_DEF)
            out["refused"] = []
            for bad in ("guess", "measured", "OBSERVED", "era5"):
                try:
                    await insert(admin, gauge, bad)
                except asyncpg.CheckViolationError:
                    out["refused"].append(bad)

            # A role subject to RLS sees no row: v285 must raise, not report a relabel.
            await admin.execute(
                f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                f'GRANT USAGE ON SCHEMA public TO "{role}"'
            )
            await admin.execute(f'SET ROLE "{role}"')
            try:
                await admin.execute(UP_285.read_text(encoding="utf-8"))
                out["rls_refusal"] = ""
            except asyncpg.exceptions.RaiseError as exc:
                out["rls_refusal"] = str(exc)
            finally:
                await admin.execute("ROLLBACK")
                await admin.execute("RESET ROLE")

            # Rollback with a gauge value present: refused, nothing changed.
            await insert(admin, gauge, "station_observed", rain=1.0)
            try:
                await admin.execute(DOWN_285.read_text(encoding="utf-8"))
                out["down_refusal"] = ""
            except asyncpg.exceptions.RaiseError as exc:
                out["down_refusal"] = str(exc)
            finally:
                await admin.execute("ROLLBACK")
            out["after_refused_down"] = await sources(admin)
            out["check_after_refused_down"] = await admin.fetchval(_RAIN_CHECK_DEF)

            await admin.execute("DELETE FROM water_ledger WHERE field_id = $1", gauge)
            await admin.execute(DOWN_285.read_text(encoding="utf-8"))
            await admin.execute(DOWN_285.read_text(encoding="utf-8"))  # idempotent rollback
            out["after_down"] = await sources(admin)
            out["narrow"] = await admin.fetchval(_RAIN_CHECK_DEF)
            out["down_refuses_reanalysis"] = False
            try:
                await insert(admin, gauge, "reanalysis")
            except asyncpg.CheckViolationError:
                out["down_refuses_reanalysis"] = True
            await admin.execute(UP_285.read_text(encoding="utf-8"))
            out["after_reapply"] = await sources(admin)
            return out
        finally:
            await admin.execute("ROLLBACK")
            await admin.execute("RESET ROLE")
            await admin.execute(
                "DELETE FROM water_ledger WHERE field_id = ANY($1::text[])",
                [archive, bare, person, gauge],
            )
            await admin.execute(UP_285.read_text(encoding="utf-8"))
            if await admin.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role):
                await admin.execute(
                    f'REVOKE ALL ON SCHEMA public FROM "{role}"; DROP ROLE "{role}"'
                )
            await admin.execute(UP_304.read_text(encoding="utf-8"))
            await admin.close()

    out = asyncio.run(run())
    assert out["v279_refuses_reanalysis"], "the v279 CHECK (after v285.down) accepted 'reanalysis'"
    expected = {archive: "reanalysis", bare: "observed", person: "observed"}
    assert out["after_up"] == expected, (
        f"v285 relabelled an unproven row or missed the worker's archive row: {out['after_up']}"
    )
    assert out["after_second_up"] == expected, "a second v285 changed rows"
    for value in ("forecast", "reanalysis", "station_observed", "field_measured", "observed"):
        assert f"'{value}'" in out["wide"], f"v285 CHECK does not allow {value}: {out['wide']}"
    assert out["refused"] == ["guess", "measured", "OBSERVED", "era5"], (
        f"the v285 CHECK accepted an unknown rain source: refused only {out['refused']}"
    )
    assert "subject to RLS" in out["rls_refusal"], (
        f"v285 ran under a role subject to RLS without refusing: {out['rls_refusal']!r}"
    )
    assert "rollback refused" in out["down_refusal"], (
        f"v285.down did not refuse a station_observed row: {out['down_refusal']!r}"
    )
    assert out["after_refused_down"] == {**expected, gauge: "station_observed"}, (
        f"a refused rollback changed rows: {out['after_refused_down']}"
    )
    assert "reanalysis" in out["check_after_refused_down"], "a refused rollback narrowed the CHECK"
    assert out["after_down"] == {archive: "observed", bare: "observed", person: "observed"}, (
        f"v285.down did not map reanalysis back to observed: {out['after_down']}"
    )
    assert "reanalysis" not in out["narrow"] and "'observed'" in out["narrow"], (
        f"v285.down did not restore the v279 CHECK: {out['narrow']}"
    )
    assert out["down_refuses_reanalysis"], "after v285.down the CHECK still accepts 'reanalysis'"
    assert out["after_reapply"] == expected, (
        f"v285 after its rollback did not relabel the archive row again: {out['after_reapply']}"
    )


@pytest.mark.parametrize("model,source", [("era5", "reanalysis"), ("best_match", "model_archive")])
def test_v304_worker_persists_rain_identity_without_upgrading_legacy_rows(
    monkeypatch, model, source
):
    async def run():
        async with _World(monkeypatch, archive_rain=2.0, archive_model=model) as w:
            field = await w.field(elevation=1000.0)
            today = _today()
            await w.ledger(
                field,
                today - dt.timedelta(days=2),
                depletion_mm=20.0,
                rain_source="reanalysis",
                created_by="water-balance-auto",
                decision="auto:irrigation_unobserved",
            )
            await w.ledger(
                field,
                today - dt.timedelta(days=1),
                depletion_mm=20.0,
                rain_source="forecast",
                rain_mm=10.0,
                etc_mm=6.0,
                irrigation_mm=0.0,
                taw_mm=120.0,
                raw_mm=60.0,
                created_by="water-balance-auto",
                decision="auto:irrigation_unobserved",
            )
            await w.workers.run_water_ledger_once(w.pool)
            old = await w.row(field, today - dt.timedelta(days=2))
            corrected = await w.row(field, today - dt.timedelta(days=1))
            current = await w.row(field, today)
            assert old["rain_provenance"] is None
            assert corrected["rain_source"] == source
            assert json.loads(corrected["rain_provenance"])["model"] == model
            assert (
                json.loads(corrected["rain_provenance"])["source_snapshot_id"]
                == "archive-test-snapshot"
            )
            assert current["rain_source"] == "forecast"
            assert (
                json.loads(current["rain_provenance"])["source_snapshot_id"]
                == "forecast-test-snapshot"
            )

    asyncio.run(run())


def test_v304_migration_keeps_history_and_refuses_lossy_rollback():
    """Dedicated temporary schema: no production table or existing test rows are rewritten."""

    async def run():
        admin = await asyncpg.connect(ADMIN_DSN)
        schema = f"rain_provenance_{uuid.uuid4().hex[:12]}"
        try:
            await admin.execute(f'CREATE SCHEMA "{schema}"; SET search_path TO "{schema}"')
            await admin.execute(
                "CREATE TABLE water_ledger (field_id text, rain_mm double precision, rain_source text)"
            )
            await admin.execute("INSERT INTO water_ledger VALUES ('legacy', 3.0, 'reanalysis')")
            await admin.execute(UP_304.read_text(encoding="utf-8"))
            await admin.execute(UP_304.read_text(encoding="utf-8"))
            old = await admin.fetchrow("SELECT * FROM water_ledger WHERE field_id='legacy'")
            assert old["rain_source"] == "reanalysis" and old["rain_provenance"] is None
            with pytest.raises(asyncpg.CheckViolationError):
                await admin.execute(
                    "INSERT INTO water_ledger VALUES ('bad-json', 0, 'forecast', '[]'::jsonb)"
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await admin.execute(
                    "INSERT INTO water_ledger VALUES ('bad-source', 0, 'guess', NULL)"
                )
            await admin.execute(
                "INSERT INTO water_ledger VALUES ('new', 2, 'model_archive', $1::jsonb)",
                json.dumps(
                    {"schema_version": 1, "source": "open-meteo-archive", "model": "best_match"}
                ),
            )
            with pytest.raises(asyncpg.exceptions.RaiseError, match="rollback refused"):
                await admin.execute(DOWN_304.read_text(encoding="utf-8"))
            await admin.execute("ROLLBACK")
            assert await admin.fetchval("SELECT count(*) FROM water_ledger") == 2
            await admin.execute("DELETE FROM water_ledger WHERE field_id='new'")
            await admin.execute(DOWN_304.read_text(encoding="utf-8"))
            await admin.execute(DOWN_304.read_text(encoding="utf-8"))
            assert (
                await admin.fetchval("SELECT rain_source FROM water_ledger WHERE field_id='legacy'")
                == "reanalysis"
            )
            await admin.execute(UP_304.read_text(encoding="utf-8"))
            assert (
                await admin.fetchval(
                    "SELECT rain_provenance FROM water_ledger WHERE field_id='legacy'"
                )
                is None
            )
        finally:
            await admin.execute("ROLLBACK")
            await admin.execute("SET search_path TO public")
            await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await admin.close()

    asyncio.run(run())
