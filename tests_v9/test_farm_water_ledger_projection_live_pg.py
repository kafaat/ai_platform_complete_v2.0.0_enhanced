"""W1-13 (finding water-5, manual part) — measured farm water reaches the daily water ledger, live PG.

Water a farmer measured in the farm operations ledger never reached ``water_ledger``: the FAO-56
balance read the day as "no irrigation recorded" and recommended watering a watered field.
Measured here on the migrated schema, with the real farm-ledger router under a NOSUPERUSER /
NOBYPASSRLS role and the real water-balance worker (only the weather service is stubbed):

1. acceptance: a 500 m3 metered water record on a completed operation on a 1 ha field writes
   50 mm of irrigation on that day, with ``irrigation_source='farm_ledger'``, the reporter, and
   the day left to the worker;
2. the worker then keeps that figure and computes the balance around it (W0-13 report path);
3. a second record on the same day makes the day's sum, never the same water twice;
4. nothing is projected, and the response says why, for planned work, a record without a volume,
   a field without an area, or a day a person's full entry owns;
5. a person's report written over a projection clears the source;
6. another tenant's operation on the field is 404 and changes nothing;
7. two overlapping operations on the same field and day never lose water (advisory lock);
8. a past day says its balance is not recomputed; actual work is dated by the ledger timezone;
9. a row the projection opens on a day the worker never computed does not break the chain;
10. a later record of unknown volume withdraws the earlier measured sum;
11. a person's report of the day's water is not replaced by the farm sum.

Run: ``TEST_DATABASE_ADMIN_URL=… TEST_DATABASE_URL=… pytest -m integration <this file>``.
"""

from __future__ import annotations

import datetime as _dt
import os
import sys
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests_v9.platform_test_login import create_platform_test_login

pytestmark = [pytest.mark.integration]

_CERTIFICATION_REQUIRED = os.getenv("FARM_WATER_LEDGER_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg", reason="asyncpg is not installed")

_ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or ""
_APP_DSN = os.getenv("TEST_DATABASE_URL") or ""
if not (_ADMIN_DSN and _APP_DSN) and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        "FARM_WATER_LEDGER_CERTIFICATION_REQUIRED=1 without TEST_DATABASE_ADMIN_URL and "
        "TEST_DATABASE_URL: the job claims a certification with no database to certify on."
    )
pytestmark.append(
    pytest.mark.skipif(
        not (_ADMIN_DSN and _APP_DSN),
        reason="needs TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL (live DB, restricted role)",
    )
)

_PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"


def _ledger_zone_where_it_is_midday(now: _dt.datetime) -> str:
    """A fixed-offset zone in which ``now`` is between 12:00 and 13:00 local time.

    The test, the projection, the reconcile and the worker each read the clock and date the day
    in the ledger timezone. Under UTC a run seeded at 00:01Z had its observations at 23:59Z the
    day before, so the reconcile dated it to the 19th while the test wrote the person's entry on
    the 20th (CI on #1923, 613a8628). Noon local keeps every clock read of the module run on the
    same ledger day for at least eleven hours either side. Etc/GMT signs are inverted (Etc/GMT-3 is UTC+3).
    """
    offset = 12 - now.astimezone(_dt.UTC).hour  # -11 .. +12, all of them real Etc/GMT zones
    zone = f"Etc/GMT{-offset:+d}"
    local = now.astimezone(ZoneInfo(zone))
    assert local.hour == 12, (zone, local)
    return zone


# The projection and the worker both date the day by the ledger timezone; a zone in which the
# module starts at noon keeps the test's own calendar day (``_today``) and theirs the same.
_MODULE_START = _dt.datetime.now(_dt.UTC)
_TZ = _ledger_zone_where_it_is_midday(_MODULE_START)
_ET0_MM = 6.0


def _platform():
    if str(_PLATFORM) not in sys.path:
        sys.path.insert(0, str(_PLATFORM))
    import api.main as main
    from api import phase_runtime_workers, weather_service_client
    from api.routers import farm_operations_ledger, water_ledger

    return main, farm_operations_ledger, water_ledger, phase_runtime_workers, weather_service_client


def _user(tenant: str, user_id: str):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(user_id=user_id, tenant_id=tenant, role=UserRole.MANAGER, name_ar="مدير")


def _today() -> _dt.date:
    return _dt.datetime.now(ZoneInfo(_TZ)).date()


class Live:
    """Admin connection for seeding, measuring and the worker; a restricted pool for the routers."""

    def __init__(self, monkeypatch, *, area_ha: float | None = 1.0):
        self.mp = monkeypatch
        self.area_ha = area_ha
        self.tenant = str(uuid.uuid4())
        self.other_tenant = str(uuid.uuid4())
        self.field_id = f"fw-ledger-{uuid.uuid4().hex[:10]}"
        self.season_id = f"fw-season-{uuid.uuid4().hex[:10]}"
        self.farmer = f"u-farmer-{uuid.uuid4().hex[:6]}"

    async def __aenter__(self):
        main, self.ops, self.ledger_router, self.workers, weather = _platform()
        self.admin = await asyncpg.connect(_ADMIN_DSN)
        self.admin_pool = await asyncpg.create_pool(_ADMIN_DSN, min_size=1, max_size=2)
        app_dsn, self.cleanup_login = await create_platform_test_login(_APP_DSN)
        self.app_pool = await asyncpg.create_pool(app_dsn, min_size=1, max_size=2)
        role = await self.app_pool.fetchval("SELECT current_user")
        flags = await self.admin.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=$1", role
        )
        assert flags is not None and not flags["rolsuper"] and not flags["rolbypassrls"], (
            f"{role} bypasses RLS, so the router would not be measured under tenant isolation"
        )
        self.mp.setattr(main, "_DB_POOL", self.app_pool)
        self.mp.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")
        self.mp.setenv("WATER_LEDGER_AUTO_ENABLED", "1")
        self.mp.setenv("WATER_LEDGER_TIMEZONE", _TZ)
        self.mp.delenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", raising=False)

        async def forecast(lat, lon, days=2):
            return {
                "days": [
                    {
                        "date": _today().isoformat(),
                        "temp_max_c": 33.0,
                        "temp_min_c": 19.0,
                        "precipitation_mm": 0.0,
                    }
                ]
            }

        async def et0_product(**_kw):
            return {
                "et0_mm": _ET0_MM,
                "method": "fao56_penman_monteith",
                "quality_status": "validated",
            }

        self.mp.setattr(weather, "get_weather_forecast", forecast)
        self.mp.setattr(weather, "get_et0_product", et0_product)
        await self.admin.execute(
            "INSERT INTO fields (field_id, name, tenant_id, lat, lon, crop, elevation_m, area_ha)"
            " VALUES ($1, $1, $2::uuid, 15.35, 44.2, 'wheat', 2250, $3)",
            self.field_id,
            self.tenant,
            self.area_ha,
        )
        await self.admin.execute(
            "INSERT INTO seasons (season_id, tenant_id, field_id, crops, sowing_date, status)"
            " VALUES ($1, $2::uuid, $3, '[\"wheat\"]'::jsonb, $4, 'active')",
            self.season_id,
            self.tenant,
            self.field_id,
            _today() - _dt.timedelta(days=40),
        )
        # Yesterday's computed balance, so today's entry is not a bootstrap from field capacity.
        await self.admin.execute(
            "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, decision,"
            " confidence, created_by) VALUES ($1::uuid, $2, $3, 30.0, 'auto:daily_balance', 0.7,"
            " 'water-balance-auto')",
            self.tenant,
            self.field_id,
            _today() - _dt.timedelta(days=1),
        )
        return self

    async def __aexit__(self, *exc):
        try:
            async with self.admin.transaction():
                await self.admin.execute("SET LOCAL session_replication_role = replica")
                for table in (
                    "irrigation_water_ledger_reconciliations",
                    "canonical_as_applied_irrigation_truths",
                    "as_applied_irrigation_observations",
                    "as_applied_irrigation_receipts",
                    "as_applied_irrigation_runs",
                    "farm_water_records",
                    "farm_operation_ledger",
                    "water_ledger",
                    "seasons",
                    "fields",
                ):
                    await self.admin.execute(
                        f"DELETE FROM {table} WHERE tenant_id = ANY($1::uuid[])",
                        [self.tenant, self.other_tenant],
                    )
        finally:
            await self.app_pool.close()
            await self.cleanup_login()
            await self.admin_pool.close()
            await self.admin.close()

    async def operation(
        self,
        *,
        volume_m3: float | None = 500.0,
        hours: float | None = 3.0,
        status: str = "completed",
        tenant: str | None = None,
    ) -> dict:
        """The farm operations form: an irrigation operation with its water record."""
        req = self.ops.OperationLedgerIn(
            operation_date=_today(),
            operation_type="irrigation",
            field_id=self.field_id,
            status=status,
            water=self.ops.WaterRecordIn(
                well_id="well-1",
                hours_operated=hours,
                water_volume_m3=volume_m3,
                measurement_method="meter" if volume_m3 is not None else None,
            ),
        )
        return await self.ops.create_operation_ledger_record(
            req=req, user=_user(tenant or self.tenant, self.farmer), idem=None
        )

    async def worker(self) -> None:
        await self.workers.run_water_ledger_once(self.admin_pool)

    async def today_row(self):
        return await self.admin.fetchrow(
            "SELECT * FROM water_ledger WHERE field_id=$1 AND ledger_date=$2",
            self.field_id,
            _today(),
        )


# Moments around the failure: the seeded run reaches back 22 minutes before the clock read.
_MIDNIGHT = _dt.datetime(2026, 12, 20, tzinfo=_dt.UTC)
_CLOCKS = {
    "utc-midnight": _MIDNIGHT,
    "just-past-utc-midnight": _MIDNIGHT + _dt.timedelta(minutes=1, seconds=47),
    "utc-noon": _MIDNIGHT + _dt.timedelta(hours=12),
    "just-before-utc-midnight": _MIDNIGHT - _dt.timedelta(seconds=13),
    # every UTC hour: at 00:00 and 12:00 a sign-flipped offset also lands on local noon
    **{f"utc-{h:02d}:30": _MIDNIGHT + _dt.timedelta(hours=h, minutes=30) for h in range(24)},
}


@pytest.mark.parametrize("now", list(_CLOCKS.values()), ids=list(_CLOCKS))
def test_a_seeded_run_and_the_tests_day_share_one_ledger_day(now):
    zone = ZoneInfo(_ledger_zone_where_it_is_midday(now))
    run_starts = now - _dt.timedelta(minutes=22)
    hours_later = now + _dt.timedelta(hours=11)
    assert run_starts.astimezone(zone).date() == now.astimezone(zone).date()
    assert hours_later.astimezone(zone).date() == now.astimezone(zone).date()
    assert now.astimezone(zone).hour == 12, (zone, now)


def test_the_module_dates_its_days_in_the_midday_zone():
    """Every clock read in the module uses ``_TZ``; a module back on "UTC" fails only at midnight
    (lab receipt 1949-v1, M03), so the zone itself is held here."""
    assert _TZ == _ledger_zone_where_it_is_midday(_MODULE_START)
    assert _MODULE_START.astimezone(ZoneInfo(_TZ)).hour == 12


async def test_500_m3_on_one_hectare_is_50_mm_of_irrigation_with_its_source(monkeypatch):
    async with Live(monkeypatch) as live:
        assert await live.today_row() is None, "the fixture must start without a ledger day"
        out = await live.operation(volume_m3=500.0)
        assert out["persisted"] is True, out
        projection = out.get("water_ledger")
        assert projection is not None and projection["status"] == "projected", (
            f"the response must say the water reached the ledger: {out}"
        )
        assert projection["irrigation_mm"] == pytest.approx(50.0), projection
        assert projection["source"] == "farm_ledger", projection

        row = await live.today_row()
        assert row is not None, "the measured farm water never reached the daily water ledger"
        assert row["irrigation_mm"] == pytest.approx(50.0), (
            f"500 m3 on 1 ha must be 50 mm in the ledger: {dict(row)}"
        )
        assert row["irrigation_source"] == "farm_ledger", f"source not recorded: {dict(row)}"
        assert row["irrigation_reported_by"] == live.farmer, (
            f"the reporter is what makes the worker keep the figure (W0-13): {dict(row)}"
        )
        assert row["created_by"] == "water-balance-auto", (
            f"the day stays the worker's, so the balance is still computed: {dict(row)}"
        )
        assert row["et0_mm"] is None and row["depletion_mm"] is None, (
            f"the projection must not invent a balance: {dict(row)}"
        )


async def test_the_worker_keeps_the_projected_water_and_computes_the_balance_around_it(
    monkeypatch,
):
    async with Live(monkeypatch, area_ha=2.5) as live:
        out = await live.operation(volume_m3=250.0)  # 250 m3 on 2.5 ha = 10 mm
        assert out["water_ledger"]["irrigation_mm"] == pytest.approx(10.0), out
        await live.worker()
        row = await live.today_row()
        assert row["et0_mm"] == _ET0_MM, f"the worker must compute a projected day: {dict(row)}"
        assert row["irrigation_mm"] == pytest.approx(10.0), (
            f"the worker overwrote the farm ledger's water with irrigation_runs: {dict(row)}"
        )
        assert row["irrigation_source"] == "farm_ledger", dict(row)
        assert "irrigation_unobserved" not in row["decision"], (
            f"a day with measured farm water is not unobserved: {row['decision']}"
        )
        etc = float(row["etc_mm"])
        assert row["depletion_mm"] == pytest.approx(max(30.0 + etc - 10.0, 0.0), abs=0.01), (
            f"depletion must be yesterday's 30 mm + ETc - the farm ledger's 10 mm: {dict(row)}"
        )


async def test_a_second_record_on_the_same_day_makes_the_days_sum(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.operation(volume_m3=500.0)
        out = await live.operation(volume_m3=250.0)
        assert out["water_ledger"]["irrigation_mm"] == pytest.approx(75.0), out
        row = await live.today_row()
        assert row["irrigation_mm"] == pytest.approx(75.0), (
            f"two records (500 + 250 m3 on 1 ha) must make 75 mm, counted once each: {dict(row)}"
        )


async def test_overlapping_operations_on_the_same_day_never_lose_water(monkeypatch):
    """Two operation POSTs whose transactions overlap: both records are stored (uncommitted)
    before either projects. Without the advisory lock each sums only its own record and the
    later upsert replaces the earlier figure (750 m3 recorded, 25 mm in the ledger)."""
    import asyncio

    async with Live(monkeypatch) as live:
        real = live.ops.project_farm_water_to_ledger
        arrived = 0
        both_stored = asyncio.Event()

        async def after_both_records_are_stored(conn, **kw):
            nonlocal arrived
            arrived += 1
            if arrived == 2:
                both_stored.set()
            await asyncio.wait_for(both_stored.wait(), timeout=30)
            return await real(conn, **kw)

        monkeypatch.setattr(live.ops, "project_farm_water_to_ledger", after_both_records_are_stored)
        outs = await asyncio.wait_for(
            asyncio.gather(live.operation(volume_m3=500.0), live.operation(volume_m3=250.0)),
            timeout=60,
        )
        assert all(o["water_ledger"]["status"] == "projected" for o in outs), outs
        recorded = await live.admin.fetchval(
            "SELECT SUM(water_volume_m3) FROM farm_water_records WHERE field_id=$1",
            live.field_id,
        )
        assert float(recorded) == pytest.approx(750.0), f"both records must be stored: {recorded}"
        row = await live.today_row()
        assert row["irrigation_mm"] == pytest.approx(75.0), (
            f"overlapping projections lost water: 750 m3 on 1 ha recorded, ledger "
            f"{row['irrigation_mm']} mm (must be 75): {dict(row)}"
        )
        first, second = sorted(o["water_ledger"]["irrigation_mm"] for o in outs)
        assert first in (pytest.approx(25.0), pytest.approx(50.0)), (
            f"whichever projection takes the lock first sees its own record only: {outs}"
        )
        assert second == pytest.approx(75.0), (
            f"the projection that waited on the lock must see the earlier commit: {outs}"
        )


async def test_a_past_day_says_its_balance_is_not_recomputed(monkeypatch):
    async with Live(monkeypatch) as live:
        yesterday = _today() - _dt.timedelta(days=1)
        req = live.ops.OperationLedgerIn(
            operation_date=yesterday,
            operation_type="irrigation",
            field_id=live.field_id,
            water=live.ops.WaterRecordIn(
                well_id="well-1", water_volume_m3=500.0, measurement_method="meter"
            ),
        )
        out = await live.ops.create_operation_ledger_record(
            req=req, user=_user(live.tenant, live.farmer), idem=None
        )
        projection = out["water_ledger"]
        assert projection["status"] == "projected", projection
        assert projection["balance_recomputed"] is False, (
            f"a past day's balance chain is not recomputed, and the response must say so: "
            f"{projection}"
        )
        assert projection["reason"] == "past_day_balance_not_recomputed", projection
        today = await live.operation(volume_m3=100.0)
        assert "balance_recomputed" not in today["water_ledger"], (
            f"today's figure is recomputed by the worker; no warning is due: {today}"
        )


async def test_actual_work_is_dated_by_the_ledger_timezone_not_utc(monkeypatch):
    """Etc/GMT-14 (UTC+14) is a calendar day ahead of UTC for 14 hours of every UTC day: work
    completed 'today' there is not future work, whatever the database's CURRENT_DATE says."""
    tz = "Etc/GMT-14"
    async with Live(monkeypatch) as live:
        monkeypatch.setenv("WATER_LEDGER_TIMEZONE", tz)
        local_today = _dt.datetime.now(ZoneInfo(tz)).date()
        req = live.ops.OperationLedgerIn(
            operation_date=local_today,
            operation_type="irrigation",
            field_id=live.field_id,
            water=live.ops.WaterRecordIn(
                well_id="well-1", water_volume_m3=500.0, measurement_method="meter"
            ),
        )
        out = await live.ops.create_operation_ledger_record(
            req=req, user=_user(live.tenant, live.farmer), idem=None
        )
        assert out["water_ledger"]["status"] == "projected", (
            f"work completed on the ledger's local day was skipped as future work: {out}"
        )
        assert out["water_ledger"]["irrigation_mm"] == pytest.approx(50.0), out


async def test_planned_work_is_not_applied_water(monkeypatch):
    async with Live(monkeypatch) as live:
        out = await live.operation(volume_m3=500.0, status="planned")
        assert out["water_ledger"] == {
            "ledger_date": _today().isoformat(),
            "source": "farm_ledger",
            "status": "skipped",
            "reason": "no_completed_water_record",
        }, out
        assert await live.today_row() is None, "planned water must not reach the ledger"


async def test_a_record_without_a_volume_is_not_read_as_zero(monkeypatch):
    async with Live(monkeypatch) as live:
        out = await live.operation(volume_m3=None, hours=2.0)
        assert out["water_ledger"]["reason"] == "unmeasured_water_record", out
        assert "withdrawn_projection" not in out["water_ledger"], (
            f"there was no earlier projection to withdraw: {out}"
        )
        assert await live.today_row() is None, (
            "a record of unknown volume must not reach the ledger as a made-up amount"
        )


async def test_a_later_unmeasured_record_withdraws_the_earlier_measured_sum(monkeypatch):
    """The 50 mm projected from the first record is no longer the day's total once a record of
    unknown volume arrives: left in place it would stay the 'measured' figure the worker keeps."""
    async with Live(monkeypatch) as live:
        await live.operation(volume_m3=500.0)
        out = await live.operation(volume_m3=None, hours=2.0)
        assert out["water_ledger"]["reason"] == "unmeasured_water_record", out
        assert out["water_ledger"].get("withdrawn_projection") is True, (
            f"the response must say the earlier figure was withdrawn: {out}"
        )
        row = await live.today_row()
        assert (row["irrigation_mm"], row["irrigation_reported_by"], row["irrigation_source"]) == (
            None,
            None,
            None,
        ), f"the stale measured sum stayed in the ledger as the day's total: {dict(row)}"
        await live.worker()
        row = await live.today_row()
        assert row["et0_mm"] == _ET0_MM, f"the worker must still compute the day: {dict(row)}"
        assert "irrigation_unobserved" in row["decision"], (
            f"with the farm figure withdrawn and no irrigation run, the day's water is unknown, "
            f"not 50 mm: {row['decision']} / {dict(row)}"
        )
        assert float(row["irrigation_mm"]) == 0.0, (
            f"the worker must not keep the withdrawn 50 mm: {dict(row)}"
        )


async def test_a_full_entry_takes_a_day_whose_projection_was_withdrawn(monkeypatch):
    """The withdrawal leaves the worker's uncomputed row with no reporter; a person's full entry
    must still take that day, as it would take a new one, so the worker leaves it alone."""
    async with Live(monkeypatch) as live:
        await live.operation(volume_m3=500.0)
        await live.operation(volume_m3=None, hours=2.0)
        req = live.ledger_router.WaterLedgerUpsertRequest(
            ledger_date=_today().isoformat(), et0_mm=5.0, depletion_mm=20.0, irrigation_mm=4.0
        )
        await live.ledger_router.upsert_water_ledger(
            req=req, field_id=live.field_id, user=_user(live.tenant, "u-agronomist")
        )
        row = await live.today_row()
        assert row["created_by"] == "u-agronomist", (
            f"a person's full entry on an uncomputed day must own it: {dict(row)}"
        )
        await live.worker()
        after = await live.today_row()
        assert (after["et0_mm"], after["depletion_mm"]) == (5.0, 20.0), (
            f"the worker wrote over a person's full entry: {dict(after)}"
        )


async def test_a_persons_report_is_not_replaced_by_the_farm_sum(monkeypatch):
    async with Live(monkeypatch) as live:
        req = live.ledger_router.WaterLedgerUpsertRequest(
            ledger_date=_today().isoformat(), irrigation_mm=12.0
        )
        await live.ledger_router.upsert_water_ledger(
            req=req, field_id=live.field_id, user=_user(live.tenant, "u-reporter")
        )
        before = dict(await live.today_row())
        out = await live.operation(volume_m3=500.0)
        assert out["persisted"] is True, out
        assert out["water_ledger"]["status"] == "skipped", out
        assert out["water_ledger"]["reason"] == "day_reported_by_person", out
        after = dict(await live.today_row())
        assert after == before, (
            f"the farm sum replaced a person's report and its reporter: {before} -> {after}"
        )


async def test_a_past_day_projection_never_breaks_the_balance_chain(monkeypatch):
    """A record for a day the worker never computed opens a row with the water and no balance.
    The worker must not take that row as the prior day (it would restart from field capacity):
    the prior balance stays the last computed day, and the row's water counts on its own day."""
    async with Live(monkeypatch) as live:
        today = _today()
        yesterday = today - _dt.timedelta(days=1)
        await live.admin.execute(
            "UPDATE water_ledger SET ledger_date=$3 WHERE field_id=$1 AND ledger_date=$2",
            live.field_id,
            yesterday,
            today - _dt.timedelta(days=2),
        )
        req = live.ops.OperationLedgerIn(
            operation_date=yesterday,
            operation_type="irrigation",
            field_id=live.field_id,
            water=live.ops.WaterRecordIn(
                well_id="well-1", water_volume_m3=100.0, measurement_method="meter"
            ),
        )
        out = await live.ops.create_operation_ledger_record(
            req=req, user=_user(live.tenant, live.farmer), idem=None
        )
        assert out["water_ledger"]["status"] == "projected", out
        gap_row = await live.admin.fetchrow(
            "SELECT depletion_mm, irrigation_mm FROM water_ledger"
            " WHERE field_id=$1 AND ledger_date=$2",
            live.field_id,
            yesterday,
        )
        assert gap_row["depletion_mm"] is None and gap_row["irrigation_mm"] == 10.0, dict(gap_row)
        await live.worker()
        row = await live.today_row()
        assert row is not None and row["et0_mm"] == _ET0_MM, "the worker must compute today"
        assert "bootstrap_assumed_field_capacity" not in row["decision"], (
            f"the balance-less row was read as the prior day and the chain restarted from field "
            f"capacity: {row['decision']}"
        )
        assert "missing_days_consumption_estimated" in row["decision"], row["decision"]
        assert "missing_days_irrigation_unobserved" not in row["decision"], (
            f"the skipped day's projected water is measured, not unobserved: {row['decision']}"
        )
        etc = float(row["etc_mm"])
        expected = max(max(30.0 + etc - 10.0, 0.0) + etc, 0.0)
        assert row["depletion_mm"] == pytest.approx(expected, abs=0.01), (
            f"depletion must be the last balance (30) + two days of ETc - the skipped day's "
            f"10 mm: {dict(row)}"
        )


async def test_a_prior_balance_with_null_writer_and_decision_is_still_the_prior_day(monkeypatch):
    """Review of #1500: created_by and decision are nullable (v98). A recorded balance with both
    NULL must stay the prior day; a NULL-unsafe predicate dropped it and restarted the chain."""
    async with Live(monkeypatch) as live:
        yesterday = _today() - _dt.timedelta(days=1)
        updated = await live.admin.execute(
            "UPDATE water_ledger SET created_by=NULL, decision=NULL"
            " WHERE field_id=$1 AND ledger_date=$2 AND depletion_mm IS NOT NULL",
            live.field_id,
            yesterday,
        )
        assert updated == "UPDATE 1", f"the fixture's prior balance is missing: {updated}"
        await live.worker()
        row = await live.today_row()
        assert row is not None and row["et0_mm"] == _ET0_MM, "the worker must compute today"
        assert "bootstrap_assumed_field_capacity" not in row["decision"], (
            f"the prior balance with NULL writer/decision was skipped: {row['decision']}"
        )


async def test_a_field_without_an_area_gets_no_invented_depth(monkeypatch):
    async with Live(monkeypatch, area_ha=None) as live:
        out = await live.operation(volume_m3=500.0)
        assert out["water_ledger"]["status"] == "skipped", out
        assert out["water_ledger"]["reason"] == "field_area_unknown", out
        assert await live.today_row() is None, "no area, no depth: nothing must be written"


async def test_a_persons_full_entry_keeps_its_day(monkeypatch):
    async with Live(monkeypatch) as live:
        req = live.ledger_router.WaterLedgerUpsertRequest(
            ledger_date=_today().isoformat(), et0_mm=5.0, depletion_mm=20.0, irrigation_mm=4.0
        )
        await live.ledger_router.upsert_water_ledger(
            req=req, field_id=live.field_id, user=_user(live.tenant, "u-agronomist")
        )
        before = dict(await live.today_row())
        out = await live.operation(volume_m3=500.0)
        assert out["persisted"] is True, out
        assert out["water_ledger"]["reason"] == "day_owned_by_another_writer", out
        assert dict(await live.today_row()) == before, (
            "the projection wrote over a day a person's full entry owns"
        )


async def test_a_persons_report_over_a_projection_clears_the_source(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.operation(volume_m3=500.0)
        req = live.ledger_router.WaterLedgerUpsertRequest(
            ledger_date=_today().isoformat(), irrigation_mm=12.0
        )
        await live.ledger_router.upsert_water_ledger(
            req=req, field_id=live.field_id, user=_user(live.tenant, live.farmer)
        )
        row = await live.today_row()
        assert (row["irrigation_mm"], row["irrigation_source"]) == (12.0, None), (
            f"the farm_ledger label must not stay on a figure the farm ledger did not write: "
            f"{dict(row)}"
        )


async def test_another_tenants_operation_is_404_and_changes_nothing(monkeypatch):
    from fastapi import HTTPException

    async with Live(monkeypatch) as live:
        await live.operation(volume_m3=500.0)
        before = dict(await live.today_row())
        with pytest.raises(HTTPException) as caught:
            await live.operation(volume_m3=9000.0, tenant=live.other_tenant)
        assert caught.value.status_code == 404, caught.value.detail
        assert dict(await live.today_row()) == before, "a foreign operation changed the ledger"
        foreign = await live.admin.fetchval(
            "SELECT count(*) FROM farm_water_records WHERE tenant_id=$1::uuid", live.other_tenant
        )
        assert foreign == 0, "the foreign operation's water record was stored"


# ── verified as-applied water: infiltrated depth, reported on the worker's day ──


async def _book_verified(live, *, gross_mm: float, efficiency_pct: float | None, days_ago=0):
    from api.irrigation_closed_loop_runtime import book_verified_irrigation

    await live.admin.execute(
        "UPDATE fields SET irrigation_efficiency_pct=$2 WHERE field_id=$1",
        live.field_id,
        efficiency_pct,
    )
    async with live.app_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", live.tenant)
            return await book_verified_irrigation(
                conn,
                field_id=live.field_id,
                observed_at=_dt.datetime.now(_dt.UTC) - _dt.timedelta(days=days_ago),
                gross_depth_mm=gross_mm,
                reporter="as_applied:" + "a" * 64,
            )


async def test_verified_water_is_infiltrated_depth_and_the_worker_keeps_the_day(monkeypatch):
    """Net 10 mm at 70 % efficiency is 14.29 mm gross. The as-applied writers subtracted the
    gross depth and took the day (created_by='as_applied:…'), so the worker skipped its ETc.
    Now 10 mm enters the balance as a reported irrigation and the worker computes the day."""
    async with Live(monkeypatch) as live:
        # A later-dated row must not be read as the balance before the irrigation.
        await live.admin.execute(
            "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm, decision,"
            " created_by) VALUES ($1::uuid, $2, $3, 99.0, 'auto:daily_balance',"
            " 'water-balance-auto')",
            live.tenant,
            live.field_id,
            _today() + _dt.timedelta(days=1),
        )
        out = await _book_verified(live, gross_mm=10.0 / 0.7, efficiency_pct=70.0)
        assert out["ledger_booked"] is True, out
        assert out["infiltrated_depth_mm"] == pytest.approx(10.0)
        assert out["depletion_before_mm"] == pytest.approx(30.0), out
        assert out["depletion_after_mm"] == pytest.approx(20.0), out
        assert out["balance_recomputed_by_worker"] is True, out
        assert (out["ledger_recomputed_dates"], out["ledger_chain_stale_from"]) == ([], None)
        row = await live.today_row()
        assert row["irrigation_mm"] == pytest.approx(10.0), dict(row)
        assert row["created_by"] == "water-balance-auto", dict(row)
        assert row["irrigation_reported_by"].startswith("as_applied:"), dict(row)
        await live.worker()
        row = await live.today_row()
        assert row["et0_mm"] == _ET0_MM, f"the worker must still compute the day: {dict(row)}"
        etc = float(row["etc_mm"])
        assert row["depletion_mm"] == pytest.approx(max(30.0 + etc - 10.0, 0.0), abs=0.01)
        # A second verified run the same day adds to the day's verified figure.
        again = await _book_verified(live, gross_mm=5.0 / 0.7, efficiency_pct=70.0)
        assert again["ledger_booked"] is True
        assert (await live.today_row())["irrigation_mm"] == pytest.approx(15.0)


async def test_verified_water_without_efficiency_does_not_enter_the_balance(monkeypatch):
    async with Live(monkeypatch) as live:
        out = await _book_verified(live, gross_mm=14.0, efficiency_pct=None)
        assert out["ledger_booked"] is False and out["infiltrated_depth_mm"] is None, out
        assert await live.today_row() is None


async def test_verified_water_leaves_a_persons_report_alone(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.admin.execute(
            "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, irrigation_mm, created_by,"
            " irrigation_reported_by) VALUES ($1::uuid, $2, $3, 25.0, 'water-balance-auto', $4)",
            live.tenant,
            live.field_id,
            _today(),
            live.farmer,
        )
        out = await _book_verified(live, gross_mm=14.0, efficiency_pct=70.0)
        assert out["ledger_booked"] is False, out
        row = await live.today_row()
        assert row["irrigation_mm"] == pytest.approx(25.0) and row["irrigation_reported_by"] == (
            live.farmer
        )


# ── closed loop: verified water that was not booked stays retryable, and is booked once ──

_DIGEST = "a" * 64


async def _seed_as_applied_run(live) -> str:
    """A measured run: 50 l/s for 20 min over 5 ha is 1.2 mm gross, fully covered."""
    run_id = str(uuid.uuid4())
    controller = str(uuid.uuid4())
    now = _dt.datetime.now(_dt.UTC)
    await live.admin.execute(
        "INSERT INTO as_applied_irrigation_runs (id, tenant_id, field_id, season_id, machine_id,"
        " controller_id, decision_id, authorization_id, execution_plan_id, plan_digest,"
        " planned_depth_mm, planned_volume_m3, planned_area_ha, irrigation_capability_digest,"
        " commissioning_certification_digest, decision_content_digest, planned_start_at,"
        " planned_end_at) VALUES ($1::uuid, $2::uuid, $3, $4, $5::uuid, $6::uuid, 'dec-1',"
        " 'auth-1', $7, $8, 1.2, 60.0, 5.0, $8, $8, $8, $9, $10)",
        run_id,
        live.tenant,
        live.field_id,
        live.season_id,
        str(uuid.uuid4()),
        controller,
        f"plan-{run_id[:8]}",
        _DIGEST,
        now - _dt.timedelta(minutes=20),
        now - _dt.timedelta(minutes=5),
    )
    for seq, (state, minutes) in enumerate((("running", 22), ("completed", 2))):
        await live.admin.execute(
            "INSERT INTO as_applied_irrigation_receipts (tenant_id, run_id, controller_id,"
            " receipt_id, state, sequence_number, observed_at, controller_command_digest,"
            " payload_digest, receipt_digest) VALUES ($1::uuid, $2::uuid, $3::uuid, $4, $5, $6,"
            " $7, $8, $8, $9)",
            live.tenant,
            run_id,
            controller,
            f"r{seq}-{run_id[:8]}",
            state,
            seq,
            now - _dt.timedelta(minutes=minutes),
            _DIGEST,
            uuid.uuid4().hex * 2,
        )
    observations = [
        ("flow", 50.0, "lps"),
        ("pressure", 2.5, "bar"),
        ("runtime", 20.0, "minutes"),
        ("position", 0.0, "percent"),
        ("position", 100.0, "percent"),
    ]
    for seq, (kind, value, unit) in enumerate(observations, start=1):
        await live.admin.execute(
            "INSERT INTO as_applied_irrigation_observations (tenant_id, run_id, controller_id,"
            " observation_type, sequence_number, observed_at, value, unit, source_message_id,"
            " payload_digest, observation_digest) VALUES ($1::uuid, $2::uuid, $3::uuid, $4, $5,"
            " $6, $7, $8, $9, $10, $11)",
            live.tenant,
            run_id,
            controller,
            kind,
            seq,
            now - _dt.timedelta(minutes=7 - seq),
            value,
            unit,
            f"m{seq}-{run_id[:8]}",
            _DIGEST,
            uuid.uuid4().hex * 2,
        )
    return run_id


async def _reconcile(live, run_id: str) -> dict:
    from api.irrigation_closed_loop_runtime import reconcile_irrigation_run

    async with live.app_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", live.tenant)
            return await reconcile_irrigation_run(conn, run_id=run_id)


async def _stored_reconciliation(live, run_id: str):
    return await live.admin.fetchrow(
        "SELECT status, reconciled_at FROM irrigation_water_ledger_reconciliations"
        " WHERE run_id=$1::uuid",
        run_id,
    )


async def test_a_verified_run_is_booked_once_and_its_replay_is_a_no_op(monkeypatch):
    """The closed-loop reconcile on PostgreSQL: the truth's ISO timestamps were bound to
    TIMESTAMPTZ as strings, so asyncpg refused the run before any water was booked."""
    async with Live(monkeypatch) as live:
        await live.admin.execute(
            "UPDATE fields SET irrigation_efficiency_pct=70 WHERE field_id=$1", live.field_id
        )
        run_id = await _seed_as_applied_run(live)
        out = await _reconcile(live, run_id)
        assert out["status"] == "reconciled" and out["ledger_booked"] is True, out
        assert out["infiltrated_depth_mm"] == pytest.approx(0.84), out
        day = _dt.date.fromisoformat(out["ledger_date"])
        ledger_sql = "SELECT irrigation_mm FROM water_ledger WHERE field_id=$1 AND ledger_date=$2"
        assert await live.admin.fetchval(ledger_sql, live.field_id, day) == pytest.approx(0.84)
        truth = await live.admin.fetchrow(
            "SELECT actual_start_at, actual_end_at FROM canonical_as_applied_irrigation_truths"
            " WHERE run_id=$1::uuid",
            run_id,
        )
        assert truth["actual_start_at"] is not None and truth["actual_end_at"] is not None
        replay = await _reconcile(live, run_id)
        assert replay["idempotent_replay"] is True, replay
        assert await live.admin.fetchval(ledger_sql, live.field_id, day) == pytest.approx(0.84)


async def test_unbooked_verified_water_is_booked_once_the_efficiency_is_set(monkeypatch):
    """Measured before: without an efficiency the run was stored 'reconciled' with
    ledger_booked=False, and every later reconcile replayed that payload, so the verified
    water never reached the balance after the efficiency was set."""
    async with Live(monkeypatch) as live:
        run_id = await _seed_as_applied_run(live)
        first = await _reconcile(live, run_id)
        assert first["status"] == "persisted" and first["ledger_booked"] is False, first
        assert first["reason"] == "VERIFIED_WATER_NOT_BOOKED", first
        stored = await _stored_reconciliation(live, run_id)
        assert (stored["status"], stored["reconciled_at"]) == ("persisted", None), dict(stored)
        day = _dt.date.fromisoformat(first["ledger_date"])
        ledger_sql = "SELECT irrigation_mm FROM water_ledger WHERE field_id=$1 AND ledger_date=$2"
        assert await live.admin.fetchval(ledger_sql, live.field_id, day) is None

        await live.admin.execute(
            "UPDATE fields SET irrigation_efficiency_pct=70 WHERE field_id=$1", live.field_id
        )
        second = await _reconcile(live, run_id)
        assert second["status"] == "reconciled" and second["ledger_booked"] is True, second
        assert second["booking_retried"] is True, second
        assert second["infiltrated_depth_mm"] == pytest.approx(0.84), second
        assert "balance_recomputed_by_worker" in second, second
        assert await live.admin.fetchval(ledger_sql, live.field_id, day) == pytest.approx(0.84)
        stored = await _stored_reconciliation(live, run_id)
        assert stored["status"] == "reconciled" and stored["reconciled_at"] is not None

        # positive control: a replay of the booked run books nothing more
        third = await _reconcile(live, run_id)
        assert third["idempotent_replay"] is True and third["ledger_booked"] is True, third
        assert await live.admin.fetchval(ledger_sql, live.field_id, day) == pytest.approx(0.84)


async def test_a_run_whose_day_a_person_owns_is_not_reconciled(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.admin.execute(
            "UPDATE fields SET irrigation_efficiency_pct=70 WHERE field_id=$1", live.field_id
        )
        await live.admin.execute(
            "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, irrigation_mm, created_by,"
            " irrigation_reported_by) VALUES ($1::uuid, $2, $3, 25.0, 'water-balance-auto', $4)",
            live.tenant,
            live.field_id,
            _today(),
            live.farmer,
        )
        run_id = await _seed_as_applied_run(live)
        out = await _reconcile(live, run_id)
        assert out["status"] == "persisted" and out["ledger_booked"] is False, out
        assert (await _stored_reconciliation(live, run_id))["status"] == "persisted"
        row = await live.today_row()
        assert row["irrigation_mm"] == pytest.approx(25.0), dict(row)


# ── a verified booking on a past day reaches the stored balance ──


async def _computed_day(live, days_ago: int, *, depletion: float, decision: str, etc=5.0):
    """A day the worker computed, with what it stored (ETc, rain, TAW/RAW) to rebuild it."""
    await live.admin.execute(
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, et0_mm, kc, etc_mm, rain_mm,"
        " rain_source, irrigation_mm, depletion_mm, deficit_mm, decision, confidence, created_by,"
        " taw_mm, raw_mm) VALUES ($1::uuid, $2, $3, 5.0, 1.0, $4, 0.0, 'reanalysis', 0.0, $5,"
        " $6, $7, 0.4, 'water-balance-auto', 100.0, 50.0)",
        live.tenant,
        live.field_id,
        _today() - _dt.timedelta(days=days_ago),
        etc,
        depletion,
        max(depletion - 50.0, 0.0),
        decision,
    )


async def _day(live, days_ago: int):
    return await live.admin.fetchrow(
        "SELECT * FROM water_ledger WHERE field_id=$1 AND ledger_date=$2",
        live.field_id,
        _today() - _dt.timedelta(days=days_ago),
    )


async def _anchor_three_days_ago(live):
    # The fixture's 30 mm balance becomes the anchor three days back.
    await live.admin.execute(
        "UPDATE water_ledger SET ledger_date=$3 WHERE field_id=$1 AND ledger_date=$2",
        live.field_id,
        _today() - _dt.timedelta(days=1),
        _today() - _dt.timedelta(days=3),
    )


async def test_verified_water_on_a_past_day_is_in_that_days_balance_and_after(monkeypatch):
    """A run reconciled after midnight for an earlier day. Measured before: irrigation_mm
    changed, depletion stayed 35 / 40 and the worker started today from 40 - the 10 mm were
    lost. Now both days are rebuilt (30+5-10 = 25, 25+5 = 30) and today starts from 30."""
    async with Live(monkeypatch) as live:
        await _anchor_three_days_ago(live)
        await _computed_day(live, 2, depletion=35.0, decision="auto:irrigation_unobserved")
        await _computed_day(live, 1, depletion=40.0, decision="auto:irrigation_unobserved")
        out = await _book_verified(live, gross_mm=10.0 / 0.7, efficiency_pct=70.0, days_ago=2)
        assert out["ledger_booked"] is True, out
        two, one = _today() - _dt.timedelta(days=2), _today() - _dt.timedelta(days=1)
        assert out["ledger_recomputed_dates"] == [two.isoformat(), one.isoformat()], out
        assert out["ledger_chain_stale_from"] is None, out
        assert out["balance_recomputed_by_worker"] is False, out
        booked = await _day(live, 2)
        assert booked["irrigation_mm"] == pytest.approx(10.0), dict(booked)
        assert booked["depletion_mm"] == pytest.approx(25.0), (
            f"the booked day's balance must hold the water (30 + 5 - 10): {dict(booked)}"
        )
        assert booked["decision"] == "auto:irrigation_unobserved", (
            "one verified run is not the field's day total: an unmeasured run on the same day "
            f"keeps the depletion an upper bound: {dict(booked)}"
        )
        after = await _day(live, 1)
        assert after["depletion_mm"] == pytest.approx(30.0), (
            f"the day after must carry the corrected balance (25 + 5): {dict(after)}"
        )
        await live.worker()
        row = await live.today_row()
        etc = float(row["etc_mm"])
        assert row["depletion_mm"] == pytest.approx(30.0 + etc, abs=0.01), (
            f"today must start from the corrected yesterday (30 mm): {dict(row)}"
        )


async def test_a_past_day_that_cannot_be_rebuilt_is_marked_not_left_silent(monkeypatch):
    """The booked day's start was a skipped-day estimate: its balance cannot be rebuilt. It is
    marked with the note consumers read as 'depletion is an upper bound', and the result says
    so, instead of a stale balance read as exact."""
    async with Live(monkeypatch) as live:
        await _anchor_three_days_ago(live)
        await _computed_day(
            live, 1, depletion=40.0, decision="auto:missing_days_consumption_estimated"
        )
        out = await _book_verified(live, gross_mm=10.0 / 0.7, efficiency_pct=70.0, days_ago=1)
        assert out["ledger_booked"] is True, out
        yesterday = (_today() - _dt.timedelta(days=1)).isoformat()
        assert out["ledger_chain_stale_from"] == yesterday, out
        assert out["ledger_recomputed_dates"] == [], out
        assert any("ledger_chain_not_recomputed" in n for n in out["ledger_limitations"]), out
        row = await _day(live, 1)
        assert row["decision"] == (
            "auto:missing_days_consumption_estimated;irrigation_unknown_inherited"
        ), dict(row)
        assert row["confidence"] == pytest.approx(0.4)
        from api.water_ledger_auto import ledger_chain_applied_water_status

        assert ledger_chain_applied_water_status([dict(row)]) == "inherited_unknown"


async def test_a_past_day_the_worker_never_computed_is_counted_by_the_worker(monkeypatch):
    """No computed day follows the booked one: the worker reads it as a skipped day's
    reported water on its next run, so nothing is rebuilt and nothing is marked."""
    async with Live(monkeypatch) as live:
        await _anchor_three_days_ago(live)
        out = await _book_verified(live, gross_mm=10.0 / 0.7, efficiency_pct=70.0, days_ago=1)
        assert out["ledger_booked"] is True, out
        assert out["balance_recomputed_by_worker"] is True, out
        assert (out["ledger_recomputed_dates"], out["ledger_chain_stale_from"]) == ([], None)
        await live.worker()
        row = await live.today_row()
        etc = float(row["etc_mm"])
        # three days back 30; two skipped days (ETc each, 10 mm on yesterday); then today
        expected = max(max(max(30.0 + etc, 0.0) + etc - 10.0, 0.0) + etc, 0.0)
        assert row["depletion_mm"] == pytest.approx(expected, abs=0.01), dict(row)


async def test_a_row_rewritten_after_its_day_keeps_the_age_of_that_day(monkeypatch):
    """The advice route's newest-row query. Measured before: its age came from updated_at
    alone, so a past-day rebuild that rewrote a five-day-old newest row made it read ~0 h old
    and pass the 72 h limit. The age now runs from the end of the row's ledger day at most, and
    that day ends in the ledger's time zone, not UTC."""
    from api.irrigation_state_guard import DEFAULT_MAX_LEDGER_AGE_HOURS, fetch_latest_ledger_row

    async with Live(monkeypatch) as live:
        await live.admin.execute(
            "UPDATE water_ledger SET ledger_date=$2, updated_at=now() WHERE field_id=$1",
            live.field_id,
            _today() - _dt.timedelta(days=5),
        )
        stale = await fetch_latest_ledger_row(live.admin, live.field_id)
        assert stale["ledger_date"] == _today() - _dt.timedelta(days=5), dict(stale)
        assert float(stale["age_hours"]) > DEFAULT_MAX_LEDGER_AGE_HOURS, (
            f"a rewritten five-day-old row must still read stale: {dict(stale)}"
        )
        # the day ends at the ledger's local midnight: an Aden (UTC+3) day ends 3 h before UTC's
        monkeypatch.setenv("WATER_LEDGER_TIMEZONE", "UTC")
        utc = await fetch_latest_ledger_row(live.admin, live.field_id)
        monkeypatch.setenv("WATER_LEDGER_TIMEZONE", "Asia/Aden")
        aden = await fetch_latest_ledger_row(live.admin, live.field_id)
        assert float(aden["age_hours"]) - float(utc["age_hours"]) == pytest.approx(3.0, abs=0.01)
        # back to the ledger zone this test dates its days in (_today() is in _TZ)
        monkeypatch.setenv("WATER_LEDGER_TIMEZONE", _TZ)
        # positive control: today's row, just written, is current
        await _computed_day(live, 0, depletion=20.0, decision="auto:daily_balance")
        fresh = await fetch_latest_ledger_row(live.admin, live.field_id)
        assert fresh["ledger_date"] == _today(), dict(fresh)
        assert float(fresh["age_hours"]) < 1.0, dict(fresh)


async def test_reconciliation_http_obeys_farm_write_scope(monkeypatch):
    """The owner route must not reconcile or replay another farm's run in the same tenant."""
    import httpx
    from api import farm_scope
    from core.canonical_schemas import UserRole, UserSchema

    monkeypatch.setenv(farm_scope.FLAG, "on")
    async with Live(monkeypatch) as live:
        main, *_ = _platform()
        assert await live.admin.fetchval(
            "SELECT to_regclass('public.farm_access_grants') IS NOT NULL"
        ), "v287 is required for this farm-scope certification"
        farm = f"reconcile-{uuid.uuid4().hex[:12]}"
        await live.admin.execute(
            "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, $1)",
            farm,
            live.tenant,
        )
        try:
            await live.admin.execute(
                "UPDATE fields SET farm_id=$1, irrigation_efficiency_pct=70 WHERE field_id=$2",
                farm,
                live.field_id,
            )
            run_id = await _seed_as_applied_run(live)
            acting = {"user": _user(live.tenant, live.farmer)}
            monkeypatch.setitem(
                main.app.dependency_overrides, main.get_current_user, lambda: acting["user"]
            )
            denied = {"status": "blocked", "reason": "AS_APPLIED_RUN_NOT_FOUND"}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
                base_url="http://platform",
                timeout=60,
            ) as http:

                async def reconcile():
                    response = await http.post(
                        "/api/v1/irrigation/executions/reconcile", json={"run_id": run_id}
                    )
                    assert response.status_code == 200, response.text
                    return response.json()

                assert await reconcile() == denied
                assert await _stored_reconciliation(live, run_id) is None
                assert (
                    await live.admin.fetchval(
                        "SELECT count(*) FROM canonical_as_applied_irrigation_truths"
                        " WHERE run_id=$1::uuid",
                        run_id,
                    )
                    == 0
                )
                await live.admin.execute(
                    "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, granted_by)"
                    " VALUES ($1::uuid, $2, $3, 'test')",
                    live.tenant,
                    live.farmer,
                    farm,
                )
                result = await reconcile()
                assert result["status"] == "reconciled" and result["ledger_booked"] is True, result
                assert (await reconcile())["idempotent_replay"] is True
                await live.admin.execute(
                    "UPDATE farm_access_grants SET is_active=false"
                    " WHERE tenant_id=$1::uuid AND user_id=$2 AND farm_id=$3",
                    live.tenant,
                    live.farmer,
                    farm,
                )
                assert await reconcile() == denied
                acting["user"] = _user(live.other_tenant, live.farmer)
                assert await reconcile() == denied
                acting["user"] = _user(live.tenant, live.farmer)
                await live.admin.execute(
                    "UPDATE fields SET farm_id=NULL WHERE field_id=$1", live.field_id
                )
                # Farm-less fields are readable but not writable by non-owners under v287.
                assert await reconcile() == denied
                acting["user"] = UserSchema(
                    user_id=live.farmer,
                    tenant_id=live.tenant,
                    role=UserRole.OWNER,
                    name_ar="مالك",
                )
                assert (await reconcile())["idempotent_replay"] is True
                # Preserve the existing flag-off behavior.
                monkeypatch.setenv(farm_scope.FLAG, "off")
                acting["user"] = _user(live.tenant, live.farmer)
                assert (await reconcile())["idempotent_replay"] is True
        finally:
            await live.admin.execute(
                "DELETE FROM farm_access_grants WHERE tenant_id=$1::uuid AND farm_id=$2",
                live.tenant,
                farm,
            )
            await live.admin.execute(
                "UPDATE fields SET farm_id=NULL WHERE field_id=$1", live.field_id
            )
            await live.admin.execute(
                "DELETE FROM farms WHERE tenant_id=$1::uuid AND farm_id=$2", live.tenant, farm
            )


@pytest.fixture
async def projection_db():
    """Run real SQL on connection-local tables without touching persisted farm records."""
    if str(_PLATFORM) not in sys.path:
        sys.path.insert(0, str(_PLATFORM))
    from api.water_ledger_compute import ledger_timezone, project_farm_water_to_ledger

    conn = await asyncpg.connect(_APP_DSN)
    try:
        role = await conn.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user"
        )
        assert not role["rolsuper"] and not role["rolbypassrls"]
        async with conn.transaction():
            await conn.execute("""
                SET LOCAL search_path = pg_temp, pg_catalog;
                CREATE TEMP TABLE fields(tenant_id uuid, field_id text, area_ha float8);
                CREATE TEMP TABLE farm_operation_ledger(
                    tenant_id uuid, operation_id text, status text, operation_date date);
                CREATE TEMP TABLE farm_water_records(
                    tenant_id uuid, operation_id text, field_id text, record_date date,
                    water_record_id text, water_volume_m3 float8, measurement_method text);
                CREATE TEMP TABLE water_ledger (
                    tenant_id uuid, field_id text, ledger_date date, irrigation_mm float8,
                    created_by text, irrigation_reported_by text, irrigation_source text,
                    created_at timestamptz, updated_at timestamptz, depletion_mm float8,
                    rain_source text, rain_mm float8, etc_mm float8, decision text,
                    taw_mm float8, raw_mm float8, confidence float8, deficit_mm float8,
                    PRIMARY KEY(field_id,ledger_date));
            """)
            tenant = uuid.uuid4()
            today = await conn.fetchval("SELECT (now() AT TIME ZONE $1)::date", ledger_timezone())
            day = today - _dt.timedelta(days=2)
            await conn.execute("INSERT INTO fields VALUES ($1,'f',1)", tenant)
            await conn.execute(
                "INSERT INTO farm_operation_ledger VALUES ($1,'o','completed',$2)", tenant, day
            )
            await conn.execute(
                """INSERT INTO farm_water_records VALUES
                ($1,'o','f',$2,'one',250,'meter'), ($1,'o','f',$2,'two',250,'meter')""",
                tenant,
                day,
            )
            await conn.execute(
                """INSERT INTO water_ledger(
                tenant_id,field_id,ledger_date,created_by,irrigation_mm,depletion_mm,
                rain_source,rain_mm,etc_mm,decision,taw_mm,raw_mm,confidence)
                SELECT $1,'f',$2::date+i,'water-balance-auto',0,65+5*i,
                'reanalysis',0,5,'auto:daily_balance',100,50,0.7
                FROM generate_series(-1,1) AS i""",
                tenant,
                day,
            )

            async def project():
                return await project_farm_water_to_ledger(
                    conn,
                    tenant_id=str(tenant),
                    field_id="f",
                    record_date=day,
                    reporter="r",
                    auto_created_by="water-balance-auto",
                )

            yield conn, day, project
    finally:
        await conn.close()


@pytest.mark.parametrize("withdraw", [False, True])
async def test_past_farm_projection_and_withdrawal_revisit_the_balance(projection_db, withdraw):
    conn, day, project = projection_db
    result = await project()
    assert result["balance_recomputed"]
    assert result["depth_basis"] == "volume_over_field_area"
    assert result["infiltrated_depth_mm"] is None
    assert result["irrigation_mm"] == 50.0
    rows = await conn.fetch("SELECT depletion_mm FROM water_ledger ORDER BY ledger_date")
    assert [r["depletion_mm"] for r in rows] == [60, 15, 20]
    if withdraw:
        await conn.execute(
            "UPDATE farm_water_records SET water_volume_m3=NULL WHERE water_record_id='two'"
        )
        result = await project()
        assert result["withdrawn_projection"] is True
        assert not result["balance_recomputed"]
        assert result["ledger_chain_stale_from"] == day.isoformat()
        assert (
            await conn.fetchval("SELECT decision FROM water_ledger WHERE ledger_date=$1", day)
            == "auto:irrigation_unknown_inherited"
        )
    else:
        assert await project() == result


@pytest.mark.parametrize(
    "first,second,reason",
    [
        ("meter_net_root_zone", "meter_net_root_zone", None),
        ("meter", "meter", None),
        ("meter_net_root_zone", "meter", "mixed_water_basis"),
        ("meter_net_root_zone", "meter_gross_field", "mixed_water_basis"),
        ("meter_gross_field", "meter_gross_field", "missing_efficiency_snapshot"),
    ],
)
async def test_projection_distinguishes_meter_basis(projection_db, first, second, reason):
    conn, day, project = projection_db
    assert (await project())["status"] == "projected"
    await conn.execute(
        """UPDATE farm_water_records SET measurement_method =
        CASE WHEN water_record_id='one' THEN $1::text ELSE $2::text END""",
        first,
        second,
    )
    result = await project()
    stored = await conn.fetchval("SELECT irrigation_mm FROM water_ledger WHERE ledger_date=$1", day)
    if reason:
        assert result["reason"] == reason
        assert result["withdrawn_projection"]
        assert stored is None
    else:
        assert stored == 50
        assert result["infiltrated_depth_mm"] == (50 if first == "meter_net_root_zone" else None)
        assert result["needs_basis_review"] is (first == "meter")


@pytest.mark.parametrize("changed", ["cancelled", "negative", "missing_area"])
@pytest.mark.parametrize("withdrawn", [True, False])
async def test_unusable_projection_retracts_only_own_figure(projection_db, changed, withdrawn):
    conn, day, project = projection_db
    assert (await project())["status"] == "projected"
    if not withdrawn:
        await conn.execute(
            """UPDATE water_ledger SET irrigation_source=NULL,
            irrigation_reported_by='manual', irrigation_mm=9 WHERE ledger_date=$1""",
            day,
        )
    if changed == "cancelled":
        await conn.execute("UPDATE farm_operation_ledger SET status='cancelled'")
    elif changed == "negative":
        await conn.execute("UPDATE farm_water_records SET water_volume_m3=-1")
    else:
        await conn.execute("UPDATE fields SET area_ha=NULL")
    result = await project()
    assert result.get("withdrawn_projection", False) is withdrawn
    assert ("ledger_chain_stale_from" in result) is withdrawn
    row = await conn.fetchrow(
        "SELECT irrigation_mm,irrigation_reported_by FROM water_ledger WHERE ledger_date=$1", day
    )
    assert tuple(row) == ((None, None) if withdrawn else (9, "manual"))
