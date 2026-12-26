"""Random histories of one field's water against an independent model of its root zone, live PG.

Every finding on the applied-water status so far was a sequence nobody had written down: an entry
dated ahead, the same figure sent twice, a report for a day already computed. Here a seeded
generator writes the sequences. The platform's own code runs on the migrated schema (the
water-ledger route under a NOBYPASSRLS role, the hourly worker, the farm projection, the verified
booking), and a model kept by this file alone says how much water the field really got.

The model knows the ledger's dates, its ETc and its declared starts, and none of its rules about
water: it keeps the list of irrigations, when each ended, and what people stated and when. After
every step:

* the field is ``recorded``, or nothing holds it, only when the newest balance is the model's: a
  litre missing since the last start would leave the stored depletion higher;
* a person's depletion is still theirs;
* the stored depletion is never below the model's: no water counted twice.

A step is one event of a simulated clock (both ``now()`` in SQL and ``datetime.now``). Only the
weather, the crop coefficient's input dates and the probe's reading are supplied; whether a
reading may start a day is still the platform's answer.

``RANDOM_WATER_HISTORIES`` runs more histories, ``RANDOM_WATER_SEED`` starts at another seed: a
failure prints the seed and the steps that led to it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import heapq
import json
import os
import random
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

pytestmark = [pytest.mark.integration]

_CERTIFICATION_REQUIRED = os.getenv("AUTOMATIC_AS_APPLIED_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg", reason="asyncpg is not installed")

_ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or ""
_APP_DSN = os.getenv("TEST_DATABASE_URL") or ""
if not (_ADMIN_DSN and _APP_DSN) and _CERTIFICATION_REQUIRED:
    raise RuntimeError("AUTOMATIC_AS_APPLIED_CERTIFICATION_REQUIRED=1 without a database")
pytestmark.append(
    pytest.mark.skipif(
        not (_ADMIN_DSN and _APP_DSN),
        reason="needs TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL (live DB, restricted role)",
    )
)

_HISTORIES = int(os.getenv("RANDOM_WATER_HISTORIES", "25"))
_FIRST_SEED = int(os.getenv("RANDOM_WATER_SEED", "20261224"))
#: Histories that once showed a fault: a manual irrigation that stops after the last day.
_KNOWN_SEEDS = (77310206,) if "RANDOM_WATER_SEED" not in os.environ else ()
_DAYS = 8
_TZ = ZoneInfo("Asia/Aden")
_MIN = dt.timedelta(minutes=1)
_DAY = dt.timedelta(days=1)
_KINDS = {"run", "automatic", "manual", "farm", "by_hand", "tap"}
_NEVER = dt.datetime(9000, 1, 1, tzinfo=dt.UTC)
_ROUNDING_MM = 0.15  # two decimals on each of the days of a history
_REAL = dt.datetime
_PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
_DIGEST = "a" * 64
#: What the route wrote before a past day's entry was carried into the balances after it.
_WRITE_BEFORE_CARRY = Path(__file__).parent / "fixtures" / "water_ledger_upsert_before_carry.sql"


@dataclass
class Water:
    """One irrigation that happened, whatever the platform was told about it."""

    kind: str
    mm: float
    day: dt.date  # the ledger's day of it
    ended: dt.datetime = _NEVER

    @property
    def last_day(self) -> dt.date:
        return self.ended.astimezone(_TZ).date()


@dataclass
class Model:
    """The field's root zone, from the irrigations and from what people stated about it."""

    waters: list[Water] = field(default_factory=list)
    stated: dict[dt.date, tuple[float, dt.datetime]] = field(default_factory=dict)
    measured: dict[dt.date, tuple[float, dt.datetime]] = field(default_factory=dict)
    #: The rain of each past day, as far as the archive has told the worker.
    fell: dict[dt.date, float] = field(default_factory=dict)

    def rain(self, day: dt.date, rows: dict) -> float:
        """The day's effective rain: the archive's, or the forecast the ledger says it rests on.

        A day after skipped ones keeps its forecast, and a skipped day has none: the platform
        says both (``ledger_chain_forecast_rain``, ``missing_days_consumption_estimated``).
        """
        from api.water_balance import _effective_rain

        row = rows.get(day)
        if row is None or not (row["decision"] or "").startswith("auto:"):
            return 0.0
        estimated = "missing_days_consumption_estimated" in row["decision"]
        fell = row["rain_mm"] if estimated else self.fell.get(day, row["rain_mm"])
        return _effective_rain(fell or 0.0)

    def applied(self, day: dt.date, by: dt.datetime) -> float:
        """What a person who watched the field knows of ``day`` at the time ``by``."""
        return round(sum(w.mm for w in self.waters if w.day == day and w.ended <= by), 2)

    def depletion(self, rows: dict, newest: dt.date, today: dt.date) -> float | None:
        """End of ``newest``, less the water that followed. ``None``: no known start."""
        starts = [(d, 1) for d in self.stated if d <= newest]
        for d, row in rows.items():
            decision = row["decision"] or ""
            if "bootstrap_assumed" in decision or "from_calibrated_sensor" in decision:
                starts.append((d, 0))
        if not starts:
            return None
        start, by_person = max(starts)
        waters = [w for w in self.waters if w.day <= today and w.mm]
        if by_person:
            level, at = self.stated[start]
            late = (w for w in waters if w.day <= start and (w.ended > at or w.last_day > start))
            level = max(level - sum(w.mm for w in late), 0.0)
            day = start + _DAY
        else:
            level, day = 0.0, start
            if "from_calibrated_sensor" in rows[start]["decision"]:
                level, at = self.measured[start]
                late = (w for w in waters if w.day < start and w.ended > at)
                level = max(level - sum(w.mm for w in late), 0.0)
        while day <= newest:
            computed = next(rows[d] for d in sorted(rows) if d >= day and rows[d]["etc_mm"])
            level += computed["etc_mm"] - self.rain(day, rows)
            level -= sum(w.mm for w in waters if w.day == day)
            level = min(max(level, 0.0), computed["taw_mm"])
            day += _DAY
        return max(level - sum(w.mm for w in waters if w.day > newest), 0.0)


class _Kind(type):
    def __instancecheck__(cls, other):
        return isinstance(other, _REAL)


def _clock(history):
    class Clock(_REAL, metaclass=_Kind):
        @classmethod
        def now(cls, tz=None):
            return history.now.astimezone(tz) if tz else history.now.replace(tzinfo=None)

    return Clock


class History:
    """One field, its events in time order, and the platform they reach."""

    days = _DAYS
    #: The share of days without weather: nothing is computed on them.
    skipped = 0.15
    #: How many days back a person dates a new balance.
    states_back = (-1, 0, 0, 0, 1, 1, 2, 3)
    #: The share of days whose water a person reports in the evening, and what else happens a day.
    evenings = 0.6
    actions = range(1, 4)

    def __init__(self, live, seed: int):
        self.live, self.rng, self.seed = live, random.Random(seed), seed
        self.model = Model()
        self.log: list[str] = []
        self.events: list = []
        self.claims = self.recorded = 0
        self.kinds: set[str] = set()
        self.tenant = str(uuid.uuid4())
        self.field = f"wl-history-{uuid.uuid4().hex[:10]}"
        self.first = _REAL.now(_TZ).date() - 12 * _DAY
        self.now = self.midnight(0)
        self.reports: dict[dt.date, float] = {}
        self.taps: dict[str, list[Water]] = {}  # the platform's valves, and what runs from them
        self.from_before: dict = {}  # the balances stated through the older code

    # ── the clock ──
    @property
    def today(self) -> dt.date:
        return self.now.astimezone(_TZ).date()

    def at(self, when: dt.datetime, what, *args):
        heapq.heappush(self.events, (when, len(self.events) + self.rng.random(), what, args))

    def say(self, text: str):
        self.log.append(f"{self.now.astimezone(_TZ):%m-%d %H:%M} {text}")

    async def planted(self, sql: str, *args):
        async with self.live.admin.acquire() as conn, conn.transaction():
            await conn.execute("SET LOCAL session_replication_role = replica")
            await conn.execute(sql, *args)

    def user(self):
        from core.canonical_schemas import UserRole, UserSchema

        return UserSchema(
            user_id="farmer", tenant_id=self.tenant, role=UserRole.MANAGER, name_ar="م"
        )

    async def run(self):
        await self.live.set_clock(self)
        await self.planted(
            "INSERT INTO fields (field_id, name, tenant_id, lat, lon, crop, elevation_m, area_ha,"
            " irrigation_efficiency_pct) VALUES ($1, $1, $2::uuid, 15.35, 44.2, 'wheat', 2250, 1,"
            " 100)",
            self.field,
            self.tenant,
        )
        await self.planted(
            "INSERT INTO seasons (season_id, tenant_id, field_id, crops, sowing_date, status)"
            " VALUES ($1, $2::uuid, $1, '[\"wheat\"]'::jsonb, $3, 'active')",
            self.field,
            self.tenant,
            self.first - 40 * _DAY,
        )
        self.plan()
        while self.events and self.events[0][0] < self.midnight(self.days):  # the rest: ``ends``
            when, _order, what, args = heapq.heappop(self.events)
            self.now = max(when, self.now + dt.timedelta(seconds=1))  # one thing at a time
            await self.live.set_clock(self)
            await what(*args)
            await self.check()
        await self.ends()

    async def ends(self):
        """Whatever happened, a balance stated once all the water has ended holds the field no
        longer: nothing is held for good."""
        self.now = max(self.now, self.midnight(self.days))
        stops = (self.run_ends, self.tap_closes, self.manual_stops, self.valve_closes)
        for _when, _order, what, args in sorted(self.events):
            if what in stops:
                self.now += _MIN
                await self.live.set_clock(self)
                await what(*args)
        for tap, waters in self.taps.items():
            if waters:
                await self.tap_closes(tap)
        for water in self.model.waters:
            water.ended = self.now if water.ended == _NEVER else water.ended
        await self.planted(  # a run without a valve has nothing that ends it but itself
            "UPDATE irrigation_runs SET stopped_at = $2, status = 'completed'"
            " WHERE field_id = $1 AND valve_id IS NULL AND status = 'running'",
            self.field,
            self.now,
        )
        self.now += 60 * _MIN  # past the firmware's own limit
        await self.live.set_clock(self)
        # An entry may be dated ahead: the next one is for its day.
        day = max([self.today, *(d for d in await self.rows())])
        self.model.stated[day] = (50.0, self.now)
        await self.post(day, depletion_mm=50.0)
        await self.check()
        assert (held := await self.held()) == [], f"held for good: {held}"

    async def held(self) -> list[str]:
        from api.platform_runtime import tenant_connection

        async with tenant_connection(self.user()) as conn:
            return (await self.live.auto.provisional_automatic_runs(conn, self.field))["blocking"]

    def midnight(self, day: int) -> dt.datetime:
        return dt.datetime.combine(self.first + day * _DAY, dt.time(), _TZ).astimezone(dt.UTC)

    def plan(self):
        rng = self.rng
        kinds = [
            (self.run_opens, 4),
            (self.valve_opens, 3),
            (self.tap_opens, 1),
            (self.manual_starts, 2),
            (self.farm_record, 3),
            (self.person_reports, 5),
            (self.report_again, 2),
            (self.person_states, 3),
            (self.state_again, 2),
            (self.person_notes_moisture, 1),
        ]
        actions, weights = zip(*kinds, strict=True)
        for day in range(self.days):
            starts = self.midnight(day)
            if rng.random() < 0.12:
                self.at(starts + 5 * _MIN, self.probe_reads)
            if rng.random() < 1 - self.skipped:
                for minute in sorted(rng.sample(range(10, 1435), 4)):
                    self.at(starts + minute * _MIN, self.worker)
            if rng.random() < self.evenings:
                self.at(starts + rng.randrange(1200, 1400) * _MIN, self.person_reports, 0)
            for action in rng.choices(
                actions, weights, k=rng.randrange(self.actions.start, self.actions.stop)
            ):
                self.at(starts + rng.randrange(20, 1430) * _MIN, action)

    def amount(self) -> float:
        return round(self.rng.uniform(2.0, 14.0), 1)

    # ── the weather ──
    def forecast(self) -> float:
        return 0.0

    def archive(self, first: dt.date, last: dt.date) -> dict[dt.date, float] | None:
        """The rain that fell, or ``None``: no archive in this history."""

    # ── what the platform is told ──
    async def worker(self):
        self.say("worker")
        await self.live.workers.run_water_ledger_once(self.live.admin)
        rows = await self.rows()
        row = rows.get(self.today)
        if row and row["created_by"] == "water-balance-auto" and "bootstrap" in row["decision"]:
            earlier = [
                r
                for d, r in rows.items()
                if d < self.today
                and not (r["created_by"] == "water-balance-auto" and r["decision"] is None)
            ]
            assert not earlier or earlier[-1]["depletion_mm"] is None, "restarted over a balance"

    async def probe_reads(self):
        value, at = round(self.rng.uniform(5.0, 45.0), 1), self.now - 10 * _MIN
        self.say(f"probe reads {value} mm")
        self.model.measured[self.today] = (value, at)

    async def run_opens(self):
        run, water = uuid.uuid4(), Water("run", self.amount(), self.today)
        self.say(f"run {str(run)[:4]} opens")
        self.model.waters.append(water)
        await self.planted(
            "INSERT INTO irrigation_runs (id, tenant_id, field_id, started_at, status)"
            " VALUES ($1, $2::uuid, $3, $4, 'running')",
            run,
            self.tenant,
            self.field,
            self.now,
        )
        if self.rng.random() < 0.95:
            self.at(self.now + self.rng.randrange(5, 90) * _MIN, self.run_ends, run, water)

    async def run_ends(self, run, water: Water):
        case = self.rng.choices(["known", "unmeasured", "zero", "aborted"], [6, 2, 1, 1])[0]
        self.say(f"run {str(run)[:4]} ends, {case} ({water.mm} mm)")
        water.ended = self.now
        if case == "zero":
            water.mm = 0.0
        await self.planted(
            "UPDATE irrigation_runs SET stopped_at = $2, status = $3, volume_mm = $4 WHERE id = $1",
            run,
            self.now,
            "aborted" if case == "aborted" else "completed",
            None if case == "unmeasured" else water.mm,
        )

    async def tap_opens(self):
        """OPEN through the platform's own route, often for a valve that is open already."""
        if len(self.taps) < 2:
            out = await self.live.valves.register_valve(
                self.live.valves.ValveRequest(name="v", field_id=self.field), None, self.user()
            )
            self.taps[out["valve_id"]] = []
        tap = self.rng.choice(sorted(self.taps))
        for _ in range(self.rng.choice([1, 2, 2])):
            water = Water("tap", self.amount(), self.today)
            self.say(f"{tap} opens ({water.mm} mm)")
            self.taps[tap].append(water)
            self.model.waters.append(water)
            await self.tap(tap, "open")
            self.now += dt.timedelta(seconds=1)
            await self.live.set_clock(self)
        if self.rng.random() < 0.9:
            self.at(self.now + self.rng.randrange(5, 1500) * _MIN, self.tap_closes, tap)

    async def tap(self, tap: str, status: str):
        request = self.live.valves.ValveStateRequest(status=status)
        await self.live.valves.set_valve_state(tap, request, None, self.user())

    async def tap_closes(self, tap: str):
        """By the route; as the route did before (it ended the newest run); or with no run ended."""
        how = self.rng.choices(["now", "newest_only", "no_run"], [5, 4, 1])[0]
        self.say(f"{tap} closes, {how}")
        for water in self.taps[tap]:
            water.ended = self.now
        self.taps[tap] = []
        if how == "now":
            return await self.tap(tap, "closed")
        await self.planted(
            "UPDATE irrigation_valves SET status = 'closed', last_changed_at = $2"
            " WHERE valve_id = $1",
            tap,
            self.now,
        )
        if how == "newest_only":
            await self.planted(
                "UPDATE irrigation_runs SET stopped_at = $2, status = 'completed' WHERE id = ("
                "SELECT id FROM irrigation_runs WHERE valve_id = $1 AND status = 'running'"
                " ORDER BY started_at DESC LIMIT 1)",
                tap,
                self.now,
            )

    async def valve_opens(self):
        """An automatic irrigation: a dispatched command, or a run registered from its receipts."""
        plan, water = f"plan-{uuid.uuid4().hex[:8]}", Water("automatic", self.amount(), self.today)
        # Without a close it ends at the firmware's own limit.
        water.ended = self.now + 30 * _MIN
        water.day = water.last_day
        if self.rng.random() < 0.35:
            state = self.rng.choice(["published", "device_acked", "expired", "device_rejected"])
            self.say(f"{plan} dispatched, {state} ({water.mm} mm)")
            if state != "device_rejected":
                self.model.waters.append(water)
            await self.planted(
                "INSERT INTO device_commands_log (tenant_id, device_id, command, payload, status,"
                " triggered_by, command_id, delivery_state, queued_at, published_at, sent_at,"
                " ack_deadline, device_acked_at, device_rejected_at, expired_at) VALUES ($1::uuid, $2, 'open', $3::jsonb, 'sent',"
                " 'decision_dispatch', $4, $5::text, $6, $6, $6, $6,"
                " CASE WHEN $5::text = 'device_acked' THEN $6::timestamptz END,"
                " CASE WHEN $5::text = 'device_rejected' THEN $6::timestamptz END,"
                " CASE WHEN $5::text = 'expired' THEN $6::timestamptz END)",
                self.tenant,
                f"valve-{self.field}",
                json.dumps({"execution_plan_id": plan, "field_id": self.field}),
                f"cmd-{plan}",
                state,
                self.now,
            )
            return
        self.say(f"{plan} opens ({water.mm} mm)")
        self.model.waters.append(water)
        run = uuid.uuid4()
        await self.planted(
            "INSERT INTO as_applied_irrigation_runs (id, tenant_id, field_id, season_id,"
            " machine_id, controller_id, decision_id, authorization_id, execution_plan_id,"
            " plan_digest, planned_depth_mm, planned_volume_m3, planned_area_ha,"
            " irrigation_capability_digest, commissioning_certification_digest,"
            " decision_content_digest, application_profile, actuator_device_id) VALUES ($1, $2::uuid,"
            " $3, $3, $1, $1, 'd', 'a', $4, $5, 5, 50, 1, $5, $5, $5, 'fixed_block_valve', 'valve')",
            run,
            self.tenant,
            self.field,
            plan,
            _DIGEST,
        )
        await self.receipt(run, "accepted")
        if self.rng.random() < 0.9:
            self.at(self.now + 20 * _MIN, self.valve_closes, run, plan, water)

    async def receipt(self, run, state: str):
        await self.planted(
            "INSERT INTO as_applied_irrigation_receipts (tenant_id, run_id, controller_id,"
            " receipt_id, state, sequence_number, observed_at, controller_command_digest,"
            " payload_digest, receipt_digest) VALUES ($1::uuid, $2, $2, $3, $4, $5, $6, $7, $7,"
            " $8)",
            self.tenant,
            run,
            uuid.uuid4().hex,
            state,
            int(self.now.timestamp()),
            self.now,
            _DIGEST,
            uuid.uuid4().hex * 2,
        )

    async def valve_closes(self, run, plan: str, water: Water):
        self.say(f"{plan} closes")
        water.ended, water.day = self.now, self.today
        await self.receipt(run, "completed")
        if self.rng.random() < 0.75:
            wait = self.rng.choice([5, 60, 600, 1500, 3000]) * _MIN
            self.at(self.now + wait, self.verified_water, run, plan, water)

    async def book(self, water: Water, reporter: str) -> dict:
        from api.platform_runtime import tenant_connection

        async with tenant_connection(self.user()) as conn:
            return await self.live.runtime.book_verified_irrigation(
                conn,
                field_id=self.field,
                observed_at=water.ended,
                gross_depth_mm=water.mm,
                reporter=reporter,
            )

    async def verified_water(self, run, plan: str, water: Water):
        digest = uuid.uuid4().hex * 2
        out = await self.book(water, f"as_applied:{digest}")
        status = "reconciled" if out["ledger_booked"] else "persisted"
        self.say(f"{plan} verified: {status} on {out['ledger_date']}")
        await self.planted(
            "INSERT INTO irrigation_water_ledger_reconciliations (tenant_id, run_id, field_id,"
            " season_id, execution_plan_id, as_applied_digest, ledger_event_digest, ledger_date,"
            " applied_depth_mm, applied_volume_m3, status, payload) VALUES ($1::uuid, $2, $3, $3,"
            " $4, $5, $5, $6, $7, 1, $8, '{}')",
            self.tenant,
            run,
            self.field,
            plan,
            digest,
            out["ledger_date"],
            water.mm,
            status,
        )

    async def manual_starts(self):
        execution, water = uuid.uuid4(), Water("manual", self.amount(), self.today)
        self.say(f"manual {str(execution)[:4]} starts ({water.mm} mm)")
        self.model.waters.append(water)
        await self.planted(
            "INSERT INTO irrigation_manual_executions (execution_id, tenant_id, field_id,"
            " season_id, system_id, recommendation_id, recommendation_digest, execution_mode,"
            " state, target_depth_mm, target_volume_m3, valid_from, valid_until, started_at,"
            " idempotency_key, created_by) VALUES ($1, $2::uuid, $3, $3, 's', 'r', $4,"
            " 'manual_measured', 'started', 5, 50, $5, $5, $5, $1::uuid::text, 'farmer')",
            execution,
            self.tenant,
            self.field,
            _DIGEST,
            self.now,
        )
        self.at(self.now + self.rng.randrange(10, 60) * _MIN, self.manual_stops, execution, water)

    async def manual_stops(self, execution, water: Water):
        state = self.rng.choice(["stopped", "confirmed", "verified", "verified", "cancelled"])
        self.say(f"manual {str(execution)[:4]} ends, {state}")
        water.ended, water.day = self.now, self.today
        await self.planted(
            "UPDATE irrigation_manual_executions SET state = $2, stopped_at = $3"
            " WHERE execution_id = $1",
            execution,
            state,
            self.now,
        )
        if state == "verified":
            wait = self.rng.choice([5, 60, 1500]) * _MIN
            self.at(self.now + wait, self.manual_reconciled, execution, water)

    async def manual_reconciled(self, execution, water: Water):
        digest = uuid.uuid4().hex * 2
        out = await self.book(water, f"manual_as_applied:{digest}")
        self.say(f"manual {str(execution)[:4]} booked: {out['ledger_booked']}")
        if not out["ledger_booked"]:
            return
        await self.planted(
            "INSERT INTO irrigation_manual_ledger_reconciliations (tenant_id, execution_id,"
            " field_id, season_id, ledger_date, applied_depth_mm, applied_volume_m3,"
            " as_applied_digest, verification_digest, ledger_event_digest, payload, reconciled_by)"
            " VALUES ($1::uuid, $2, $3, $3, $4, $5, 1, $6, $6, $6, '{}', 'farmer')",
            self.tenant,
            execution,
            self.field,
            out["ledger_date"],
            water.mm,
            digest,
        )
        await self.planted(
            "UPDATE irrigation_manual_executions SET state = 'reconciled' WHERE execution_id = $1",
            execution,
        )

    async def farm_record(self):
        from api.platform_runtime import tenant_connection
        from api.water_ledger_compute import project_farm_water_to_ledger

        day = max(self.today - self.rng.choice([0, 0, 1, 2]) * _DAY, self.first)
        operation, water = uuid.uuid4().hex, Water("farm", self.amount(), day)
        water.ended = min(self.now, self.day_ends(day))
        measured = self.rng.random() < 0.75
        self.model.waters.append(water)
        await self.planted(
            "INSERT INTO farm_operation_ledger (operation_id, tenant_id, field_id, operation_type,"
            " operation_date, status, created_at, updated_at) VALUES ($1, $2::uuid, $3,"
            " 'irrigation', $4, 'completed', $5, $5)",
            operation,
            self.tenant,
            self.field,
            day,
            self.now,
        )
        await self.planted(
            "INSERT INTO farm_water_records (operation_id, tenant_id, field_id, record_date,"
            " water_volume_m3, hours_operated, measurement_method, created_at)"
            " VALUES ($1, $2::uuid, $3, $4, $5, 2, 'meter_net_root_zone', $6)",
            operation,
            self.tenant,
            self.field,
            day,
            water.mm * 10 if measured else None,
            self.now,
        )
        async with tenant_connection(self.user()) as conn:
            out = await project_farm_water_to_ledger(
                conn,
                tenant_id=self.tenant,
                field_id=self.field,
                record_date=day,
                reporter="farmer",
                auto_created_by="water-balance-auto",
            )
        self.say(f"farm record for {day}, {water.mm} mm, measured={measured}: {out['status']}")

    def day_ends(self, day: dt.date) -> dt.datetime:
        return dt.datetime.combine(day + _DAY, dt.time(), _TZ).astimezone(dt.UTC) - _MIN

    async def post(self, day: dt.date, **body):
        self.say(f"person posts {body} for {day}")
        out = await self.live.router.upsert_water_ledger(
            req=self.live.router.WaterLedgerUpsertRequest(ledger_date=day.isoformat(), **body),
            field_id=self.field,
            user=self.user(),
        )
        assert out["persisted"] is True, out

    def day_total(self, day: dt.date) -> float:
        """What a person says of a day: all its water by now, some of it known to them alone."""
        if self.rng.random() < 0.5:
            starts = dt.datetime.combine(day, dt.time(), _TZ).astimezone(dt.UTC)
            latest = max(min(self.now, self.day_ends(day)), starts)
            ended = starts + (latest - starts) * self.rng.random() if day <= self.today else None
            self.model.waters.append(Water("by_hand", self.amount(), day, ended or self.now))
        self.reports[day] = self.model.applied(day, self.now)
        return self.reports[day]

    async def person_reports(self, back: int | None = None):
        back = self.rng.choice([-1, 0, 0, 1, 1, 2, 3]) if back is None else back
        day = max(self.today - back * _DAY, self.first)
        await self.post(day, irrigation_mm=self.day_total(day))

    async def report_again(self):
        """The outbox: the same report, whatever happened since."""
        if self.reports:
            day = self.rng.choice(sorted(self.reports))
            await self.post(day, irrigation_mm=self.reports[day])

    async def person_states(self):
        day = max(self.today - self.rng.choice(self.states_back) * _DAY, self.first)
        body = {"irrigation_mm": self.day_total(day)} if self.rng.random() < 0.2 else {}
        value = round(self.rng.uniform(0.0, 45.0), 1)
        if self.model.stated.get(day, (None,))[0] == value:
            return
        self.model.stated[day] = (value, self.now)
        await self.post(day, depletion_mm=value, **body)

    async def state_again(self):
        if self.model.stated:
            day = self.rng.choice(sorted(self.model.stated))
            body = {"irrigation_mm": self.day_total(day)} if self.rng.random() < 0.3 else {}
            await self.post(day, depletion_mm=self.model.stated[day][0], **body)

    async def person_notes_moisture(self):
        day = max(self.today - self.rng.choice([0, 1]) * _DAY, self.first)
        await self.post(day, soil_moisture_pct=30.0)

    # ── what the platform says ──
    async def rows(self) -> dict:
        found = await self.live.admin.fetch(
            "SELECT * FROM water_ledger WHERE field_id = $1 ORDER BY ledger_date", self.field
        )
        return {r["ledger_date"]: r for r in found}

    async def check(self):
        from api.irrigation_state_guard import fetch_latest_ledger_row
        from api.platform_runtime import tenant_connection

        async with tenant_connection(self.user()) as conn:
            latest = await fetch_latest_ledger_row(conn, self.field)
            status = await self.live.auto.resolve_applied_water_status(conn, self.field, latest)
            held = (await self.live.auto.provisional_automatic_runs(conn, self.field))["blocking"]
        rows = await self.rows()
        for day, (value, at) in list(self.model.stated.items()):
            if self.from_before.get(day) == (value, at):
                # The older route left the day with the worker, whose next pass wrote over it.
                if rows[day]["depletion_mm"] != value:
                    del self.model.stated[day]
                continue
            assert rows[day]["depletion_mm"] == value, f"{day}: a person's figure was written over"
            assert rows[day]["created_by"] == "farmer"
        if latest is None or latest["depletion_mm"] is None:
            assert status != "recorded"
            return
        newest, stored = latest["ledger_date"], latest["depletion_mm"]
        truth = self.model.depletion(rows, newest, self.today)
        notes = ";".join(r["decision"] or "" for r in rows.values())
        claims = status == "recorded" or (
            not held
            and "untracked" not in notes
            and "inherited" not in notes
            and "direction_unknown" not in notes
        )  # an unobserved day says that no water was seen, and the model has only seen water
        says = f"stored {stored}, model {truth}, status {status}, held {held}"
        if claims:
            assert truth is not None and stored <= truth + _ROUNDING_MM, f"water missing: {says}"
            self.claims += 1
            self.recorded += status == "recorded"
            start = max((d for d in self.model.stated if d <= newest), default=self.first)
            self.kinds |= {w.kind for w in self.model.waters if w.mm and w.day >= start}
        behind = any(h.startswith("ledger_day_not_recomputed") for h in held)
        if truth is not None and not behind and "direction_unknown" not in notes:
            assert stored >= truth - _ROUNDING_MM, f"water counted twice: {says}"


class Live:
    """The database, its clock, and the platform's modules."""

    def __init__(self, monkeypatch):
        self.mp, self.schema = monkeypatch, f"clock_{uuid.uuid4().hex[:8]}"
        self.history: History | None = None

    async def __aenter__(self):
        if str(_PLATFORM) not in sys.path:
            sys.path.insert(0, str(_PLATFORM))
        import api.main as main
        from api import irrigation_closed_loop_runtime as runtime
        from api import phase_runtime_workers as workers
        from api import water_ledger_auto as auto
        from api import water_ledger_inputs as inputs
        from api import weather_service_client as weather
        from api.routers import irrigation as valves
        from api.routers import water_ledger as router

        self.valves = valves
        self.runtime, self.workers, self.auto, self.router = runtime, workers, auto, router
        # An unqualified now() is this schema's before it is the server's.
        clock = {"search_path": f"{self.schema}, pg_catalog, public"}
        self.admin = await asyncpg.create_pool(
            _ADMIN_DSN, min_size=1, max_size=2, server_settings=clock
        )
        self.app = await asyncpg.create_pool(
            _APP_DSN, min_size=1, max_size=2, server_settings=clock
        )
        role = await self.app.fetchval("SELECT current_user")
        flags = await self.admin.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = $1", role
        )
        assert not flags["rolsuper"] and not flags["rolbypassrls"], f"{role} bypasses RLS"
        await self.admin.execute(
            f"CREATE SCHEMA {self.schema}; CREATE TABLE {self.schema}.clock (t timestamptz);"
            f"INSERT INTO {self.schema}.clock VALUES (pg_catalog.now());"
            f"CREATE FUNCTION {self.schema}.now() RETURNS timestamptz LANGUAGE sql STABLE AS"
            f" 'SELECT t FROM {self.schema}.clock';"
            f'GRANT USAGE ON SCHEMA {self.schema} TO "{role}";'
            f'GRANT SELECT ON {self.schema}.clock TO "{role}"'
        )
        self.mp.setattr(main, "_DB_POOL", self.app)
        self.mp.setenv("WATER_LEDGER_AUTO_ENABLED", "1")
        self.mp.setenv("WATER_LEDGER_TIMEZONE", str(_TZ))
        self.mp.delenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", raising=False)

        async def forecast(lat, lon, days=2):
            day = {"temp_max_c": 33.0, "temp_min_c": 19.0}
            day["precipitation_mm"] = self.history.forecast()
            return {"days": [{**day, "date": self.history.today.isoformat()}]}

        async def et0(**_kw):
            return {
                "et0_mm": 6.0,
                "method": "fao56_penman_monteith",
                "quality_status": "validated",
            }

        async def archive(_lat, _lon, *, start_date, end_date, **_kw):
            fell = self.history.archive(
                dt.date.fromisoformat(start_date), dt.date.fromisoformat(end_date)
            )
            if fell is None:
                raise ConnectionError("no archive in this history")
            days = [{"date": d.isoformat(), "precipitation_mm": mm} for d, mm in fell.items()]
            return {"source": "open-meteo-archive", "model": "era5", "days": days}

        platform_prior = inputs.calibrated_sensor_prior

        async def prior(conn, *, tenant_id, field_id, ledger_date, ledger_tz, zone):
            """The probe's reading, under the platform's own rule on yesterday's water."""
            day = (tenant_id, field_id, ledger_date, ledger_tz)
            reading = self.history.model.measured.get(ledger_date)
            if reading is None:
                return await platform_prior(
                    conn,
                    tenant_id=tenant_id,
                    field_id=field_id,
                    ledger_date=ledger_date,
                    ledger_tz=ledger_tz,
                    zone=zone,
                )
            window, _water = await inputs._anchor_window(conn, day)
            value, at = reading
            if window.why_not or (window.not_before and at <= window.not_before):
                return None, {"used": False, "day_notes": []}
            start = inputs.MeasuredStart(value, 2.0, at, "probe-1")
            return value, {
                "used": True,
                "observation_id": "probe-1",
                "uncertainty_mm": 2.0,
                "day_notes": [start.note()],
            }

        self.mp.setattr(weather, "get_weather_forecast", forecast)
        self.mp.setattr(weather, "get_et0_product", et0)
        self.mp.setattr(weather, "get_weather_historical", archive)
        self.mp.setattr(inputs, "calibrated_sensor_prior", prior)
        return self

    async def __aexit__(self, *exc):
        self.mp.undo()
        await self.admin.execute(f"DROP SCHEMA {self.schema} CASCADE")
        await self.app.close()
        await self.admin.close()

    async def set_clock(self, history: History):
        if history is not self.history:
            self.history = history
            clock = _clock(history)
            self.mp.setattr(dt, "datetime", clock)
            self.mp.setattr(self.runtime, "datetime", clock)
        await self.admin.execute(f"UPDATE {self.schema}.clock SET t = $1", history.now)

    async def forget(self, history: History):
        async with self.admin.acquire() as conn, conn.transaction():
            await conn.execute("SET LOCAL session_replication_role = replica")
            for table in (
                "irrigation_water_ledger_reconciliations",
                "as_applied_irrigation_receipts",
                "as_applied_irrigation_runs",
                "device_commands_log",
                "irrigation_manual_ledger_reconciliations",
                "irrigation_manual_executions",
                "irrigation_runs",
                "irrigation_valves",
                "farm_water_records",
                "farm_operation_ledger",
                "water_ledger",
                "settings",
                "seasons",
                "fields",
            ):
                await conn.execute(
                    f"DELETE FROM {table} WHERE tenant_id = $1::uuid", history.tenant
                )


class SkippedDays(History):
    """Many days without weather, earlier balances corrected across them, and rain that the
    archive tells days later. The older code writes the ledger until a moment of the history.

    The rule under test is the same: what a pass has not carried over a skipped day is named.
    """

    skipped = 0.4
    states_back = (0, 1, 1, 2, 2, 3)
    evenings = 0.9
    actions = range(0, 2)  # little water that nobody reports: it would hold the field by itself

    def __init__(self, live, seed: int, older=None):
        super().__init__(live, seed)
        self.older = older  # ends the older code
        self.fell = {
            self.first + day * _DAY: self.rng.choice([0.0, 0.0, 12.0, 25.0])
            for day in range(self.days + 2)
        }

    def plan(self):
        super().plan()
        rng = self.rng
        for day in range(2, self.days):
            if rng.random() < 0.4:
                self.at(self.midnight(day) + rng.randrange(20, 1430) * _MIN, self.person_states)
        if self.older:
            self.at(self.midnight(rng.randrange(3, 7)) + rng.randrange(1430) * _MIN, self.upgraded)

    async def upgraded(self):
        self.say("==== upgraded ====")
        self.older.undo()
        self.older, self.from_before = None, dict(self.model.stated)

    def forecast(self) -> float:
        return self.rng.choice([0.0, 0.0, 12.0, 25.0])

    def archive(self, first: dt.date, last: dt.date) -> dict[dt.date, float] | None:
        if self.older or self.rng.random() < 0.5:
            return None
        self.told = {day: mm for day, mm in self.fell.items() if first <= day <= last}
        return self.told

    async def worker(self):
        self.told = {}
        if self.older:
            self.say("worker")
            return await self.live.workers.run_water_ledger_once(self.live.admin)
        await super().worker()
        self.model.fell.update(self.told)

    async def check(self):
        if not self.older:
            await super().check()


async def test_a_recorded_balance_holds_all_the_water_of_any_history(monkeypatch):
    claims = recorded = 0
    kinds: set[str] = set()

    def proven() -> bool:
        """Not true because nothing was ever claimed."""
        return claims >= 10 * _HISTORIES and recorded >= _HISTORIES and kinds == _KINDS

    async with Live(monkeypatch) as live:
        # How much a history claims depends on its seed, so a run that claimed too little goes on
        # with the next seeds. One that has not claimed enough after twice as many has failed.
        for seed in (*_KNOWN_SEEDS, *range(_FIRST_SEED, _FIRST_SEED + 2 * _HISTORIES)):
            if seed >= _FIRST_SEED + _HISTORIES and (_HISTORIES < 25 or proven()):
                break
            history = History(live, seed)
            try:
                await history.run()
            except Exception as failure:
                steps = "\n".join(history.log)
                raise AssertionError(f"RANDOM_WATER_SEED={seed}\n{steps}\n{failure}") from failure
            finally:
                await live.forget(history)
            claims, recorded = claims + history.claims, recorded + history.recorded
            kinds |= history.kinds
    assert _HISTORIES < 25 or proven(), (claims, recorded, kinds)


class Older(History):
    """An ordinary field whose ledger was written before past days were settled.

    Its route wrote an entry and carried nothing; its worker computed today and never looked back.
    """

    def __init__(self, live, seed: int, kind: str):
        super().__init__(live, seed)
        self.kind = kind
        if kind == "long ago":
            self.days = 20
            self.first = _REAL.now(_TZ).date() - (self.days + 4) * _DAY
            self.now = self.midnight(0)

    def plan(self):
        rng = self.rng
        for day in range(self.days):
            kind = self.kind
            if kind == "long ago":  # the late reports are older than any window of the worker
                kind = "late" if day < 5 else "same day"
            starts = self.midnight(day)
            for minute in sorted(rng.sample(range(10, 1190), 3)):
                self.at(starts + minute * _MIN, self.worker)
            if kind in ("metered", "unmeasured", "after the pass"):
                minute = 1400 if kind == "after the pass" else rng.randrange(100, 1100)
                volume = kind == "after the pass" or (kind == "metered" and rng.random() < 0.5)
                self.at(starts + minute * _MIN, self.valve_run, volume)
            if kind in ("same day", "metered"):
                self.at(starts + 1200 * _MIN, self.person_reports, 0)
                self.at(starts + 1300 * _MIN, self.worker)
            elif kind == "late":
                self.at(starts + 1400 * _MIN, self.person_reports, 0)

    def amount(self) -> float:
        # Less than a day uses: an old error is not washed out by a full root zone since.
        return round(self.rng.uniform(2.0, 5.0), 1) if self.kind == "long ago" else super().amount()

    async def valve_run(self, volume: bool):
        water = Water("run", self.amount(), self.today, self.now)
        self.say(f"a run ends, {water.mm} mm, volume stored: {volume}")
        self.model.waters.append(water)
        await self.planted(
            "INSERT INTO irrigation_runs (id, tenant_id, field_id, started_at, stopped_at, status,"
            " volume_mm) VALUES ($1, $2::uuid, $3, $4, $5, 'completed', $6)",
            uuid.uuid4(),
            self.tenant,
            self.field,
            self.now - 20 * _MIN,
            self.now,
            water.mm if volume else None,
        )

    async def check(self):
        """Today's rules judge the ledger once it is written: :meth:`reads`."""

    async def ends(self):
        self.now = self.midnight(self.days) - _MIN
        await self.live.set_clock(self)

    async def reads(self) -> tuple[str | None, list[str], float]:
        """The status, what holds the field, and how much its balance differs from the model."""
        from api.irrigation_state_guard import fetch_latest_ledger_row
        from api.platform_runtime import tenant_connection

        async with tenant_connection(self.user()) as conn:
            latest = await fetch_latest_ledger_row(conn, self.field)
            status = await self.live.auto.resolve_applied_water_status(conn, self.field, latest)
        truth = self.model.depletion(await self.rows(), latest["ledger_date"], self.today)
        return status, await self.held(), latest["depletion_mm"] - truth


class Corrected(Older):
    """A person's balance that the older code lost, or did not carry. Uses 6.9 mm a day."""

    days = 5
    #: day -> [(minute, what, mm, days ahead)]
    QUIET: list = []  # a day on which nobody enters anything
    ENTRIES = {
        # As in the lab's scenario 3008: a balance, and 15 h later water reported for its day.
        "water after a balance": {2: [(300, "states", 22.1, 0), (1200, "waters", 4.3, 0)]},
        "water after a balance for tomorrow": {
            2: [(700, "states", 22.1, 1), (1200, "waters", 4.3, 0)]
        },
        # The worker had computed the day: its next pass wrote its own figure again.
        "a balance the worker wrote over": {4: [(700, "states", 30.0, 0)]},
        # As in scenario 2360: a full root zone since, on the uncorrected balance only.
        "a correction of an earlier day": {
            2: [(500, "waters", 14.0, 0)],
            3: [(1100, "states", 25.0, -2)],
            4: [(500, "waters", 21.0, 0)],
        },
        # On the bootstrap day, after its last pass: 25 mm where the worker itself writes 6.9.
        "a balance on the first day": {0: [(1350, "states", 25.0, 0)]},
    }
    #: How far the balance is from the truth at the switch, and what says that it may be.
    WRONG = {
        "water after a balance": (4.3, "entry_order_not_kept"),
        "water after a balance for tomorrow": (4.3, "irrigation_reported_not_in_balance"),
        # Known limit: what the older worker wrote over is gone, and nothing shows it.
        "a balance the worker wrote over": (5 * 6.9 - 30.0, None),
        "a balance on the first day": (0.0, None),
    }

    def plan(self):
        for day in range(self.days):
            entries = self.ENTRIES[self.kind].get(day, [])
            if entries is not self.QUIET and not any(e[1] == "waters" for e in entries):
                entries = [*entries, (1000, "waters", 0.0, 0)]
            for minute, what, mm, ahead in entries:
                self.at(self.midnight(day) + minute * _MIN, getattr(self, what), mm, ahead)
            for minute in (600, 1300):
                self.at(self.midnight(day) + (minute + 1) * _MIN, self.worker)

    async def waters(self, mm: float, ahead: int = 0):
        day = self.today + ahead * _DAY
        if mm:
            ended = min(self.now, self.day_ends(day))
            self.model.waters.append(Water("by_hand", mm, day, ended))
        await self.post(day, irrigation_mm=mm)

    async def states(self, mm: float, ahead: int = 0):
        day = self.today + ahead * _DAY
        self.model.stated[day] = (mm, self.now)
        await self.post(day, depletion_mm=mm)


async def _nothing(*_args, **_kwargs) -> dict:
    return {}


def _older_code(before, live: Live):
    """The route and the worker as they were."""
    from api import water_ledger_compute as compute

    router = live.router
    before.setattr(router, "LEDGER_UPSERT_SQL", _WRITE_BEFORE_CARRY.read_text(encoding="utf-8"))
    before.setattr(router, "day_before_entry", _nothing)
    before.setattr(router, "carry_entry", _nothing)
    before.setattr(router, "keep_report_times", _nothing)
    before.setattr(compute, "catch_up_past_days", _nothing)


async def _written_before(monkeypatch, field: Older):
    """Let ``field`` live its history on the route and the worker as they were."""
    with monkeypatch.context() as before:
        _older_code(before, field.live)
        await field.run()


@pytest.mark.parametrize("written_by", ["this code", "the older code first"])
async def test_a_recorded_balance_holds_all_the_water_over_skipped_days(monkeypatch, written_by):
    claims = recorded = compared = 0
    async with Live(monkeypatch) as live:
        for seed in range(_FIRST_SEED, _FIRST_SEED + _HISTORIES):
            before = pytest.MonkeyPatch() if written_by != "this code" else None
            if before:
                _older_code(before, live)
            history = SkippedDays(live, seed, before)
            try:
                await history.run()
            except Exception as failure:
                steps = "\n".join(history.log)
                raise AssertionError(f"RANDOM_WATER_SEED={seed}\n{steps}\n{failure}") from failure
            finally:
                if before:
                    before.undo()
                await live.forget(history)
            claims, recorded = claims + history.claims, recorded + history.recorded
            compared += bool(history.model.fell)
    assert _HISTORIES < 25 or (claims >= 3 * _HISTORIES and recorded and compared), (
        claims,
        recorded,
        compared,
    )


@pytest.mark.parametrize(
    "kind", ["same day", "metered", "late", "long ago", "after the pass", "unmeasured"]
)
async def test_a_ledger_from_before_past_days_were_settled_recovers_by_itself(monkeypatch, kind):
    """The day this code is first deployed, for every field that has a ledger."""
    from_before = ("ledger_day_not_recomputed:", "irrigation_run:")
    held_at_first = freed = 0
    async with Live(monkeypatch) as live:
        for seed in range(_FIRST_SEED, _FIRST_SEED + 4):
            field = Older(live, seed, kind)
            try:
                await _written_before(monkeypatch, field)

                status, held, off = await field.reads()
                await History.check(field)
                assert all(name.startswith(from_before) for name in held), held
                held_at_first += bool(held)
                if kind == "same day":
                    assert (status, held) == ("recorded", []) and abs(off) <= _ROUNDING_MM

                # One pass of the worker, and nobody has touched the past.
                field.now = field.midnight(field.days) + 60 * _MIN
                await live.set_clock(field)
                await field.worker()
                status, held, off = await field.reads()
                await History.check(field)
                if kind == "metered" and held:
                    # Each total was entered after its day's run, but the older code did not keep
                    # that: only a new balance says so.
                    assert all(name.startswith("irrigation_run:") for name in held), held
                    assert abs(off) <= _ROUNDING_MM and status != "recorded"
                    field.model.stated[field.today] = (off := 17.0, field.now)
                    await field.post(field.today, depletion_mm=off)
                    held, freed = await field.held(), freed + 1
                    field.now = field.midnight(field.days + 1) + 60 * _MIN
                    await live.set_clock(field)
                    await field.worker()
                    _status, _held, off = await field.reads()
                assert held == [], held
                if kind == "unmeasured":  # nobody knows how much: still said, and still so
                    assert status != "recorded" and off > 1
                    continue
                assert abs(off) <= _ROUNDING_MM, off
                await field.post(field.today, irrigation_mm=0)
                await field.worker()
                status, held, off = await field.reads()
                await History.check(field)
                assert (status, held) == ("recorded", []) and abs(off) <= _ROUNDING_MM
            except Exception as failure:
                steps = "\n".join(field.log)
                raise AssertionError(f"{kind}, seed {seed}\n{steps}\n{failure}") from failure
            finally:
                await live.forget(field)
    if kind in ("late", "long ago", "after the pass"):
        assert held_at_first, "none of these ledgers needed settling"
    assert bool(freed) == (kind == "metered")


@pytest.mark.parametrize("kind", sorted(Corrected.ENTRIES))
async def test_a_new_balance_ends_what_an_older_ledger_cannot_say(monkeypatch, kind):
    """The step after deployment: one new balance per field, whatever its ledger holds."""
    async with Live(monkeypatch) as live:
        field = Corrected(live, _FIRST_SEED, kind)

        async def next_day(day: int):
            field.now = field.midnight(day) + 60 * _MIN
            await live.set_clock(field)
            await field.waters(0)
            await field.worker()
            return await field.reads()

        try:
            await _written_before(monkeypatch, field)
            status, held, off = await field.reads()
            if kind == "a correction of an earlier day":
                # Its zero follows from the balance before the correction, so it is no proof.
                newest = (await field.rows())[field.today]
                assert newest["depletion_mm"] == 0.0 and off < -10
                assert status != "recorded"
                assert held and all(h.startswith("ledger_day_not_recomputed:") for h in held), held
                # The correction is still in the ledger: the next pass carries it.
                status, held, off = await next_day(field.days)
                assert (status, held) == ("recorded", []) and abs(off) <= _ROUNDING_MM
            else:
                wrong, name = field.WRONG[kind]
                for _day in range(2):  # and waiting does not end it
                    assert off == pytest.approx(wrong, abs=_ROUNDING_MM)
                    assert [h.split(":")[0] for h in held] == ([name] if name else []), held
                    assert (status == "recorded") == (name is None), status
                    status, held, off = await next_day(field.days)
            field.now += _MIN
            await live.set_clock(field)
            await field.states(18.0)
            status, held, off = await field.reads()
            assert (held, off) == ([], 0.0)
            status, held, off = await next_day(field.days + 1)
            assert (status, held) == ("recorded", []) and abs(off) <= _ROUNDING_MM
        finally:
            await live.forget(field)


class Behind(Corrected):
    """An earlier balance corrected on the older code with a skipped day in between: day 2 has no
    weather, day 3 is computed on an estimate of it, and the correction is of day 1."""

    days = 5
    ENTRIES = {
        "up": {3: [(1320, "states", 45.0, -2)]},
        "down": {0: [(500, "states", 60.0, 0)], 3: [(1320, "states", 5.0, -2)]},
        "up, then a zero": {
            3: [(1320, "states", 45.0, -2)],
            4: [(1200, "waters", 40.0, 0)],
        },
        # A person's note took day 2 over after day 3 was computed.
        "up, a note on the skipped day": {
            2: Corrected.QUIET,
            3: [(1310, "notes", 0.0, -1), (1320, "states", 45.0, -2)],
        },
        "up, a note on the skipped day, then a zero": {
            2: Corrected.QUIET,
            3: [(1310, "notes", 0.0, -1), (1320, "states", 45.0, -2)],
            4: [(1200, "waters", 40.0, 0)],
        },
        # Nothing was corrected: the day's own water was entered after the estimate.
        "water on the skipped day": {
            2: Corrected.QUIET,
            3: [(1000, "waters", 0.0, 0), (1320, "waters", 12.0, -1)],
        },
    }
    #: stored less true at the switch.
    WRONG = {
        "up": -31.2,
        "down": 61.9,
        "up, then a zero": -25.7,
        "up, a note on the skipped day": -31.2,
        "up, a note on the skipped day, then a zero": -25.7,
        "water on the skipped day": 12.0,
    }

    def __init__(self, live, seed: int, kind: str):
        super().__init__(live, seed, kind)
        self.days = 5 if "zero" in kind else 4

    def plan(self):
        super().plan()
        self.events = [e for e in self.events if e[2] != self.worker or self.day_of(e[0]) != 2]

    def day_of(self, when: dt.datetime) -> int:
        return (when.astimezone(_TZ).date() - self.first).days

    async def notes(self, mm: float, ahead: int):
        await self.post(self.today + ahead * _DAY, soil_moisture_pct=30.0, irrigation_mm=mm)


@pytest.mark.parametrize("kind", sorted(Behind.ENTRIES))
async def test_a_correction_the_older_code_left_behind_a_skipped_day_is_named(monkeypatch, kind):
    async with Live(monkeypatch) as live:
        field = Behind(live, _FIRST_SEED, kind)
        try:
            await _written_before(monkeypatch, field)
            status, held, off = await field.reads()
            assert off == pytest.approx(field.WRONG[kind], abs=_ROUNDING_MM)
            assert status != "recorded"
            assert held == [f"ledger_day_not_recomputed:{field.first + 3 * _DAY}"]
            # The ledger still says it all, so the next pass carries it. Nobody enters anything.
            field.now = field.midnight(field.days) + 60 * _MIN
            await live.set_clock(field)
            await field.waters(0.0)
            await field.worker()
            status, held, off = await field.reads()
            assert (status, held) == ("recorded", []) and abs(off) <= _ROUNDING_MM
        finally:
            await live.forget(field)


class RanBehind(Behind):
    """Nobody reports a skipped day; a valve run of it has a stored volume."""

    ENTRIES = {"a run": {2: Corrected.QUIET}}

    def plan(self):
        super().plan()
        self.at(self.midnight(2) + 1000 * _MIN, self.valve_run, True)


class RanBehindTwice(RanBehind):
    """Two skipped days with a computed one between them, and a run on each."""

    ENTRIES = {"a run": {2: Corrected.QUIET, 4: Corrected.QUIET}}

    def plan(self):
        super().plan()
        self.events = [e for e in self.events if e[2] != self.worker or self.day_of(e[0]) != 4]
        self.at(self.midnight(4) + 1000 * _MIN, self.valve_run, True)

    def __init__(self, live, seed: int, kind: str):
        super().__init__(live, seed, kind)
        self.days = 6


@pytest.mark.parametrize("history", [RanBehind, RanBehindTwice])
async def test_a_run_of_a_skipped_day_is_in_the_balance_after_it(monkeypatch, history):
    async with Live(monkeypatch) as live:
        field = history(live, _FIRST_SEED, "a run")
        try:
            await field.run()
            status, held, off = await field.reads()
            assert (status, held) == ("recorded", []) and abs(off) <= _ROUNDING_MM
        finally:
            await live.forget(field)


async def test_every_answer_with_an_amount_says_that_the_field_is_held(monkeypatch):
    async with Live(monkeypatch) as live:
        from api.routers import irrigation_mpc as mpc

        field = Behind(live, _FIRST_SEED, "up")
        plan = {"field_id": field.field, "forecast": [{"et0_mm": 6.0, "kc": 1.0}], "taw_mm": 90.0}

        async def answers() -> list[dict]:
            hourly = mpc.HourlyRecommendationRequest(persist=False)
            return [
                await mpc.irrigation_mpc_plan(mpc.MpcPlanRequest(**plan), user=field.user()),
                await mpc.irrigation_mpc_hourly_recommendation(
                    field.field, hourly, user=field.user()
                ),
            ]

        try:
            await _written_before(monkeypatch, field)
            for said in await answers():
                assert said["applied_water_status"] == "volume_untracked"
                hold = said["applied_water_hold"]
                assert [r["code"] for r in hold["reasons"]] == ["ledger_day_not_recomputed"]
                assert hold["field_name"] == field.field  # its name in this file
            own = mpc.MpcPlanRequest(**plan, initial_depletion_mm=20.0)  # no figure of the ledger's
            assert "applied_water_status" not in await mpc.irrigation_mpc_plan(
                own, user=field.user()
            )
            field.now = field.midnight(field.days) + 60 * _MIN
            await live.set_clock(field)
            await field.waters(0.0)
            await field.worker()
            for said in await answers():
                assert said["applied_water_status"] == "recorded"
                assert said["applied_water_hold"] is None
        finally:
            await live.forget(field)


async def test_water_reported_onto_an_older_balance_says_how_to_free_the_field(monkeypatch):
    """25 mm stated on the older code for a day the worker had computed, then 6 mm through this
    one: the row cannot be computed again. Its mark made the status unknown and gave no reason."""
    async with Live(monkeypatch) as live:
        field = Upgraded(live, _FIRST_SEED)
        field.total = _nothing

        async def facts() -> dict:
            from api.platform_runtime import tenant_connection

            async with tenant_connection(field.user()) as conn:
                return await live.auto.applied_water_facts(conn, field.field)

        try:
            with monkeypatch.context() as before:
                _older_code(before, live)
                await field.run()
                field.model.stated[field.today] = (25.0, field.now)
                await field.post(field.today, irrigation_mm=0.0)
                await field.worker()
                await field.post(field.today, depletion_mm=25.0)
            await field.on(field.days - 1, 1400)
            await field.post(field.today, irrigation_mm=6.0)
            for day in (field.days, field.days + 1):
                said = await facts()
                assert said["applied_water_status"] == "inherited_unknown"
                (reason,) = said["applied_water_hold"]["reasons"]
                stated_on = (field.first + (field.days - 1) * _DAY).isoformat()
                assert reason["code"] == "ledger_day_not_recomputed"
                assert reason["ledger_date"] == stated_on
                await field.on(day, 60)
                await field.post(field.today, irrigation_mm=0.0)
                await field.worker()
            await field.post(field.today, depletion_mm=30.0)
            assert (await facts())["applied_water_hold"] is None
            await field.on(field.days + 2, 60)
            await field.post(field.today, irrigation_mm=0.0)
            await field.worker()
            assert await facts() == {"applied_water_status": "recorded", "applied_water_hold": None}
        finally:
            await live.forget(field)


async def test_a_past_that_no_pass_can_tell_holds_the_field_until_a_new_balance(monkeypatch):
    """The balance of a day the worker had computed was withdrawn, and the estimate on the day
    after the next went on without it: no zero proves that, no pass can, a new balance does."""
    async with Live(monkeypatch) as live:
        field = Behind(live, _FIRST_SEED, "up")
        try:
            await _written_before(monkeypatch, field)
            await field.planted(
                "UPDATE water_ledger SET decision = 'auto:daily_balance' WHERE field_id = $1"
                " AND ledger_date = $2",
                field.field,
                field.first + 2 * _DAY,
            )
            named = [f"ledger_day_not_recomputed:{field.first + 3 * _DAY}"]
            for day, mm in ((4, 0.0), (5, 80.0), (6, 0.0)):
                field.now = field.midnight(day) + 60 * _MIN
                await live.set_clock(field)
                await field.waters(mm)
                await field.worker()
                rows = await field.rows()
                assert (rows[field.today]["depletion_mm"] == 0.0) == (day == 5)
                status, held, _off = await field.reads()
                assert status != "recorded" and held == named, day
            field.now += _MIN
            await live.set_clock(field)
            await field.states(20.0)
            assert await field.held() == []
        finally:
            await live.forget(field)


class Rain(Behind):
    """On this code: the archive corrects the rain of day 2, and day 3 has no weather."""

    ENTRIES = {"rain": {0: [(300, "states", 60.0, 0)]}}

    def __init__(self, live, foreseen: float, fell: float, told_on: int, reported: bool):
        super().__init__(live, _FIRST_SEED, "rain")
        self.days, self.foreseen, self.told_on, self.reported = 4, foreseen, told_on, reported
        self.fell = {self.first + d * _DAY: fell if d == 2 else 0.0 for d in range(9)}

    def plan(self):
        Corrected.plan(self)
        self.events = [
            e
            for e in self.events
            if self.day_of(e[0]) != 3 or (self.reported and e[2] != self.worker)
        ]

    def forecast(self) -> float:
        return self.foreseen if self.day_of(self.now) == 2 else 0.0

    def archive(self, first: dt.date, last: dt.date) -> dict[dt.date, float] | None:
        if self.day_of(self.now) < self.told_on:
            return None
        self.model.fell = {day: mm for day, mm in self.fell.items() if first <= day <= last}
        return self.model.fell


@pytest.mark.parametrize("reported", [True, False], ids=["reported", "no row"])
@pytest.mark.parametrize("told_on", [4, 5])
@pytest.mark.parametrize(("foreseen", "fell"), [(25.0, 0.0), (0.0, 40.0)])
async def test_archive_rain_reaches_today_over_a_skipped_day_in_the_same_pass(
    monkeypatch, foreseen, fell, told_on, reported
):
    """``told_on`` 5: day 4 was computed on an estimate before the archive had the rain. The
    deficit bridge offered 44.94 mm in the lab where 7.5 mm were missing."""
    from api import water_decision_bridge as bridge

    entries = []

    async def candidate(*, entry, **_kwargs):
        entries.append(entry)
        return {"status": "candidate_created"}

    monkeypatch.setattr(bridge, "process_water_deficit", candidate)
    async with Live(monkeypatch) as live:
        monkeypatch.setenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", "true")
        field = Rain(live, foreseen, fell, told_on, reported)
        try:
            await field.run()
            for day in range(4, told_on + 1):
                field.now = field.midnight(day) + 5 * _MIN
                await live.set_clock(field)
                await field.waters(0.0)
                field.now = field.midnight(day) + 60 * _MIN
                await live.set_clock(field)
                await field.worker()
            assert field.model.fell, "the archive was not asked"
            truth = field.model.depletion(await field.rows(), field.today, field.today)
            status, held, off = await field.reads()
            assert held == [] and abs(off) <= _ROUNDING_MM, (off, truth)
            assert (status == "recorded") == reported, status
            assert entries[-1]["depletion_mm"] == pytest.approx(truth, abs=_ROUNDING_MM)
            assert bridge.applied_water_is_recorded(entries[-1]) == reported
        finally:
            await field.planted("DELETE FROM events WHERE tenant_id = $1::uuid", field.tenant)
            await live.forget(field)


async def test_a_balance_corrected_while_the_archive_answers_is_in_the_rebuilt_days(monkeypatch):
    """The worker waits for the weather outside its transaction. The days it rebuilds then start
    from what a person has said meanwhile, not from what it read before it asked."""
    from api import weather_service_client as weather

    async with Live(monkeypatch) as live:
        field = Rain(live, 25.0, 0.0, 4, True)
        archive, said = weather.get_weather_historical, []

        async def slow(*args, **kwargs):
            if not said:
                said.append(field.first + _DAY)
                field.model.stated[said[0]] = (12.0, field.now)
                await field.post(said[0], depletion_mm=12.0)
            return await archive(*args, **kwargs)

        try:
            await field.run()
            before = (await field.rows())[field.first + 2 * _DAY]["depletion_mm"]
            monkeypatch.setattr(weather, "get_weather_historical", slow)
            field.now = field.midnight(4) + 60 * _MIN
            await live.set_clock(field)
            await field.worker()
            assert said, "the archive was not asked"
            rows = await field.rows()
            rained = rows[field.first + 2 * _DAY]
            assert rained["depletion_mm"] == pytest.approx(12.0 + rained["etc_mm"], abs=0.02)
            assert rained["depletion_mm"] != pytest.approx(before, abs=1)
            _status, _held, off = await field.reads()
            assert abs(off) <= _ROUNDING_MM, off
        finally:
            await live.forget(field)


class Upgraded(Older):
    """The platform is upgraded at 20:00 of the last day, whose total a person gave at 12:00."""

    days = 3

    def __init__(self, live, seed: int, tenant: str | None = None):
        super().__init__(live, seed, "upgraded")
        self.tenant = tenant or self.tenant

    def plan(self):
        for day in range(self.days):
            starts = self.midnight(day)
            self.at(starts + 600 * _MIN, self.worker)
            self.at(starts + 720 * _MIN, self.total)
            self.at(starts + 780 * _MIN, self.worker)

    async def total(self):
        self.model.waters.append(Water("by_hand", 5.0, self.today, self.now - 60 * _MIN))
        await self.post(self.today, irrigation_mm=5.0)

    async def ends(self):
        await self.on(self.days - 1, 1200)

    async def on(self, day: int, minute: int):
        self.now = self.midnight(day) + minute * _MIN
        await self.live.set_clock(self)

    async def since(self) -> dt.datetime | None:
        return await self.live.admin.fetchval(
            "SELECT created_at FROM settings WHERE tenant_id = $1::uuid"
            " AND key = 'water_report_times_since'",
            self.tenant,
        )


async def test_a_total_from_before_the_upgrade_does_not_hold_the_water_after_it(monkeypatch):
    """The older code did not keep when a day's total was entered, so it speaks for no water that
    ended after its row was opened, whoever writes to the tenant first and whenever: 5.0 mm
    reported, 8.7 mm by a valve two hours later, status ``recorded`` in the lab's histories."""
    async with Live(monkeypatch) as live:
        quiet = Upgraded(live, _FIRST_SEED)
        written = Upgraded(live, _FIRST_SEED + 1, quiet.tenant)
        stranger = Upgraded(live, _FIRST_SEED + 2)
        fields = (quiet, written, stranger)

        async def valve_runs(minute: int):
            for field in fields:
                await field.on(field.days - 1, minute)
                await field.valve_run(True)
            return [sum("irrigation_run:" in h for h in await f.held()) for f in fields]

        try:
            for field in fields:
                await _written_before(monkeypatch, field)
                status, held, off = await field.reads()
                assert (status, held) == ("recorded", []) and abs(off) <= _ROUNDING_MM
            assert await valve_runs(1210) == [1, 1, 1]
            await written.on(written.days - 1, 1230)
            first_entry = written.now
            await written.post(written.today, irrigation_mm=9.0)
            # One moment for the tenant, and none for another: a new total speaks for the water
            # before it, and says nothing about the field beside it.
            assert [await field.since() for field in fields] == [first_entry, first_entry, None]
            assert await valve_runs(1300) == [2, 1, 2]
            for field in fields:
                await field.worker()
            assert await stranger.since() is None, "only an entry starts it"
            assert await valve_runs(1400) == [3, 2, 3]

            # One new balance, and the field is free at once.
            for field in fields:
                await field.on(field.days, 60)
                field.model.stated[field.today] = (20.0, field.now)
                await field.post(field.today, depletion_mm=20.0)
                assert await field.held() == []
            for field in fields:  # one pass computes every field that is due
                await field.on(field.days + 1, 60)
                await field.post(field.today, irrigation_mm=0)
                await field.worker()
                status, held, off = await field.reads()
                assert (status, held) == ("recorded", []) and abs(off) <= _ROUNDING_MM
            assert await quiet.since() == first_entry  # once
        finally:
            for field in fields:
                await live.forget(field)


async def test_a_new_tenant_and_a_field_without_an_older_entry_are_not_held(monkeypatch):
    async with Live(monkeypatch) as live:
        untouched = Upgraded(live, _FIRST_SEED)
        untouched.total = _nothing  # its worker ran before the upgrade, and nobody entered anything
        beside = Upgraded(live, _FIRST_SEED + 1, untouched.tenant)
        new = Upgraded(live, _FIRST_SEED + 2)
        try:
            for field in (untouched, beside):
                await _written_before(monkeypatch, field)
            await new.run()  # on this code from its first day
            for field in (untouched, new):
                await field.on(field.days - 1, 1210)
                await field.valve_run(True)
                await field.worker()
                if field is new:  # its total came first, and this code knows that
                    assert [h.split(":")[0] for h in await field.held()] == ["irrigation_run"]
                await field.on(field.days - 1, 1230)
                if field is new:
                    await field.post(field.today, irrigation_mm=9.0)
                    await field.worker()
                status, held, _off = await field.reads()
                assert held == [], (field is new, status, held)
        finally:
            for field in (untouched, beside, new):
                await live.forget(field)


async def test_the_deficit_event_says_why_a_field_is_held(monkeypatch):
    """The bridge read the day's own flags, which do not know water that is in no row."""
    from api import water_decision_bridge as bridge

    entries = []

    async def candidate(*, entry, field_id, **_kwargs):
        if field_id == field.field:  # the pass goes over every field of the database
            entries.append(entry)
        return {"status": "candidate_created"}

    monkeypatch.setattr(bridge, "process_water_deficit", candidate)
    async with Live(monkeypatch) as live:
        monkeypatch.setenv("WATER_DEFICIT_DECISION_BRIDGE_ENABLED", "true")
        field = Upgraded(live, _FIRST_SEED)

        async def next_event(day: int):
            await field.on(day, 60)
            await field.post(field.today, irrigation_mm=0)
            await field.worker()
            payload = await live.admin.fetchval(
                "SELECT payload FROM events WHERE entity_id = $1 AND tenant_id = $2::uuid"
                " AND event_type = 'decision.water_deficit' ORDER BY occurred_at DESC LIMIT 1",
                field.field,
                field.tenant,
            )
            return entries[-1], json.loads(payload)["applied_water_hold"]

        try:
            await _written_before(monkeypatch, field)
            await field.on(field.days - 1, 1210)
            await field.valve_run(True)
            entry, hold = await next_event(field.days)
            assert not bridge.applied_water_is_recorded(entry)
            assert hold["field_id"] == field.field and hold["freed_by"] == "new_depletion_entry"
            assert [r["record"].split(":")[0] for r in hold["reasons"]] == ["irrigation_run"]

            await field.post(field.today, depletion_mm=20.0)
            entry, hold = await next_event(field.days + 1)
            assert bridge.applied_water_is_recorded(entry) and hold is None
        finally:
            await field.planted("DELETE FROM events WHERE tenant_id = $1::uuid", field.tenant)
            await live.forget(field)


async def test_a_past_that_cannot_be_settled_costs_today_nothing(monkeypatch):
    from api import water_ledger_compute as compute

    async def fails(conn, *, field_id):
        await conn.execute("SELECT 1 / 0")

    async with Live(monkeypatch) as live:
        field = Upgraded(live, _FIRST_SEED)
        try:
            await _written_before(monkeypatch, field)
            await field.on(field.days, 60)
            with monkeypatch.context() as broken:
                broken.setattr(compute, "catch_up_past_days", fails)
                await field.worker()
            row = (await field.rows())[field.today]
            assert row["created_by"] == "water-balance-auto" and row["depletion_mm"] is not None
        finally:
            await live.forget(field)


async def test_a_pass_that_may_rewrite_past_days_waits_for_an_entry_being_carried(monkeypatch):
    """Late archive rain changes several days in one transaction, as an entry does."""
    from api.water_ledger_compute import lock_field_ledger

    async with Live(monkeypatch) as live:
        field = Upgraded(live, _FIRST_SEED)
        try:
            await field.run()  # nothing to settle: the write of today is what waits
            await field.on(field.days, 60)
            async with live.app.acquire() as entry, entry.transaction():
                await lock_field_ledger(entry, field.field)
                worker = asyncio.create_task(field.worker())
                for _ in range(200):
                    waits = await entry.fetchval(
                        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                        " AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                    )
                    if waits or worker.done():
                        break
                    await asyncio.sleep(0.05)
                assert waits and not worker.done()
            await asyncio.wait_for(worker, 20)
            assert (await field.rows())[field.today]["depletion_mm"] is not None
        finally:
            await live.forget(field)
