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
            level += computed["etc_mm"] - sum(w.mm for w in waters if w.day == day)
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
        while self.events:
            when, _order, what, args = heapq.heappop(self.events)
            if when >= self.midnight(_DAYS):
                break
            self.now = max(when, self.now + dt.timedelta(seconds=1))  # one thing at a time
            await self.live.set_clock(self)
            await what(*args)
            await self.check()
        await self.ends()

    async def ends(self):
        """Whatever happened, a balance stated once all the water has ended holds the field no
        longer: nothing is held for good."""
        self.now = max(self.now, self.midnight(_DAYS))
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
        for day in range(_DAYS):
            starts = self.midnight(day)
            if rng.random() < 0.12:
                self.at(starts + 5 * _MIN, self.probe_reads)
            if rng.random() < 0.85:  # otherwise a day without weather: nothing is computed
                for minute in sorted(rng.sample(range(10, 1435), 4)):
                    self.at(starts + minute * _MIN, self.worker)
            if rng.random() < 0.6:
                self.at(starts + rng.randrange(1200, 1400) * _MIN, self.person_reports, 0)
            for action in rng.choices(actions, weights, k=rng.randrange(1, 4)):
                self.at(starts + rng.randrange(20, 1430) * _MIN, action)

    def amount(self) -> float:
        return round(self.rng.uniform(2.0, 14.0), 1)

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
        day = max(self.today - self.rng.choice([-1, 0, 0, 0, 1, 1, 2, 3]) * _DAY, self.first)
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
        for day, (value, _at) in self.model.stated.items():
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
            day = {"temp_max_c": 33.0, "temp_min_c": 19.0, "precipitation_mm": 0.0}
            return {"days": [{**day, "date": self.history.today.isoformat()}]}

        async def et0(**_kw):
            return {
                "et0_mm": 6.0,
                "method": "fao56_penman_monteith",
                "quality_status": "validated",
            }

        async def archive(*_a, **_kw):
            raise ConnectionError("no archive in this history")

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
                "seasons",
                "fields",
            ):
                await conn.execute(
                    f"DELETE FROM {table} WHERE tenant_id = $1::uuid", history.tenant
                )


async def test_a_recorded_balance_holds_all_the_water_of_any_history(monkeypatch):
    claims = recorded = 0
    kinds: set[str] = set()

    def proven() -> bool:
        """Not true because nothing was ever claimed."""
        return claims >= 10 * _HISTORIES and recorded >= _HISTORIES and kinds == _KINDS

    async with Live(monkeypatch) as live:
        # How much a history claims depends on its seed, so a run that claimed too little goes on
        # with the next seeds. One that has not claimed enough after twice as many has failed.
        for seed in range(_FIRST_SEED, _FIRST_SEED + 2 * _HISTORIES):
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
