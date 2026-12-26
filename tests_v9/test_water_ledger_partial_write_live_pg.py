"""W0-13 (finding mobile-3) — a person's irrigation report keeps the worker's balance, live PG.

The mobile app logs the water a farmer applied with ``POST …/water-ledger``. Queued offline and
replayed after the water-balance worker wrote the day, the old full upsert wrote NULL over
``et0_mm``, ``depletion_mm``, ``deficit_mm`` and ``confidence``; and because a human write left
``created_by`` on the worker, the worker then wrote ``irrigation_runs``' sum over the farmer's
number. Measured here on the migrated schema, with the real router under a NOSUPERUSER /
NOBYPASSRLS role and the real worker (only the weather service is stubbed):

1. report first, then the worker, then the outbox replay: ET0 and depletion are not null, the
   reported 12 mm is the day's irrigation, and the balance was computed with it;
2. worker first, then the replay, then the worker again: the replay keeps the computed columns,
   and the next worker pass keeps 12 mm and recomputes depletion lower by exactly 12 mm;
3. negative control: the pre-fix SQL replayed on the same day writes NULL over ET0 and depletion;
4. a full manual entry is still the person's day: the worker skips it before and after a report,
   and a full entry posted onto a day a report opened (before the worker computed it) takes the
   day as it would have taken a new one;
5. an as-applied reconciliation written after a report keeps its day: the worker does not take
   it back (review finding on the first cut, where a reporter column outranked created_by);
6. a full entry that clears irrigation_mm on a worker day clears the reporter too, so the stored
   figure is the one the worker's balance uses;
7. another tenant's report on the field is 404 and changes nothing.

Run: ``TEST_DATABASE_ADMIN_URL=… TEST_DATABASE_URL=… pytest -m integration <this file>``.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import json
import os
import sys
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

pytestmark = [pytest.mark.integration]

_CERTIFICATION_REQUIRED = os.getenv("WATER_LEDGER_PARTIAL_CERTIFICATION_REQUIRED") == "1"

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
        "WATER_LEDGER_PARTIAL_CERTIFICATION_REQUIRED=1 without TEST_DATABASE_ADMIN_URL and "
        "TEST_DATABASE_URL: the job claims a certification with no database to certify on."
    )
pytestmark.append(
    pytest.mark.skipif(
        not (_ADMIN_DSN and _APP_DSN),
        reason="needs TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL (live DB, restricted role)",
    )
)

_PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
_TZ = "Asia/Aden"
_ET0_MM = 6.0

# The as-applied ledger write of irrigation_closed_loop_runtime.reconcile (measured_as_applied),
# copied verbatim: it sets created_by and leaves irrigation_reported_by alone. The verified-manual
# as-applied write in routers/irrigation_engineering.py has the same shape.
_AS_APPLIED_UPSERT = """
        INSERT INTO water_ledger (
            tenant_id, field_id, ledger_date, irrigation_mm, depletion_mm,
            decision, created_by
        ) VALUES (
            current_setting('app.current_tenant')::uuid, $1, $2, $3, $4,
            'measured_as_applied', $5
        ) ON CONFLICT (field_id, ledger_date) DO UPDATE SET
            irrigation_mm = COALESCE(water_ledger.irrigation_mm, 0) + EXCLUDED.irrigation_mm,
            irrigation_source = NULL,
            depletion_mm = EXCLUDED.depletion_mm,
            decision = EXCLUDED.decision,
            created_by = EXCLUDED.created_by,
            updated_at = now()
        """

# The upsert as it was before W0-13, kept verbatim for the negative control only.
_PRE_FIX_UPSERT = (
    "INSERT INTO water_ledger "
    "(tenant_id, field_id, ledger_date, et0_mm, kc, etc_mm, rain_mm, "
    " irrigation_mm, soil_moisture_pct, depletion_mm, deficit_mm, "
    " stage, decision, confidence, created_by, created_at, updated_at) "
    "VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, "
    " $13, $14, $15, now(), now()) "
    "ON CONFLICT (field_id, ledger_date) DO UPDATE SET "
    " et0_mm = EXCLUDED.et0_mm, kc = EXCLUDED.kc, etc_mm = EXCLUDED.etc_mm, "
    " rain_mm = EXCLUDED.rain_mm, irrigation_mm = EXCLUDED.irrigation_mm, "
    " soil_moisture_pct = EXCLUDED.soil_moisture_pct, "
    " depletion_mm = EXCLUDED.depletion_mm, deficit_mm = EXCLUDED.deficit_mm, "
    " stage = EXCLUDED.stage, decision = EXCLUDED.decision, "
    " confidence = EXCLUDED.confidence, updated_at = now()"
)


def _platform():
    if str(_PLATFORM) not in sys.path:
        sys.path.insert(0, str(_PLATFORM))
    import api.main as main
    from api import phase_runtime_workers, weather_service_client
    from api.routers import water_ledger

    return main, water_ledger, phase_runtime_workers, weather_service_client


def _user(tenant: str, user_id: str):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(user_id=user_id, tenant_id=tenant, role=UserRole.MANAGER, name_ar="مدير")


def _today() -> _dt.date:
    return _dt.datetime.now(ZoneInfo(_TZ)).date()


class Live:
    """Admin connection for seeding, measuring and the worker; a restricted pool for the router.

    The worker lists fields across tenants before binding each one's GUC, so it runs on the
    admin DSN, as the deployed worker runs on the owner. The router runs on the app role.
    """

    def __init__(self, monkeypatch):
        self.mp = monkeypatch
        self.tenant = str(uuid.uuid4())
        self.other_tenant = str(uuid.uuid4())
        self.field_id = f"wl-partial-{uuid.uuid4().hex[:10]}"
        self.season_id = f"wl-season-{uuid.uuid4().hex[:10]}"
        self.farmer = f"u-farmer-{uuid.uuid4().hex[:6]}"

    async def __aenter__(self):
        main, self.router, self.workers, weather = _platform()
        self.admin = await asyncpg.connect(_ADMIN_DSN)
        self.admin_pool = await asyncpg.create_pool(_ADMIN_DSN, min_size=1, max_size=2)
        self.app_pool = await asyncpg.create_pool(_APP_DSN, min_size=1, max_size=2)
        role = await self.app_pool.fetchval("SELECT current_user")
        flags = await self.admin.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=$1", role
        )
        assert flags is not None and not flags["rolsuper"] and not flags["rolbypassrls"], (
            f"{role} bypasses RLS, so the router would not be measured under tenant isolation"
        )
        self.mp.setattr(main, "_DB_POOL", self.app_pool)
        self.mp.setenv("WATER_LEDGER_AUTO_ENABLED", "1")
        self.mp.setenv("WATER_LEDGER_TIMEZONE", _TZ)
        self.mp.delenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", raising=False)
        self.forecast_rain_mm = 0.0

        async def forecast(lat, lon, days=2):
            return {
                "days": [
                    {
                        "date": _today().isoformat(),
                        "temp_max_c": 33.0,
                        "temp_min_c": 19.0,
                        "precipitation_mm": self.forecast_rain_mm,
                    }
                ]
            }

        async def et0_product(**_kw):
            # W0-10: the worker reads the product's quality and needs the field's elevation;
            # a validated FAO-56 product (a method v279 accepts) keeps this fixture on the computed path.
            return {
                "et0_mm": _ET0_MM,
                "method": "fao56_penman_monteith",
                "quality_status": "validated",
            }

        self.mp.setattr(weather, "get_weather_forecast", forecast)
        self.mp.setattr(weather, "get_et0_product", et0_product)
        await self.admin.execute(
            "INSERT INTO fields (field_id, name, tenant_id, lat, lon, crop, elevation_m)"
            " VALUES ($1, $1, $2::uuid, 15.35, 44.2, 'wheat', 2250)",
            self.field_id,
            self.tenant,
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
                for table in ("water_ledger", "seasons", "fields"):
                    await self.admin.execute(
                        f"DELETE FROM {table} WHERE tenant_id = ANY($1::uuid[])",
                        [self.tenant, self.other_tenant],
                    )
        finally:
            await self.app_pool.close()
            await self.admin_pool.close()
            await self.admin.close()

    async def report(self, irrigation_mm: float, *, tenant: str | None = None):
        """The mobile client's body: the irrigation report alone."""
        req = self.router.WaterLedgerUpsertRequest(
            ledger_date=_today().isoformat(), irrigation_mm=irrigation_mm
        )
        return await self.router.upsert_water_ledger(
            req=req, field_id=self.field_id, user=_user(tenant or self.tenant, self.farmer)
        )

    async def post(self, **body):
        """A full (non-report) entry, as an API caller or an older client sends it."""
        req = self.router.WaterLedgerUpsertRequest(**{"ledger_date": _today().isoformat(), **body})
        return await self.router.upsert_water_ledger(
            req=req, field_id=self.field_id, user=_user(self.tenant, self.farmer)
        )

    async def as_applied(self, applied_mm: float, depletion_after_mm: float, digest: str):
        async with self.app_pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", self.tenant)
            await conn.execute(
                _AS_APPLIED_UPSERT,
                self.field_id,
                _today(),
                applied_mm,
                depletion_after_mm,
                f"as_applied:{digest}",
            )

    async def worker(self) -> None:
        await self.workers.run_water_ledger_once(self.admin_pool)

    async def today_row(self):
        return await self.admin.fetchrow(
            "SELECT * FROM water_ledger WHERE field_id=$1 AND ledger_date=$2",
            self.field_id,
            _today(),
        )


async def test_report_first_then_worker_then_replay_keeps_et0_depletion_and_the_report(
    monkeypatch,
):
    async with Live(monkeypatch) as live:
        out = await live.report(12.0)
        assert out["persisted"] is True, out
        row = await live.today_row()
        assert row["irrigation_reported_by"] == live.farmer, dict(row)
        assert row["created_by"] == "water-balance-auto", (
            f"a report opens a day the worker owns, the reporter is in its own column: {dict(row)}"
        )
        assert row["et0_mm"] is None, "the report alone must not invent a balance"

        await live.worker()
        row = await live.today_row()
        assert row["et0_mm"] == _ET0_MM, f"the worker must compute a reported day: {dict(row)}"
        assert row["depletion_mm"] is not None, dict(row)
        assert row["irrigation_mm"] == 12.0, "the reported figure is the day's irrigation"
        assert row["created_by"] == "water-balance-auto", "the balance is the worker's"
        assert "irrigation_unobserved" not in row["decision"], (
            f"a reported day is not unobserved: {row['decision']}"
        )
        etc = float(row["etc_mm"])
        assert row["depletion_mm"] == pytest.approx(max(30.0 + etc - 12.0, 0.0), abs=0.01), (
            f"depletion must be yesterday's 30 mm + ETc - the reported 12 mm: {dict(row)}"
        )
        computed = dict(row)

        replay = await live.report(12.0)  # the outbox sends the same intent again
        assert replay["persisted"] is True, replay
        row = await live.today_row()
        for col in ("et0_mm", "depletion_mm", "deficit_mm", "confidence", "decision"):
            assert row[col] == computed[col], f"the replay changed {col}: {dict(row)}"
        assert row["irrigation_mm"] == 12.0, dict(row)


async def test_worker_first_then_replay_then_worker_recomputes_around_the_report(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.worker()
        before = dict(await live.today_row())
        assert before["et0_mm"] == _ET0_MM, before
        assert before["irrigation_mm"] == 0.0, before
        assert "irrigation_unobserved" in before["decision"], before

        await live.report(12.0)  # queued offline while the worker wrote the day
        row = await live.today_row()
        assert row["et0_mm"] == _ET0_MM, f"the replay wrote over ET0: {dict(row)}"
        assert row["depletion_mm"] == before["depletion_mm"], dict(row)
        assert row["confidence"] == before["confidence"], dict(row)
        assert row["irrigation_mm"] == 12.0, dict(row)
        assert row["irrigation_reported_by"] == live.farmer, dict(row)

        await live.worker()
        after = await live.today_row()
        assert after["irrigation_mm"] == 12.0, (
            f"the worker overwrote the farmer's water with irrigation_runs: {dict(after)}"
        )
        assert after["depletion_mm"] == pytest.approx(before["depletion_mm"] - 12.0, abs=0.01), (
            f"the balance must be recomputed with the reported 12 mm: {before} -> {dict(after)}"
        )
        assert "irrigation_unobserved" not in after["decision"], after["decision"]
        assert after["et0_mm"] is not None and after["depletion_mm"] is not None, dict(after)


async def _rain_row(live):
    row = await live.today_row()
    kept = json.loads(row["rain_provenance"] or "null")
    return row["rain_mm"], row["rain_source"], (kept or {}).get("stated_at"), row


async def test_the_rain_a_person_reported_outlives_the_workers_forecast(monkeypatch):
    """A rain gauge read by a person, on a day the worker computes again with 0 mm forecast."""
    async with Live(monkeypatch) as live:
        from api.water_ledger_auto import _effective_rain

        await live.worker()
        _, source, stated, before = await _rain_row(live)
        assert (source, stated) == ("forecast", None)
        await live.post(rain_mm=7.0)
        mm, source, stated, row = await _rain_row(live)
        assert (mm, source, row["created_by"]) == (7.0, None, "water-balance-auto")
        assert abs((row["updated_at"] - _dt.datetime.fromisoformat(stated)).total_seconds()) < 5

        await live.worker()
        after = await _rain_row(live)
        assert after[:3] == (7.0, None, stated), "the forecast wrote over the person's rain"
        assert after[3]["depletion_mm"] == pytest.approx(
            before["depletion_mm"] - _effective_rain(7.0), abs=0.01
        )
        assert "precipitation_assumed_zero" not in after[3]["decision"]

        await live.post(rain_mm=7.0)  # an outbox sends it again
        assert (await _rain_row(live))[:3] == (7.0, None, stated), "the same rain, not new rain"
        await live.report(3.0)
        assert (await _rain_row(live))[:3] == (7.0, None, stated)
        await live.post(rain_mm=9.0)
        mm, _, again, _ = await _rain_row(live)
        assert mm == 9.0 and again > stated


async def test_rain_that_opens_the_day_has_its_time_and_withdrawn_rain_has_none(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.post(rain_mm=4.0)
        mm, _, stated, _ = await _rain_row(live)
        assert mm == 4.0 and stated is not None
        await live.post(rain_mm=None)
        assert (await _rain_row(live))[:3] == (None, None, None)
    async with Live(monkeypatch) as live:
        await live.post(soil_moisture_pct=20.0)
        assert (await _rain_row(live))[:3] == (None, None, None)


async def test_a_person_who_saw_no_rain_is_believed_over_the_forecast(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.worker()
        dry = (await live.today_row())["depletion_mm"]
        live.forecast_rain_mm = 9.0
        await live.worker()
        assert (await live.today_row())["depletion_mm"] < dry
        await live.post(rain_mm=0.0)
        await live.worker()
        mm, source, stated, row = await _rain_row(live)
        assert (mm, source, stated is not None) == (0.0, None, True)
        assert row["depletion_mm"] == pytest.approx(dry, abs=0.01)


async def test_rain_a_person_reported_is_not_called_assumed_where_the_forecast_is_silent(
    monkeypatch,
):
    async with Live(monkeypatch) as live:
        live.forecast_rain_mm = None
        await live.worker()
        assert "precipitation_assumed_zero" in (await live.today_row())["decision"]
        await live.post(rain_mm=7.0)
        await live.worker()
        mm, _, stated, row = await _rain_row(live)
        assert mm == 7.0 and "precipitation_assumed_zero" not in row["decision"]
    async with Live(monkeypatch) as live:
        live.forecast_rain_mm = None
        await live.worker()
        await live.post(rain_mm=7.0)
        stated = (await _rain_row(live))[2]
        await live.post(depletion_mm=12.0)  # before the worker looked at the day again
        assert (await _rain_row(live))[:3] == (7.0, None, stated), "it replaces what was assumed"


async def test_rain_reported_while_the_worker_was_computing_is_kept(monkeypatch):
    async with Live(monkeypatch) as live:
        from api.water_ledger_auto import _effective_rain

        await live.worker()
        before = await live.today_row()
        from api import weather_service_client as weather

        asked = weather.get_et0_product

        async def meanwhile(**kw):
            await live.post(rain_mm=6.0)
            await live.report(9.0)
            return await asked(**kw)

        monkeypatch.setattr(weather, "get_et0_product", meanwhile)
        await live.worker()
        assert (await _rain_row(live))[:2] == (6.0, None)
        after = await live.today_row()
        assert after["irrigation_mm"] == 9.0
        # The same pass must use both newly reported inputs, not merely preserve
        # their columns while persisting a balance computed from old values.
        assert after["depletion_mm"] == pytest.approx(
            before["depletion_mm"] - _effective_rain(6.0) - 9.0, abs=0.01
        )
        assert "irrigation_unobserved" not in after["decision"]


async def test_prior_correction_during_weather_io_is_used_in_same_pass(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.worker()
        before = await live.today_row()
        from api import weather_service_client as weather

        asked = weather.get_et0_product

        async def meanwhile(**kw):
            # A person's correction of the prior changes the recurrence, not just
            # one column of today's result. This uses the real restricted router.
            req = live.router.WaterLedgerUpsertRequest(
                ledger_date=(_today() - _dt.timedelta(days=1)).isoformat(),
                depletion_mm=10.0,
            )
            await live.router.upsert_water_ledger(
                req=req, field_id=live.field_id, user=_user(live.tenant, live.farmer)
            )
            return await asked(**kw)

        monkeypatch.setattr(weather, "get_et0_product", meanwhile)
        await live.worker()
        after = await live.today_row()
        assert after["depletion_mm"] == pytest.approx(before["depletion_mm"] - 20.0, abs=0.01)


@pytest.mark.parametrize("corrected", [False, True], ids=["stable-row", "corrected-after-commit"])
async def test_bridge_does_not_submit_a_stale_row_after_ledger_commit(monkeypatch, corrected):
    from api import water_decision_bridge as bridge

    async with Live(monkeypatch) as live:
        await live.admin.execute(
            "UPDATE water_ledger SET depletion_mm=80.0 WHERE field_id=$1 AND ledger_date=$2",
            live.field_id,
            _today() - _dt.timedelta(days=1),
        )
        monkeypatch.setenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", "true")
        entered_bridge = False
        injected = False
        entries = []

        def enabled():
            nonlocal entered_bridge
            entered_bridge = True
            return True

        set_tenant = live.workers._set_tenant

        async def meanwhile(conn, tenant):
            nonlocal injected
            if corrected and entered_bridge and not injected and str(tenant) == live.tenant:
                # The worker committed the row before bridging. A real user then
                # corrected it in an independent restricted transaction.
                before = await live.today_row()
                assert before is not None and before["deficit_mm"] > 0
                await live.post(depletion_mm=0.0)
                injected = True
            await set_tenant(conn, tenant)

        async def candidate(*, entry, **_kw):
            entries.append(entry)
            return {"status": "disabled"}  # no external service or event write

        monkeypatch.setattr(bridge, "bridge_enabled", enabled)
        monkeypatch.setattr(bridge, "process_water_deficit", candidate)
        monkeypatch.setattr(live.workers, "_set_tenant", meanwhile)
        await live.worker()
        assert entered_bridge
        if corrected:
            assert injected
            assert (await live.today_row())["depletion_mm"] == 0.0
            assert entries == [], "a replaced row must not become a governed candidate"
        else:
            assert len(entries) == 1
            assert entries[0]["depletion_mm"] == (await live.today_row())["depletion_mm"]


async def test_a_correction_still_committing_stops_the_proposal(monkeypatch):
    """The check waits for the field's lock: without it the row still looks unchanged."""
    from api import water_decision_bridge as bridge
    from api.water_ledger_compute import lock_field_ledger

    async with Live(monkeypatch) as live:
        await live.admin.execute(
            "UPDATE water_ledger SET depletion_mm=80.0 WHERE field_id=$1 AND ledger_date=$2",
            live.field_id,
            _today() - _dt.timedelta(days=1),
        )
        entries, open_write = [], []
        conn = await live.app_pool.acquire()

        def enabled():
            if not open_write:
                open_write.append(asyncio.ensure_future(correct()))
            return True

        started = asyncio.Event()

        async def correct():
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", live.tenant)
                await lock_field_ledger(conn, live.field_id)
                await conn.execute(
                    "UPDATE water_ledger SET depletion_mm=0, deficit_mm=0"
                    " WHERE field_id=$1 AND ledger_date=$2",
                    live.field_id,
                    _today(),
                )
                started.set()
                await asyncio.sleep(0.5)

        set_tenant = live.workers._set_tenant

        async def after_the_write_began(c, tenant):
            if open_write:
                await started.wait()
            await set_tenant(c, tenant)

        async def candidate(*, entry, **_kw):
            entries.append(entry)
            return {"status": "disabled"}

        monkeypatch.setattr(bridge, "bridge_enabled", enabled)
        monkeypatch.setattr(bridge, "process_water_deficit", candidate)
        monkeypatch.setattr(live.workers, "_set_tenant", after_the_write_began)
        try:
            await live.worker()
            await open_write[0]
        finally:
            await live.app_pool.release(conn)
        assert (await live.today_row())["depletion_mm"] == 0.0
        assert entries == []


async def test_negative_control_the_pre_fix_upsert_nulls_the_computed_balance(monkeypatch):
    """Without the fix, the same replay on the same day loses ET0 and depletion."""
    async with Live(monkeypatch) as live:
        await live.worker()
        assert (await live.today_row())["et0_mm"] == _ET0_MM, "worker did not compute the day"
        async with live.app_pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", live.tenant)
            await conn.execute(
                _PRE_FIX_UPSERT,
                live.tenant,
                live.field_id,
                _today(),
                *([None] * 4),
                12.0,
                *([None] * 6),
                live.farmer,
            )
        row = await live.today_row()
        assert row["et0_mm"] is None and row["depletion_mm"] is None, (
            f"the pre-fix SQL no longer reproduces the fault, so this control proves nothing: "
            f"{dict(row)}"
        )


async def test_a_full_manual_entry_stays_the_persons_day(monkeypatch):
    async with Live(monkeypatch) as live:
        req = live.router.WaterLedgerUpsertRequest(
            ledger_date=_today().isoformat(), et0_mm=5.0, depletion_mm=20.0, irrigation_mm=4.0
        )
        await live.router.upsert_water_ledger(
            req=req, field_id=live.field_id, user=_user(live.tenant, live.farmer)
        )
        await live.worker()
        row = await live.today_row()
        assert (row["et0_mm"], row["depletion_mm"], row["created_by"]) == (
            5.0,
            20.0,
            live.farmer,
        ), f"the worker wrote over a manual entry: {dict(row)}"

        await live.report(9.0)
        await live.worker()
        row = await live.today_row()
        assert (row["created_by"], row["irrigation_reported_by"]) == (live.farmer, live.farmer), (
            "a report on a manual entry must not hand the day to the worker, nor pass unnoticed"
        )
        assert (row["irrigation_mm"], row["et0_mm"], row["depletion_mm"]) == (9.0, 5.0, 20.0), dict(
            row
        )


async def test_a_full_entry_onto_a_day_a_report_opened_takes_the_day(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.report(12.0)
        await live.post(et0_mm=5.0, depletion_mm=20.0, irrigation_mm=4.0)
        row = await live.today_row()
        assert (row["created_by"], row["irrigation_reported_by"]) == (live.farmer, None), (
            f"a full entry on an uncomputed report day must take it like a new day: {dict(row)}"
        )
        await live.worker()
        row = await live.today_row()
        assert (row["et0_mm"], row["depletion_mm"], row["irrigation_mm"], row["created_by"]) == (
            5.0,
            20.0,
            4.0,
            live.farmer,
        ), f"the worker wrote over the manual entry: {dict(row)}"


@pytest.mark.parametrize("worker_first", [True, False], ids=["worker-first", "report-first"])
async def test_an_as_applied_reconciliation_after_a_report_keeps_its_day(monkeypatch, worker_first):
    async with Live(monkeypatch) as live:
        if worker_first:
            await live.worker()
        await live.report(12.0)
        await live.as_applied(20.0, 5.0, "deadbeef")
        reconciled = dict(await live.today_row())
        assert reconciled["created_by"] == "as_applied:deadbeef", reconciled
        assert reconciled["irrigation_mm"] == 32.0, reconciled

        await live.worker()
        row = await live.today_row()
        for col in ("created_by", "decision", "depletion_mm", "irrigation_mm", "et0_mm"):
            assert row[col] == reconciled[col], (
                f"the worker took back an as-applied day ({col}): {reconciled} -> {dict(row)}"
            )


async def test_a_full_entry_that_clears_irrigation_clears_the_reporter(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.worker()
        await live.post(et0_mm=5.0, irrigation_mm=7.0)
        row = await live.today_row()
        assert row["irrigation_reported_by"] == live.farmer, (
            f"a figure sent on a worker day is a report the worker keeps: {dict(row)}"
        )
        await live.worker()
        row = await live.today_row()
        assert (row["irrigation_mm"], row["et0_mm"]) == (7.0, _ET0_MM), dict(row)

        await live.post(et0_mm=5.0, irrigation_mm=None)
        row = await live.today_row()
        assert row["irrigation_reported_by"] is None, (
            f"a cleared figure must not leave a reporter behind: {dict(row)}"
        )
        await live.worker()
        row = await live.today_row()
        assert row["irrigation_mm"] == 0.0, (
            f"the stored figure must be the one the balance used (no runs today): {dict(row)}"
        )
        assert "irrigation_unobserved" in row["decision"], row["decision"]


async def test_a_persons_depletion_on_a_computed_day_is_theirs_and_stays(monkeypatch):
    """The worker writes the day within the hour, so this is how nearly every correction arrives."""
    async with Live(monkeypatch) as live:
        await live.worker()
        computed = dict(await live.today_row())
        assert "irrigation_unobserved" in computed["decision"], computed
        await live.post(depletion_mm=20.0)
        row = dict(await live.today_row())
        assert (row["created_by"], row["depletion_mm"]) == (live.farmer, 20.0), row
        # Nothing the worker derived from its own balance, or only assumed, passes for the person's.
        for col in ("decision", "deficit_mm", "confidence", "irrigation_mm", "taw_mm", "raw_mm"):
            assert row[col] is None, (col, row)
        for col in ("et0_mm", "kc", "etc_mm", "rain_mm", "rain_source"):  # W0-13: not sent, kept
            assert row[col] == computed[col], (col, row)
        await live.worker()
        assert dict(await live.today_row()) == row, "the worker wrote over a person's figure"


async def test_a_persons_depletion_keeps_the_water_a_report_measured(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.report(12.0)
        await live.worker()
        await live.post(depletion_mm=20.0, confidence=0.9)
        row = await live.today_row()
        assert (row["created_by"], row["irrigation_mm"]) == (live.farmer, 12.0), dict(row)
        # Nobody reported water *after* this balance: the 12 mm are in it.
        assert (row["irrigation_reported_by"], row["confidence"]) == (None, 0.9), dict(row)


@pytest.mark.parametrize("body", [{"soil_moisture_pct": 31.0}, {"depletion_mm": None}])
async def test_a_write_that_states_no_depletion_leaves_the_day_to_the_worker(monkeypatch, body):
    async with Live(monkeypatch) as live:
        await live.worker()
        before = dict(await live.today_row())
        await live.post(**body)
        row = dict(await live.today_row())
        assert (row["created_by"], row["decision"]) == ("water-balance-auto", before["decision"])
        await live.worker()
        assert (await live.today_row())["depletion_mm"] == before["depletion_mm"]


@pytest.mark.parametrize(
    "note", [{"soil_moisture_pct": 31.0}, {"rain_mm": 0.0}, {"stage": "tillering"}]
)
async def test_a_note_without_a_balance_does_not_refill_the_soil(monkeypatch, note):
    """A person's note on a day nobody computed says nothing of its balance. Read as the prior day,
    it started today from field capacity: a dry field looked full."""
    async with Live(monkeypatch) as live:
        yesterday = _today() - _dt.timedelta(days=1)
        await live.admin.execute(
            "UPDATE water_ledger SET ledger_date = $2 WHERE field_id = $1",
            live.field_id,
            yesterday - _dt.timedelta(days=1),
        )
        await live.worker()
        without = await live.today_row()
        assert without["depletion_mm"] > 30, dict(without)
        await live.admin.execute(
            "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
            live.field_id,
            _today(),
        )
        req = live.router.WaterLedgerUpsertRequest(ledger_date=yesterday.isoformat(), **note)
        await live.router.upsert_water_ledger(
            req=req, field_id=live.field_id, user=_user(live.tenant, live.farmer)
        )
        await live.worker()
        row = await live.today_row()
        assert (row["depletion_mm"], row["decision"]) == (
            without["depletion_mm"],
            without["decision"],
        ), dict(row)


async def test_water_stated_beside_a_note_counts_on_its_skipped_day(monkeypatch):
    """The same entry with 12 mm in it: 12 mm less depletion, and nothing of the day is guessed."""
    async with Live(monkeypatch) as live:
        yesterday = _today() - _dt.timedelta(days=1)
        await live.admin.execute(
            "UPDATE water_ledger SET ledger_date = $2 WHERE field_id = $1",
            live.field_id,
            yesterday - _dt.timedelta(days=1),
        )
        seen = {}
        for mm in (0.0, 12.0):
            await live.router.upsert_water_ledger(
                req=live.router.WaterLedgerUpsertRequest(
                    ledger_date=yesterday.isoformat(), irrigation_mm=mm, stage="tillering"
                ),
                field_id=live.field_id,
                user=_user(live.tenant, live.farmer),
            )
            await live.admin.execute(
                "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
                live.field_id,
                _today(),
            )
            await live.worker()
            seen[mm] = await live.today_row()
        assert seen[0.0]["depletion_mm"] - seen[12.0]["depletion_mm"] == pytest.approx(12)
        for row in seen.values():
            assert "missing_days_irrigation" not in row["decision"], row["decision"]


async def _note_yesterday(live, *, hour: int | None = None, **body) -> None:
    """A person's balance of the day before yesterday, and their entry for yesterday, made at
    ``hour`` of that day."""
    yesterday = _today() - _dt.timedelta(days=1)
    await live.admin.execute(
        "UPDATE water_ledger SET ledger_date = $2, created_by = $3, decision = NULL,"
        " created_at = $4, updated_at = $4 WHERE field_id = $1",
        live.field_id,
        yesterday - _dt.timedelta(days=1),
        live.farmer,
        _dt.datetime.combine(yesterday, _dt.time(), ZoneInfo(_TZ)),
    )
    await live.router.upsert_water_ledger(
        req=live.router.WaterLedgerUpsertRequest(ledger_date=yesterday.isoformat(), **body),
        field_id=live.field_id,
        user=_user(live.tenant, live.farmer),
    )
    if hour is not None:
        await live.admin.execute(
            "UPDATE water_ledger SET created_at = $3, updated_at = $3"
            " WHERE field_id = $1 AND ledger_date = $2",
            live.field_id,
            yesterday,
            _dt.datetime.combine(yesterday, _dt.time(hour), ZoneInfo(_TZ)),
        )
        await live.admin.execute(
            "UPDATE settings SET created_at = now() - interval '9 days'"
            " WHERE tenant_id = $1::uuid AND key = 'water_report_times_since'",
            live.tenant,
        )


async def _valve_ran_yesterday(live, *, hour: int, minutes: int, mm: float) -> str:
    started = _dt.datetime.combine(_today() - _dt.timedelta(days=1), _dt.time(hour), ZoneInfo(_TZ))
    await live.admin.execute(
        "INSERT INTO irrigation_valves (valve_id, tenant_id, field_id, name, status,"
        " last_changed_at) VALUES ($1, $2::uuid, $1, 'v', 'closed', now())",
        live.field_id,
        live.tenant,
    )
    return await live.admin.fetchval(
        "INSERT INTO irrigation_runs (tenant_id, field_id, valve_id, started_at, stopped_at,"
        " status, volume_mm) VALUES ($1::uuid, $2, $2, $3, $4, 'completed', $5)"
        " RETURNING 'irrigation_run:' || id",
        live.tenant,
        live.field_id,
        started,
        started + _dt.timedelta(minutes=minutes),
        mm,
    )


@pytest.mark.parametrize("noted_at", [6, 12])
@pytest.mark.parametrize("hour, minutes", [(10, 60), (23, 90)])
@pytest.mark.parametrize("body", [{"stage": "tillering"}, {}])
async def test_a_valve_that_ran_after_the_days_water_was_stated_holds_the_field(
    monkeypatch, body, hour, minutes, noted_at
):
    """A person's figure is the day's water as they knew it. A run that ended later is in no
    balance, whether a note stands beside the figure or not."""
    _platform()
    from api.water_ledger_auto import applied_water_facts, provisional_automatic_runs

    async with Live(monkeypatch) as live:
        try:
            await _note_yesterday(live, hour=noted_at, irrigation_mm=5.0, **body)
            run = await _valve_ran_yesterday(live, hour=hour, minutes=minutes, mm=20.0)
            await live.report(0.0)
            await live.worker()
            facts = await applied_water_facts(live.admin, live.field_id)
            held = (await provisional_automatic_runs(live.admin, live.field_id))["blocking"]
            if noted_at > hour:  # stated once the valve had closed: the figure is all there was
                assert (held, facts["applied_water_status"]) == ([], "recorded")
            else:
                assert held == [run]
                assert facts["applied_water_status"] != "recorded", facts
        finally:
            for table in ("irrigation_runs", "irrigation_valves"):
                await live.admin.execute(f"DELETE FROM {table} WHERE field_id = $1", live.field_id)


async def test_a_balance_dated_after_tomorrow_answers_for_no_water(monkeypatch):
    """Tomorrow's balance, stated once the valve had closed, frees the field; a mistyped date does
    not, is not accepted, and can still be cleared."""
    _platform()
    from api.irrigation_state_guard import fetch_latest_ledger_row
    from api.water_ledger_auto import (
        NOT_RECOMPUTED,
        _ledger_until_tomorrow,
        applied_water_hold,
        marked_days,
        provisional_automatic_runs,
    )
    from fastapi import HTTPException

    async with Live(monkeypatch) as live:

        async def held():
            hold = await applied_water_hold(live.admin, live.field_id, None)
            blocking = (await provisional_automatic_runs(live.admin, live.field_id))["blocking"]
            assert bool(hold) is bool(blocking)
            return blocking

        def dated(days: int) -> str:
            return (_today() + _dt.timedelta(days=days)).isoformat()

        try:
            await _note_yesterday(live, hour=6, irrigation_mm=5.0)
            run = await _valve_ran_yesterday(live, hour=10, minutes=60, mm=20.0)
            await live.report(0.0)
            await live.worker()
            assert await held() == [run]
            for figure in ("depletion_mm", "irrigation_mm", "deficit_mm"):
                with pytest.raises(HTTPException) as caught:
                    await live.post(ledger_date=dated(2), **{figure: 30.0})
                assert caught.value.status_code == 422 and "التاريخ" in caught.value.detail
            # One that is stored already, as the route let it in before.
            await live.post(ledger_date=dated(1), depletion_mm=30.0)
            assert await held() == []
            await live.admin.execute(
                "UPDATE water_ledger SET ledger_date = ledger_date + 1"
                " WHERE field_id = $1 AND ledger_date > $2",
                live.field_id,
                _today(),
            )
            assert await held() == [run]
            assert (await fetch_latest_ledger_row(live.admin, live.field_id))[
                "ledger_date"
            ] == _today()
            # The mark of a day that waits for its past is read past the mistyped date too.
            await live.admin.execute(
                "UPDATE water_ledger SET decision = 'auto:irrigation_unknown_inherited'"
                " WHERE field_id = $1 AND ledger_date = $2",
                live.field_id,
                _today(),
            )
            rows = await _ledger_until_tomorrow(live.admin, live.field_id)
            assert marked_days(rows) == [f"{NOT_RECOMPUTED}:{_today()}"]
            await live.post(ledger_date=dated(2), depletion_mm=None)
            assert await held() == [run]
            assert (await fetch_latest_ledger_row(live.admin, live.field_id))[
                "ledger_date"
            ] == _today()  # and the emptied row does not hide today's balance either
            # Nor does tomorrow's own row, once its balance is withdrawn.
            for stated, newest in ((30.0, 1), (None, 0)):
                await live.post(ledger_date=dated(1), depletion_mm=stated)
                row = await fetch_latest_ledger_row(live.admin, live.field_id)
                assert row["ledger_date"].isoformat() == dated(newest), stated
                assert row["depletion_mm"] is not None
            # Water a person stated for tomorrow is seen, with no balance to hold it.
            for figure in ("irrigation_mm", "rain_mm"):
                await live.post(ledger_date=dated(1), **{figure: 60.0})
                row = await fetch_latest_ledger_row(live.admin, live.field_id)
                assert (row["ledger_date"].isoformat(), row["depletion_mm"]) == (dated(1), None)
                await live.admin.execute(
                    "DELETE FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
                    live.field_id,
                    _today() + _dt.timedelta(days=1),
                )
            # An empty row of today is no reason to read yesterday's balance.
            await live.admin.execute(
                "UPDATE water_ledger SET depletion_mm = NULL, irrigation_mm = NULL, rain_mm = NULL"
                " WHERE field_id = $1 AND ledger_date = $2",
                live.field_id,
                _today(),
            )
            row = await fetch_latest_ledger_row(live.admin, live.field_id)
            assert (row["ledger_date"], row["depletion_mm"]) == (_today(), None)
        finally:
            for table in ("irrigation_runs", "irrigation_valves"):
                await live.admin.execute(f"DELETE FROM {table} WHERE field_id = $1", live.field_id)


@pytest.mark.parametrize("body", [{"irrigation_mm": 0.0}, {}])
async def test_the_rain_a_person_stated_on_a_skipped_day_wets_the_soil(monkeypatch, body):
    """40 mm left out of a skipped day called for irrigation the field did not need."""
    _platform()
    from api.water_balance import _effective_rain
    from api.water_ledger_auto import applied_water_facts

    seen = {}
    for mm in (0.0, 5.0, 40.0):
        async with Live(monkeypatch) as live:
            await _note_yesterday(live, rain_mm=mm, **body)
            await live.report(0.0)
            await live.worker()
            seen[mm] = await live.today_row()
            facts = await applied_water_facts(live.admin, live.field_id)
            hold = facts["applied_water_hold"]
            assert hold is None, ("the later check must read the day as the worker did", hold)
            assert (facts["applied_water_status"] == "recorded") is bool(body), facts
    dry = seen[0.0]
    assert dry["depletion_mm"] - seen[5.0]["depletion_mm"] == pytest.approx(
        _effective_rain(5.0), abs=0.02
    )
    # More than the soil lacked: full at the end of that day, and no fuller.
    assert seen[40.0]["depletion_mm"] == dry["etc_mm"]
    assert (dry["deficit_mm"] > 0, seen[40.0]["deficit_mm"]) == (True, 0)


async def test_a_note_that_states_no_water_leaves_the_days_run_counted(monkeypatch):
    """The worker sums the run of such a day itself, so it holds nothing, however early the note."""
    _platform()
    from api.water_ledger_auto import provisional_automatic_runs

    async with Live(monkeypatch) as live:
        try:
            await _note_yesterday(live, hour=6, stage="tillering")
            await _valve_ran_yesterday(live, hour=10, minutes=60, mm=20.0)
            await live.worker()
            held = await provisional_automatic_runs(live.admin, live.field_id)
            assert held["blocking"] == []
        finally:
            for table in ("irrigation_runs", "irrigation_valves"):
                await live.admin.execute(f"DELETE FROM {table} WHERE field_id = $1", live.field_id)


async def _balance_two_days_ago(live) -> None:
    """A person's balance of the day before yesterday. The worker has not computed yesterday."""
    yesterday = _today() - _dt.timedelta(days=1)
    await live.admin.execute(
        "UPDATE water_ledger SET ledger_date = $2, created_by = $3, decision = NULL,"
        " created_at = $4, updated_at = $4 WHERE field_id = $1",
        live.field_id,
        yesterday - _dt.timedelta(days=1),
        live.farmer,
        _dt.datetime.combine(yesterday, _dt.time(), ZoneInfo(_TZ)),
    )
    await live.admin.execute(
        "UPDATE fields SET area_ha = 1, irrigation_efficiency_pct = 100 WHERE field_id = $1",
        live.field_id,
    )


async def _farm_recorded_yesterday(live, mm: float) -> str:
    """One completed irrigation in the farm book, carried to the ledger as its route does it."""
    from api.water_ledger_auto import AUTO_CREATED_BY
    from api.water_ledger_compute import project_farm_water_to_ledger

    operation, day = uuid.uuid4().hex, _today() - _dt.timedelta(days=1)
    async with live.admin.transaction():
        await live.admin.execute("SELECT set_config('app.current_tenant', $1, true)", live.tenant)
        await live.admin.execute(
            "INSERT INTO farm_operation_ledger (operation_id, tenant_id, field_id, operation_type,"
            " operation_date, status) VALUES ($1, $2::uuid, $3, 'irrigation', $4, 'completed')",
            operation,
            live.tenant,
            live.field_id,
            day,
        )
        await live.admin.execute(
            "INSERT INTO farm_water_records (tenant_id, operation_id, record_date, field_id,"
            " water_volume_m3) VALUES ($1::uuid, $2, $3, $4, $5)",
            live.tenant,
            operation,
            day,
            live.field_id,
            mm * 10.0,  # 1 mm on 1 ha
        )
        await project_farm_water_to_ledger(
            live.admin,
            tenant_id=live.tenant,
            field_id=live.field_id,
            record_date=day,
            reporter=live.farmer,
            auto_created_by=AUTO_CREATED_BY,
        )
    return f"farm_operation:{operation}"


async def _booked_yesterday(live, *, hour: int, mm: float) -> dict:
    from api.irrigation_closed_loop_runtime import book_verified_irrigation

    at = _dt.datetime.combine(_today() - _dt.timedelta(days=1), _dt.time(hour), ZoneInfo(_TZ))
    async with live.admin.transaction():
        await live.admin.execute("SELECT set_config('app.current_tenant', $1, true)", live.tenant)
        booked = await book_verified_irrigation(
            live.admin,
            field_id=live.field_id,
            observed_at=at,
            gross_depth_mm=mm,
            reporter=f"as_applied:{hour}",
        )
    assert booked["ledger_booked"], booked
    return booked


async def _remark_on_yesterday(live, **body) -> None:
    """A person's entry that names neither the day's water nor its balance."""
    await live.router.upsert_water_ledger(
        req=live.router.WaterLedgerUpsertRequest(
            ledger_date=(_today() - _dt.timedelta(days=1)).isoformat(), **body
        ),
        field_id=live.field_id,
        user=_user(live.tenant, live.farmer),
    )


async def _remove_water(live) -> None:
    async with live.admin.transaction():
        await live.admin.execute("SET LOCAL session_replication_role = replica")
        for table in ("farm_water_records", "farm_operation_ledger"):
            await live.admin.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", live.tenant)
        for table in ("irrigation_runs", "irrigation_valves"):
            await live.admin.execute(f"DELETE FROM {table} WHERE field_id = $1", live.field_id)


_REMARKS = [{"soil_moisture_pct": 20.0}, {"stage": "tillering"}, {"decision": "looks dry"}]


@pytest.mark.parametrize("entries", [[{}], [{"decision": "looks dry"}], _REMARKS])
async def test_a_note_does_not_hide_what_the_days_before_it_leave_unknown(monkeypatch, entries):
    """Yesterday has a report and no balance; the one it rests on has irrigation nobody recorded
    and rain that was only forecast. Whatever is noted on yesterday, today still says both."""
    _platform()
    from api.water_ledger_auto import (
        AUTO_CREATED_BY,
        resolve_applied_water_status,
        resolve_forecast_rain_in_chain,
    )

    async with Live(monkeypatch) as live:
        await _balance_two_days_ago(live)
        await live.admin.execute(
            "UPDATE water_ledger SET created_by = $2, decision = 'auto:irrigation_unobserved',"
            " taw_mm = 90, rain_mm = 20, rain_source = 'forecast' WHERE field_id = $1",
            live.field_id,
            AUTO_CREATED_BY,
        )
        await _remark_on_yesterday(live, irrigation_mm=0.0)
        for said in filter(None, entries):
            await _remark_on_yesterday(live, **said)
        await live.post(irrigation_mm=0.0)
        await live.worker()
        row = await live.today_row()
        assert row["depletion_mm"] is not None
        status = await resolve_applied_water_status(live.admin, live.field_id, dict(row))
        assert status == "inherited_unknown"
        rain = await resolve_forecast_rain_in_chain(live.admin, live.field_id)
        assert rain is not None and rain["forecast_rain_mm"] == 20.0


@pytest.mark.parametrize("remark", _REMARKS, ids=lambda body: next(iter(body)))
@pytest.mark.parametrize("source", ["farm", "booking"])
async def test_a_remark_does_not_stop_the_days_later_water(monkeypatch, source, remark):
    """Taken over by a remark, the day no longer received what a meter measured afterwards, and
    the field read as recorded without it."""
    _platform()
    from api.water_ledger_auto import applied_water_facts, provisional_automatic_runs

    seen = {}
    for remarked in (False, True):
        async with Live(monkeypatch) as live:
            try:
                await _balance_two_days_ago(live)
                for hour, mm in ((7, 4.0), (11, 9.0)):
                    if source == "farm":
                        await _farm_recorded_yesterday(live, mm)
                    else:
                        await _booked_yesterday(live, hour=hour, mm=mm)
                    if remarked and hour == 7:
                        await _remark_on_yesterday(live, **remark)
                await live.report(0.0)
                await live.worker()
                row = await live.today_row()
                facts = await applied_water_facts(live.admin, live.field_id)
                held = (await provisional_automatic_runs(live.admin, live.field_id))["blocking"]
                seen[remarked] = (row["depletion_mm"], facts["applied_water_status"], held)
            finally:
                await _remove_water(live)
    assert seen[True] == seen[False]
    # 30 mm and two days of ETc, less the 13 mm.
    assert seen[True] == (pytest.approx(30 + 2 * row["etc_mm"] - 13, abs=0.02), "recorded", [])


_OPENERS = [*_REMARKS, {"rain_mm": 0.0}]


@pytest.mark.parametrize("remark", _OPENERS, ids=lambda body: next(iter(body)))
@pytest.mark.parametrize("source", ["farm", "booking"])
async def test_a_day_a_note_opened_receives_the_water_told_after_it(monkeypatch, source, remark):
    """The day had no row. The note made it the person's, so the farm's irrigation was not written
    into it and the next balance asked for the same water again."""
    _platform()
    from api.water_ledger_auto import applied_water_facts, provisional_automatic_runs

    seen = {}
    for order in ("water first", "note first"):
        async with Live(monkeypatch) as live:
            try:
                await _balance_two_days_ago(live)
                if order == "note first":
                    await _remark_on_yesterday(live, **remark)
                if source == "farm":
                    await _farm_recorded_yesterday(live, 13.0)
                else:
                    await _booked_yesterday(live, hour=7, mm=13.0)
                if order == "water first":
                    await _remark_on_yesterday(live, **remark)
                await live.report(0.0)
                await live.worker()
                row = await live.today_row()
                facts = await applied_water_facts(live.admin, live.field_id)
                held = (await provisional_automatic_runs(live.admin, live.field_id))["blocking"]
                stored = await live.admin.fetchrow(
                    "SELECT * FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
                    live.field_id,
                    _today() - _dt.timedelta(days=1),
                )
                assert {key: stored[key] for key in remark} == remark
                seen[order] = (row["depletion_mm"], facts["applied_water_status"], held)
            finally:
                await _remove_water(live)
    assert seen["note first"] == seen["water first"]
    assert seen["note first"][0] == pytest.approx(30 + 2 * row["etc_mm"] - 13, abs=0.02)


async def test_a_note_on_today_does_not_stop_todays_balance(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.post(stage="tillering", soil_moisture_pct=20.0)
        await live.worker()
        row = await live.today_row()
        assert row["depletion_mm"] is not None and row["soil_moisture_pct"] == 20.0


async def test_figures_without_water_or_balance_on_today_give_way_to_the_worker(monkeypatch):
    """As on a day the worker had already computed: the registry names what it writes over."""
    said = {"et0_mm": 1.0, "kc": 0.11, "etc_mm": 0.11}
    after = []
    for worker_first in (False, True):
        async with Live(monkeypatch) as live:
            if worker_first:
                await live.worker()
            await live.post(decision="do not irrigate", stage="ripening", rain_mm=3.0, **said)
            assert (await live.today_row())["etc_mm"] == 0.11
            await live.worker()
            row = await live.today_row()
            assert row["created_by"] != live.farmer
            assert not [key for key, value in said.items() if row[key] == value]
            assert row["stage"] != "ripening" and row["rain_mm"] == 3.0
            after.append((row["decision"], row["rain_mm"], *(row[key] for key in said)))
    assert after[0] == after[1] and "do not irrigate" not in after[0][0]


@pytest.mark.parametrize("first", ["nothing", "note", "report", "worker", "persons_water"])
@pytest.mark.parametrize("beside", [{}, {"stage": "tillering"}, {"irrigation_mm": 9.0}], ids=str)
@pytest.mark.parametrize("figure", [{"confidence": 0.99}, {"deficit_mm": 77.0}], ids=str)
async def test_a_figure_without_a_balance_is_refused_whoever_came_first(
    monkeypatch, first, beside, figure
):
    """Else a person's 0.99 stands beside a balance they did not state, under the worker's name."""
    from fastapi import HTTPException

    async with Live(monkeypatch) as live:
        if first == "note":
            await live.post(stage="ripening")
        elif first == "report":
            await live.report(4.0)
        elif first == "worker":
            await live.worker()
        elif first == "persons_water":
            await live.post(irrigation_mm=4.0, stage="ripening")
        before = await live.today_row()
        with pytest.raises(HTTPException) as refused:
            await live.post(**figure, **beside)
        assert refused.value.status_code == 409
        assert refused.value.detail["error"] == "figure_without_balance"
        after = await live.today_row()
        assert (after and dict(after)) == (before and dict(before))


@pytest.mark.parametrize("figure", ["confidence", "deficit_mm"])
async def test_a_person_does_not_erase_the_workers_figure(monkeypatch, figure):
    from fastapi import HTTPException

    async with Live(monkeypatch) as live:
        await live.worker()
        before = await live.today_row()
        assert before[figure] is not None
        with pytest.raises(HTTPException) as refused:
            await live.post(stage="tillering", **{figure: None})
        assert refused.value.detail["error"] == "figure_without_balance"
        assert dict(await live.today_row()) == dict(before)


async def test_a_figure_is_refused_where_the_workers_balance_has_none(monkeypatch):
    from fastapi import HTTPException

    async with Live(monkeypatch) as live:
        await live.worker()
        await live.admin.execute(
            "UPDATE water_ledger SET confidence = NULL, deficit_mm = NULL"
            " WHERE field_id = $1 AND ledger_date = $2",
            live.field_id,
            _today(),
        )
        for figure in ({"confidence": 0.9}, {"deficit_mm": 77.0}):
            with pytest.raises(HTTPException) as refused:
                await live.post(**figure)
            assert refused.value.detail["fields"] == list(figure)
        await live.post(confidence=None, deficit_mm=None)
        row = await live.today_row()
        assert (row["confidence"], row["deficit_mm"]) == (None, None)


@pytest.mark.parametrize("balance", [12.0, 0.0])
async def test_a_confidence_on_a_balance_the_person_stated_is_kept(monkeypatch, balance):
    async with Live(monkeypatch) as live:
        for _again in range(2):  # an empty confidence says nothing, the second time as well
            await live.post(stage="tillering", confidence=None)
        await live.post(depletion_mm=balance)
        await live.post(confidence=0.8, deficit_mm=3.0)
        row = await live.today_row()
        stored = (row["created_by"], row["depletion_mm"], row["confidence"], row["deficit_mm"])
        assert stored == (live.farmer, balance, 0.8, 3.0)
        await live.post(depletion_mm=balance, confidence=0.7)
        assert (await live.today_row())["confidence"] == 0.7


@pytest.mark.parametrize("said", [{"depletion_mm": None}, {"decision": "a note"}], ids=str)
@pytest.mark.parametrize("confidence", [0.0, 0.9])
async def test_a_confidence_is_not_let_in_by_what_stands_beside_it(monkeypatch, said, confidence):
    """An entry that clears the balance leaves nothing for its confidence to describe."""
    from fastapi import HTTPException

    async with Live(monkeypatch) as live:
        if "depletion_mm" in said:
            await live.post(depletion_mm=12.0)
        before = await live.today_row()
        with pytest.raises(HTTPException) as refused:
            await live.post(confidence=confidence, **said)
        assert refused.value.detail["error"] == "figure_without_balance"
        after = await live.today_row()
        assert (after and dict(after)) == (before and dict(before))


@pytest.mark.parametrize(
    "body",
    [
        {"confidence": 0.9, "deficit_mm": None},
        {"confidence": None, "deficit_mm": 77.0},
        {"deficit_mm": 0.0},
        {"deficit_mm": 77.0, "depletion_mm": None},
    ],
    ids=str,
)
async def test_one_given_figure_is_enough_to_refuse_an_entry_without_a_balance(monkeypatch, body):
    from fastapi import HTTPException

    async with Live(monkeypatch) as live:
        for stated in (False, True):
            if stated and "depletion_mm" not in body:
                break  # on a stated day these are allowed
            if stated:
                await live.post(depletion_mm=12.0)
            before = await live.today_row()
            with pytest.raises(HTTPException) as refused:
                await live.post(**body)
            assert refused.value.detail["error"] == "figure_without_balance"
            after = await live.today_row()
            assert (after and dict(after)) == (before and dict(before))


async def test_an_empty_figure_is_refused_only_for_itself(monkeypatch):
    """The worker's row has a deficit and no confidence: an empty confidence erases nothing."""
    from fastapi import HTTPException

    async with Live(monkeypatch) as live:
        await live.worker()
        await live.admin.execute(
            "UPDATE water_ledger SET confidence = NULL WHERE field_id = $1 AND ledger_date = $2",
            live.field_id,
            _today(),
        )
        await live.post(confidence=None)
        with pytest.raises(HTTPException) as refused:
            await live.post(deficit_mm=None)
        assert refused.value.detail["error"] == "figure_without_balance"


async def test_a_deficit_on_a_past_day_needs_a_balance_too(monkeypatch):
    """The worker computes a past day no more: the figure would stay in the season's sum."""
    from fastapi import HTTPException

    async with Live(monkeypatch) as live:
        day = _today() - _dt.timedelta(days=3)
        req = live.router.WaterLedgerUpsertRequest(
            ledger_date=day.isoformat(), deficit_mm=77.0, stage="flowering"
        )
        with pytest.raises(HTTPException) as refused:
            await live.router.upsert_water_ledger(
                req=req, field_id=live.field_id, user=_user(live.tenant, live.farmer)
            )
        assert refused.value.detail["error"] == "figure_without_balance"
        assert not await live.admin.fetchval(
            "SELECT count(*) FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
            live.field_id,
            day,
        )


async def test_a_confidence_is_judged_by_what_the_day_holds_when_its_turn_comes(monkeypatch):
    """Another writer holds the field and states the balance; the confidence waits for it."""
    _platform()
    from api.water_ledger_compute import lock_field_ledger

    async with Live(monkeypatch) as live:
        async with live.admin_pool.acquire() as holder:
            async with holder.transaction():
                await lock_field_ledger(holder, live.field_id)
                pid = await holder.fetchval("SELECT pg_backend_pid()")
                entry = asyncio.create_task(live.post(confidence=0.8))
                waiting = 0
                for _ in range(400):
                    waiting = await live.admin.fetchval(
                        "SELECT count(*) FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid))",
                        pid,
                    )
                    if waiting or entry.done():
                        break
                    await asyncio.sleep(0.05)
                assert waiting and not entry.done(), "the entry did not wait for the field"
                await holder.execute(
                    "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm,"
                    " created_by) VALUES ($1::uuid, $2, $3, 12.0, $4)",
                    live.tenant,
                    live.field_id,
                    _today(),
                    live.farmer,
                )
            await asyncio.wait_for(entry, 20)
        row = await live.today_row()
        assert (row["depletion_mm"], row["confidence"]) == (12.0, 0.8)


@pytest.mark.parametrize("stated", [{"irrigation_mm": 5.0}, {"depletion_mm": 12.0}])
async def test_a_day_opened_with_its_water_or_balance_stays_the_persons(monkeypatch, stated):
    async with Live(monkeypatch) as live:
        await live.post(stage="tillering", **stated)
        row = await live.today_row()
        assert row["created_by"] == live.farmer
        await live.worker()
        assert dict(await live.today_row()) == dict(row)


@pytest.mark.parametrize("remark", _REMARKS, ids=lambda body: next(iter(body)))
async def test_a_remark_does_not_turn_a_booking_into_the_days_whole_water(monkeypatch, remark):
    """6 mm were booked, and a valve gave 20 mm that no booking holds. A remark is no statement
    that 6 mm were all there was."""
    _platform()
    from api.water_ledger_auto import applied_water_facts, provisional_automatic_runs

    async with Live(monkeypatch) as live:
        try:
            await _balance_two_days_ago(live)
            await _booked_yesterday(live, hour=8, mm=6.0)
            run = await _valve_ran_yesterday(live, hour=5, minutes=60, mm=20.0)
            await _remark_on_yesterday(live, **remark)
            await live.report(0.0)
            await live.worker()
            facts = await applied_water_facts(live.admin, live.field_id)
            held = (await provisional_automatic_runs(live.admin, live.field_id))["blocking"]
            assert held == [run]
            assert facts["applied_water_status"] != "recorded", facts
        finally:
            await _remove_water(live)


@pytest.mark.parametrize("remark", _REMARKS, ids=lambda body: next(iter(body)))
async def test_a_day_with_a_remark_is_still_one_the_worker_never_computed(monkeypatch, remark):
    """For a booking that reaches it later, and for a person who then states the day's water."""
    async with Live(monkeypatch) as live:
        try:
            await _balance_two_days_ago(live)
            first = await _booked_yesterday(live, hour=7, mm=4.0)
            await _remark_on_yesterday(live, **remark)
            second = await _booked_yesterday(live, hour=11, mm=9.0)
            chain = ("ledger_chain_stale_from", "ledger_recomputed_dates", "ledger_limitations")
            assert [second.get(key) for key in chain] == [first.get(key) for key in chain]

            await _remark_on_yesterday(live, irrigation_mm=20.0, stage="tillering")
            row = await live.admin.fetchrow(
                "SELECT created_by, irrigation_mm, irrigation_reported_by FROM water_ledger"
                " WHERE field_id = $1 AND ledger_date = $2",
                live.field_id,
                _today() - _dt.timedelta(days=1),
            )
            assert tuple(row) == (live.farmer, 20.0, None)
        finally:
            await _remove_water(live)


async def test_a_balance_cleared_later_still_names_its_forecast_rain(monkeypatch):
    """Today's balance was computed on yesterday's, forecast rain included. Clearing yesterday's
    balance afterwards takes that rain out of nothing."""
    _platform()
    from api.water_ledger_auto import AUTO_CREATED_BY, resolve_forecast_rain_in_chain

    async with Live(monkeypatch) as live:
        await _note_yesterday(live, depletion_mm=40.0, irrigation_mm=0.0)
        await live.admin.execute(
            "UPDATE water_ledger SET created_by = $2, decision = 'auto:daily_balance', taw_mm = 90,"
            " rain_mm = 20, rain_source = 'forecast'"
            " WHERE field_id = $1 AND ledger_date = $3",
            live.field_id,
            AUTO_CREATED_BY,
            _today() - _dt.timedelta(days=1),
        )
        await live.post(irrigation_mm=0.0)
        await live.worker()
        before = (await live.today_row())["depletion_mm"]
        named = {
            "forecast_rain_mm": 20.0,
            "forecast_rain_days": [str(_today() - _dt.timedelta(days=1))],
        }
        assert await resolve_forecast_rain_in_chain(live.admin, live.field_id) == named
        await _remark_on_yesterday(live, depletion_mm=None)
        assert before is not None and (await live.today_row())["depletion_mm"] == before
        assert await resolve_forecast_rain_in_chain(live.admin, live.field_id) == named


async def test_clearing_a_figure_does_not_take_the_day_from_the_worker(monkeypatch):
    """An irrigation of null states no water: the day still waits to be computed."""
    _platform()
    from api.water_ledger_auto import AUTO_CREATED_BY

    async with Live(monkeypatch) as live:
        await _balance_two_days_ago(live)
        await _farm_recorded_yesterday(live, 4.0)
        await _remark_on_yesterday(live, irrigation_mm=None, stage="tillering")
        assert AUTO_CREATED_BY == await live.admin.fetchval(
            "SELECT created_by FROM water_ledger WHERE field_id = $1 AND ledger_date = $2",
            live.field_id,
            _today() - _dt.timedelta(days=1),
        )


async def test_farm_water_on_a_day_a_remark_once_took_holds_the_field(monkeypatch):
    """As the code before this one left it: the farm's figure on a person's row, which the
    projection no longer writes. A record made since is not in it."""
    _platform()
    from api.water_ledger_auto import provisional_automatic_runs

    async with Live(monkeypatch) as live:
        try:
            await _balance_two_days_ago(live)
            first = await _farm_recorded_yesterday(live, 4.0)
            await live.admin.execute(
                "UPDATE water_ledger SET created_by = $2, irrigation_reported_by = NULL"
                " WHERE field_id = $1 AND irrigation_source = 'farm_ledger'",
                live.field_id,
                live.farmer,
            )
            later = await _farm_recorded_yesterday(live, 9.0)
            await live.report(0.0)
            await live.worker()
            held = (await provisional_automatic_runs(live.admin, live.field_id))["blocking"]
            assert held == sorted([first, later])
        finally:
            await _remove_water(live)


async def test_forecast_rain_on_a_skipped_day_is_nobodys_statement(monkeypatch):
    async with Live(monkeypatch) as live:
        await _note_yesterday(live, rain_mm=20.0)
        await live.admin.execute(
            "UPDATE water_ledger SET rain_source = 'forecast' WHERE field_id = $1"
            " AND rain_mm IS NOT NULL",
            live.field_id,
        )
        await live.worker()
        assert (await live.today_row())["deficit_mm"] > 0


async def test_a_skipped_day_without_an_author_is_still_counted(monkeypatch):
    seen = {}
    for mm in (0.0, 9.0):
        async with Live(monkeypatch) as live:
            await _note_yesterday(live, irrigation_mm=mm, stage="tillering")
            await live.admin.execute(
                "UPDATE water_ledger SET created_by = NULL WHERE field_id = $1 AND ledger_date < $2"
                " AND stage IS NOT NULL",
                live.field_id,
                _today(),
            )
            await live.worker()
            seen[mm] = (await live.today_row())["depletion_mm"]
    assert seen[0.0] - seen[9.0] == pytest.approx(9.0)


async def test_another_tenants_report_is_404_and_changes_nothing(monkeypatch):
    from fastapi import HTTPException

    async with Live(monkeypatch) as live:
        await live.worker()
        before = dict(await live.today_row())
        with pytest.raises(HTTPException) as caught:
            await live.report(50.0, tenant=live.other_tenant)
        assert caught.value.status_code == 404, caught.value.detail
        assert dict(await live.today_row()) == before, "a foreign report changed the row"


async def test_grading_a_capped_day_again_does_not_hold_the_field(monkeypatch):
    """Only the confidence of the capped day is written again. The old booking after it stands on
    the same balance as before, so the days since are not in doubt."""
    from api.water_ledger_auto import applied_water_facts

    noon = _dt.time(12, tzinfo=_dt.UTC)
    days = [
        # days ago, balance, etc, water, decision, confidence, author
        (5, 88.0, None, 0.0, None, None, "a-person"),
        (4, 90.0, 5.0, 0.0, "auto:depletion_capped_at_taw", 0.7, "water-balance-auto"),
        (3, 70.0, None, 20.0, "measured_as_applied", None, "as_applied:old"),
        (2, 75.0, 5.0, 0.0, "auto:daily_balance", 0.7, "water-balance-auto"),
        (1, 80.0, 5.0, 0.0, "auto:daily_balance", 0.7, "water-balance-auto"),
    ]
    async with Live(monkeypatch) as live:
        await live.admin.execute("DELETE FROM water_ledger WHERE field_id = $1", live.field_id)
        for ago, dr, etc, water, decision, confidence, author in days:
            day = _today() - _dt.timedelta(days=ago)
            worker = author == "water-balance-auto"
            await live.admin.execute(
                "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, et0_mm, kc, etc_mm,"
                " rain_mm, irrigation_mm, depletion_mm, deficit_mm, decision, confidence,"
                " created_by, irrigation_reported_by, taw_mm, raw_mm, rain_source, created_at,"
                " updated_at) VALUES ($1::uuid, $2, $3, 5, 1, $4, 0, $5, $6, $7, $8, $9, $10,"
                " $11, $12, $13, $14, $15, $15)",
                live.tenant,
                live.field_id,
                day,
                etc,
                water,
                dr,
                dr - 45.0 if worker else None,
                decision,
                confidence,
                author,
                live.farmer if worker else None,
                90.0 if worker else None,
                45.0 if worker else None,
                "reanalysis" if worker else None,
                _dt.datetime.combine(day, noon),
            )
        await live.report(0.0)
        await live.worker()
        graded = await live.admin.fetchrow(
            "SELECT confidence, depletion_mm, updated_at::date AS day FROM water_ledger"
            " WHERE field_id = $1 AND ledger_date = $2",
            live.field_id,
            _today() - _dt.timedelta(days=4),
        )
        assert (graded["confidence"], graded["depletion_mm"]) == (0.4, 90.0)
        assert graded["day"] == _today() - _dt.timedelta(days=4)
        facts = await applied_water_facts(live.admin, live.field_id)
        assert (facts["applied_water_status"], facts["applied_water_hold"]) == ("recorded", None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "explained", "status"),
    [(100.01, True, "recorded"), (130.0, True, "recorded"), (130.0, False, "inherited_unknown")],
)
async def test_a_stored_balance_beyond_the_soil_is_put_right_or_holds_the_field(
    monkeypatch, stored, explained, status
):
    """What the day before explains is put right; what no day explains is not built upon. The row
    says that it was changed only when its balance moved by more than rounding."""
    from api.water_ledger_auto import applied_water_facts

    noon = _dt.time(12, tzinfo=_dt.UTC)
    days = [(3, 98.0, "a-person"), (2, stored, "water-balance-auto")]
    days = days if explained else days[1:]
    async with Live(monkeypatch) as live:
        await live.admin.execute("DELETE FROM water_ledger WHERE field_id = $1", live.field_id)
        for ago, dr, author in [*days, (1, 100.0, "water-balance-auto")]:
            day = _today() - _dt.timedelta(days=ago)
            worker = author == "water-balance-auto"
            await live.admin.execute(
                "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, et0_mm, kc, etc_mm,"
                " rain_mm, irrigation_mm, depletion_mm, deficit_mm, decision, confidence,"
                " created_by, irrigation_reported_by, taw_mm, raw_mm, rain_source, created_at,"
                " updated_at) VALUES ($1::uuid, $2, $3, 5, 1, 5, 0, 0, $4, 0, $5, 0.4, $6, $7,"
                " 100.006, 50, 'reanalysis', $8, $8)",
                live.tenant,
                live.field_id,
                day,
                dr,
                "auto:depletion_capped_at_taw" if worker else None,
                author,
                live.farmer if worker else None,
                _dt.datetime.combine(day, noon),
            )
        await live.report(0.0)
        await live.worker()
        kept, changed = await live.admin.fetchrow(
            "SELECT depletion_mm, updated_at::date FROM water_ledger"
            " WHERE field_id = $1 AND ledger_date = $2",
            live.field_id,
            _today() - _dt.timedelta(days=2),
        )
        assert kept == (100.006 if explained else stored)
        assert (changed == _today() - _dt.timedelta(days=2)) == (stored < 101)
        facts = await applied_water_facts(live.admin, live.field_id)
        assert facts["applied_water_status"] == status
