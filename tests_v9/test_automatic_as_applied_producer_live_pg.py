"""APPLIED-IRRIGATION-NEVER-MEASURED-01 — the automatic as-applied producer on live PostgreSQL.

Measured on the migrated schema (v316 applied by the MANIFEST), as the restricted NOBYPASSRLS
application role through the platform's own ``tenant_connection`` pool path. Only the device
evidence is seeded (as actuator-service and the telemetry route would have written it):

1. a meter reading pair across the device-confirmed interval ⇒ ``measured_meter``, booked once;
2. flow x confirmed interval (no meter) ⇒ ``derived_flow_time``, booked;
3. no telemetry ⇒ ``estimated_provisional``: nothing booked, the next decision reads the day's
   applied water as ``volume_untracked`` and the closed-loop outcome refuses to score it;
4. a replayed ack / reading (the same reading posted twice, the producer run twice) ⇒ one row;
5. another tenant's plan or command ⇒ refused / not visible (RLS);
6. a late measurement replaces the provisional value: booked once, the next decision turns back
   to ``recorded``, and the later computed day is recomputed (or flagged stale);
7. a meter reset in the interval is never a negative consumption (unreliable, with the reason);
8. meter vs flow x time beyond tolerance ⇒ the meter is booked, the conflict named;
9. litres / m3/h are converted; an ambiguous gallon is refused and not stored;
10. the outcome (closed loop) scores the measured depth, not the plan.

Run: ``TEST_DATABASE_ADMIN_URL=… TEST_DATABASE_URL=… pytest -m integration <this file>``.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import json
import os
import sys
import uuid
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
    raise RuntimeError(
        "AUTOMATIC_AS_APPLIED_CERTIFICATION_REQUIRED=1 without TEST_DATABASE_ADMIN_URL and "
        "TEST_DATABASE_URL: the job claims a certification with no database to certify on."
    )
pytestmark.append(
    pytest.mark.skipif(
        not (_ADMIN_DSN and _APP_DSN),
        reason="needs TEST_DATABASE_ADMIN_URL and TEST_DATABASE_URL (live DB, restricted role)",
    )
)

_PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
_D = "e" * 64
_AREA_HA = 2.0
_EFFICIENCY_PCT = 80.0


def _midday_zone(now: _dt.datetime) -> str:
    offset = 12 - now.astimezone(_dt.UTC).hour
    return f"Etc/GMT{-offset:+d}"


_TZ = _midday_zone(_dt.datetime.now(_dt.UTC))


def _platform():
    if str(_PLATFORM) not in sys.path:
        sys.path.insert(0, str(_PLATFORM))
    from api import canonical_as_applied_irrigation as aa
    from api import irrigation_closed_loop_runtime as rt
    from api import platform_runtime, water_ledger_auto

    return aa, rt, platform_runtime, water_ledger_auto


def _local_noon(days_ago: int) -> _dt.datetime:
    day = _dt.datetime.now(ZoneInfo(_TZ)).date() - _dt.timedelta(days=days_ago)
    return _dt.datetime.combine(day, _dt.time(12, 0), ZoneInfo(_TZ)).astimezone(_dt.UTC)


class Live:
    def __init__(self, monkeypatch):
        self.mp = monkeypatch
        self.tenant = str(uuid.uuid4())
        self.other = str(uuid.uuid4())
        tag = uuid.uuid4().hex[:8]
        self.field_id = f"aap-f-{tag}"
        self.other_field = f"aap-o-{tag}"
        self.actuator = f"aap-act-{tag}"
        self.other_actuator = f"aap-oact-{tag}"
        self.meter = f"aap-wm-{tag}"
        self.season_id = f"aap-s-{tag}"

    async def __aenter__(self):
        self.aa, self.rt, runtime, self.wla = _platform()
        self.admin = await asyncpg.connect(_ADMIN_DSN)
        self.app_pool = await asyncpg.create_pool(_APP_DSN, min_size=1, max_size=2)
        role = await self.app_pool.fetchval("SELECT current_user")
        flags = await self.admin.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=$1", role
        )
        assert flags is not None and not flags["rolsuper"] and not flags["rolbypassrls"], role
        self.mp.setattr(runtime, "_DB_POOL", self.app_pool)
        self.mp.setenv("WATER_LEDGER_TIMEZONE", _TZ)
        self.mp.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
        for tenant, field in ((self.tenant, self.field_id), (self.other, self.other_field)):
            await self.admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, lat, lon, crop, area_ha,"
                " irrigation_efficiency_pct) VALUES ($1, $1, $2::uuid, 15.3, 44.2, 'wheat', $3, $4)",
                field,
                tenant,
                _AREA_HA,
                _EFFICIENCY_PCT,
            )
        for device, kind, tenant, field in (
            (self.actuator, "actuator", self.tenant, self.field_id),
            (self.other_actuator, "actuator", self.other, self.other_field),
        ):
            await self.add_device(device, kind, tenant, field)
        # The meter is declared to measure this actuator's block.
        await self.add_device(self.meter, "water_meter", self.tenant, self.field_id, self.actuator)
        # A computed chain the past-day booking can rebuild: bootstrap 3 days ago, then 2 days.
        for days_ago, depletion, etc, decision in (
            (3, 20.0, 20.0, "auto:bootstrap_assumed_field_capacity"),
            (2, 26.0, 6.0, "auto:daily_balance"),
            (1, 32.0, 6.0, "auto:daily_balance"),
        ):
            await self.admin.execute(
                "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, depletion_mm,"
                " deficit_mm, decision, confidence, created_by, etc_mm, irrigation_mm, rain_mm,"
                " rain_source, taw_mm, raw_mm) VALUES ($1::uuid, $2, $3, $4, $4, $5, 0.7,"
                " 'water-balance-auto', $6, 0, 0, 'station_observed', 120, 60)",
                self.tenant,
                self.field_id,
                _local_noon(days_ago).astimezone(ZoneInfo(_TZ)).date(),
                depletion,
                decision,
                etc,
            )
        return self

    async def __aexit__(self, *exc):
        try:
            async with self.admin.transaction():
                await self.admin.execute("SET LOCAL session_replication_role = replica")
                for table in (
                    "irrigation_learning_proposals",
                    "irrigation_closed_loop_records",
                    "irrigation_outcome_evidence",
                    "irrigation_water_ledger_reconciliations",
                    "canonical_as_applied_irrigation_truths",
                    "as_applied_irrigation_observations",
                    "as_applied_irrigation_receipts",
                    "as_applied_irrigation_runs",
                    "device_telemetry",
                    "device_commands_log",
                    "iot_devices",
                    "water_ledger",
                    "settings",
                    "fields",
                ):
                    await self.admin.execute(
                        f"DELETE FROM {table} WHERE tenant_id = ANY($1::uuid[])",
                        [self.tenant, self.other],
                    )
        finally:
            await self.app_pool.close()
            await self.admin.close()

    async def add_device(self, device, kind, tenant, field, measures_actuator=None):
        metadata = {"measures_actuator": measures_actuator} if measures_actuator else {}
        await self.admin.execute(
            "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id, metadata)"
            " VALUES ($1, $2::uuid, $1, $3, $4, $5::jsonb)",
            device,
            tenant,
            kind,
            field,
            json.dumps(metadata),
        )

    # ── evidence, as its owners would have written it ──
    def plan(self, *, start: _dt.datetime, volume=100.0, tenant=None, plan_id=None):
        tenant = tenant or self.tenant
        actuator = self.actuator if tenant == self.tenant else self.other_actuator
        field = self.field_id if tenant == self.tenant else self.other_field
        return self.aa.build_authorized_irrigation_plan(
            tenant_id=tenant,
            field_id=field,
            season_id=self.season_id,
            machine_id=str(uuid.uuid4()),
            controller_id=self.rt.actuator_controller_uuid(tenant, actuator),
            decision_id=f"dec-{uuid.uuid4().hex[:6]}",
            authorization_id="auth-1",
            execution_plan_id=plan_id or f"plan-{uuid.uuid4().hex[:10]}",
            planned_start_at=start,
            planned_end_at=start + _dt.timedelta(minutes=30),
            planned_depth_mm=volume / (_AREA_HA * 10.0),
            planned_volume_m3=volume,
            planned_area_ha=_AREA_HA,
            irrigation_capability_digest=_D,
            commissioning_certification_digest=_D,
            decision_content_digest=_D,
            application_profile=self.aa.PROFILE_FIXED_BLOCK_VALVE,
        )

    async def command(
        self, plan, verb: str, at: _dt.datetime, *, acked=True, tenant=None, device=None
    ):
        """A dispatch command naming its plan (payload.execution_plan_id), as the bridge sends it."""
        tenant = tenant or plan.tenant_id
        device = device or (self.actuator if tenant == self.tenant else self.other_actuator)
        command_id = f"cmd-{uuid.uuid4().hex[:12]}"
        await self.admin.execute(
            "INSERT INTO device_commands_log (tenant_id, device_id, command, payload, status,"
            " triggered_by, command_id, delivery_state, queued_at, published_at, ack_deadline)"
            " VALUES ($1::uuid, $2, $3, $4::jsonb, 'published', 'decision_dispatch', $5,"
            " 'published', $6::timestamptz, $6::timestamptz, $6::timestamptz + interval '2 minutes')",
            tenant,
            device,
            verb,
            json.dumps(
                {"execution_plan_id": plan.execution_plan_id}
                | ({"run_opening": plan.run_opening} if plan.run_opening else {})
                | ({"duration_sec": 1800} if verb == "open" else {})
            ),
            command_id,
            at - _dt.timedelta(seconds=5),
        )
        if acked:
            await self.ack(command_id, at)
        return command_id

    async def ack(self, command_id: str, at: _dt.datetime):
        await self.admin.execute(
            "UPDATE device_commands_log SET delivery_state='device_acked', device_acked_at=$2"
            " WHERE command_id=$1",
            command_id,
            at,
        )

    async def reading(self, sensor: str, value: float, unit: str, at: _dt.datetime, device=None):
        await self.admin.execute(
            "INSERT INTO device_telemetry (tenant_id, device_id, sensor_type, value, unit,"
            " recorded_at) VALUES ($1::uuid, $2, $3, $4, $5, $6)",
            self.tenant,
            device or self.meter,
            sensor,
            value,
            unit,
            at,
        )

    def _user(self, tenant: str | None = None):
        from core.canonical_schemas import UserRole, UserSchema

        return UserSchema(
            user_id="u-ops", tenant_id=tenant or self.tenant, role=UserRole.MANAGER, name_ar="م"
        )

    async def produce(self, plan, open_id, close_id=None, *, as_tenant=None, actuator=None):
        from api.platform_runtime import tenant_connection

        async with tenant_connection(self._user(as_tenant)) as conn:
            actuator = actuator or (
                self.actuator if plan.tenant_id == self.tenant else self.other_actuator
            )
            return await self.rt.record_automatic_irrigation_as_applied(
                conn,
                plan=plan,
                actuator_device_id=actuator,
                open_command_id=open_id,
                close_command_id=close_id,
            )

    async def next_decision_status(self):
        from api.irrigation_state_guard import fetch_latest_ledger_row
        from api.platform_runtime import tenant_connection

        async with tenant_connection(self._user()) as conn:
            row = await fetch_latest_ledger_row(conn, self.field_id)
            return await self.wla.resolve_applied_water_status(conn, self.field_id, row)

    async def count(self, table: str, plan) -> int:
        return await self.admin.fetchval(
            f"SELECT count(*) FROM {table} t JOIN as_applied_irrigation_runs r ON r.id = t.run_id"
            " WHERE r.execution_plan_id = $1",
            plan.execution_plan_id,
        )

    async def ledger_mm(self, days_ago: int) -> float | None:
        value = await self.admin.fetchval(
            "SELECT irrigation_mm FROM water_ledger WHERE field_id=$1 AND ledger_date=$2",
            self.field_id,
            _local_noon(days_ago).astimezone(ZoneInfo(_TZ)).date(),
        )
        return None if value is None else float(value)


def _gross_to_infiltrated(volume_m3: float) -> float:
    return volume_m3 / (_AREA_HA * 10.0) * _EFFICIENCY_PCT / 100.0


async def _measured_run(live, *, days_ago=1, start_m3=1000.0, end_m3=1090.0):
    start = _local_noon(days_ago)
    end = start + _dt.timedelta(minutes=30)
    plan = live.plan(start=start)
    open_id = await live.command(plan, "open", start)
    close_id = await live.command(plan, "close", end)
    await live.reading("water_meter_total", start_m3, "m3", start - _dt.timedelta(minutes=2))
    await live.reading("water_meter_total", end_m3, "m3", end + _dt.timedelta(minutes=2))
    return plan, open_id, close_id


async def _finalize(live, run_id, rec=None):
    from api.platform_runtime import tenant_connection

    rec = rec or {}
    digests = {
        "decision_content_digest": _D,
        "authorization_digest": rec.get("authorization_digest", _D),
        "execution_plan_digest": rec.get("execution_plan_digest", _D),
        "as_applied_digest": rec.get("as_applied_digest", _D),
        "water_ledger_event_digest": rec.get("water_ledger_event_digest", _D),
    }
    async with tenant_connection(live._user()) as conn:
        return await live.rt.finalize_irrigation_closed_loop(
            conn,
            run_id=run_id,
            measured_at=_dt.datetime.now(_dt.UTC),
            expected_depletion_after_mm=20.0,
            source_digests=digests,
        )


async def test_meter_reading_is_measured_booked_once_and_the_next_decision_reads_it(monkeypatch):
    async with Live(monkeypatch) as live:
        plan, open_id, close_id = await _measured_run(live)
        before = await live.ledger_mm(1)
        out = await live.produce(plan, open_id, close_id)
        assert out["status"] == "reconciled", out
        assert out["volume_quality"] == "measured_meter"
        rec = out["reconciliation"]
        assert rec["applied_volume_m3"] == pytest.approx(90.0)
        assert rec["applied_depth_mm"] == pytest.approx(4.5)
        assert await live.ledger_mm(1) == pytest.approx(
            (before or 0.0) + _gross_to_infiltrated(90.0)
        )
        assert await live.next_decision_status() == "recorded"


async def test_flow_times_confirmed_interval_is_derived(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        end = start + _dt.timedelta(minutes=30)
        plan = live.plan(start=start)
        open_id = await live.command(plan, "open", start)
        close_id = await live.command(plan, "close", end)
        for minute in (5, 10, 20, 25):
            await live.reading(
                "water_flow_rate", 180.0, "m3/h", start + _dt.timedelta(minutes=minute)
            )
        out = await live.produce(plan, open_id, close_id)
        assert out["status"] == "reconciled", out
        assert out["volume_quality"] == "derived_flow_time"
        assert out["reconciliation"]["applied_volume_m3"] == pytest.approx(90.0)  # 50 L/s, 30 min


async def test_no_telemetry_is_provisional_nothing_booked_and_consumers_say_so(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        plan = live.plan(start=start)
        assert await live.next_decision_status() == "recorded"
        open_id = await live.command(plan, "open", start)
        close_id = await live.command(plan, "close", start + _dt.timedelta(minutes=30))
        before = await live.ledger_mm(1)
        out = await live.produce(plan, open_id, close_id)
        assert out["status"] == "blocked" and out["volume_quality"] == "estimated_provisional"
        assert out["reconciliation"]["provisional_volume_m3"] == pytest.approx(100.0)
        assert await live.ledger_mm(1) == before
        assert await live.count("irrigation_water_ledger_reconciliations", plan) == 0
        # The next decision does not read the unmeasured run as "no irrigation".
        assert await live.next_decision_status() == "volume_untracked"
        # The outcome refuses to score the plan's volume as applied water.
        closed = await _finalize(live, out["producer"]["run_id"])
        assert closed["status"] == "blocked"
        assert closed["volume_quality"] == "estimated_provisional"


async def test_close_auto_closed_on_the_mesh_is_not_confirmed(monkeypatch):
    async with Live(monkeypatch) as live:
        plan, open_id, _close = await _measured_run(live)
        out = await live.produce(plan, open_id, None)  # the device closed on its own timer
        assert out["volume_quality"] == "estimated_provisional"
        assert out["producer"]["telemetry"] == "NOT_ATTRIBUTABLE_WITHOUT_CONFIRMED_INTERVAL"
        assert "CLOSE_NOT_DEVICE_CONFIRMED" in out["reconciliation"]["truth"]["blocking_reasons"]


async def test_replayed_reading_and_replayed_producer_make_one_row_and_one_booking(monkeypatch):
    async with Live(monkeypatch) as live:
        plan, open_id, close_id = await _measured_run(live)
        end = _local_noon(1) + _dt.timedelta(minutes=32)
        await live.reading("water_meter_total", 1090.0, "m3", end)  # the same reading again
        before = await live.ledger_mm(1)
        first = await live.produce(plan, open_id, close_id)
        second = await live.produce(plan, open_id, close_id)
        assert first["status"] == "reconciled", first
        assert second["reconciliation"]["idempotent_replay"] is True
        assert second["producer"]["observations_inserted"] == 0
        assert second["producer"]["open"]["inserted"] is False
        assert await live.count("as_applied_irrigation_observations", plan) == 2
        assert await live.count("as_applied_irrigation_receipts", plan) == 2
        assert await live.count("irrigation_water_ledger_reconciliations", plan) == 1
        assert await live.ledger_mm(1) == pytest.approx(
            (before or 0.0) + _gross_to_infiltrated(90.0)
        )


async def test_other_tenant_is_refused_and_cannot_see_the_commands(monkeypatch):
    async with Live(monkeypatch) as live:
        plan, open_id, close_id = await _measured_run(live)
        refused = await live.produce(plan, open_id, close_id, as_tenant=live.other)
        assert refused == {"status": "blocked", "reason": "AS_APPLIED_TENANT_MISMATCH"}
        # The other tenant's own plan naming this tenant's commands: RLS hides them.
        theirs = live.plan(start=_local_noon(1), tenant=live.other)
        out = await live.produce(theirs, open_id, close_id, as_tenant=live.other)
        assert out["producer"]["open"] == {"confirmed": False, "reason": "COMMAND_NOT_FOUND"}
        assert out["volume_quality"] == "estimated_provisional"
        assert await live.count("as_applied_irrigation_receipts", plan) == 0


async def test_late_measurement_replaces_provisional_once_and_recomputes_the_later_day(
    monkeypatch,
):
    async with Live(monkeypatch) as live:
        start = _local_noon(2)
        end = start + _dt.timedelta(minutes=30)
        plan = live.plan(start=start)
        open_id = await live.command(plan, "open", start)
        close_id = await live.command(plan, "close", end, acked=False)  # ack not yet received
        await live.reading("water_meter_total", 500.0, "m3", start - _dt.timedelta(minutes=1))
        day_two = await live.ledger_mm(2)
        depletion_day_one = await live.admin.fetchval(
            "SELECT depletion_mm FROM water_ledger WHERE field_id=$1 AND ledger_date=$2",
            live.field_id,
            _local_noon(1).astimezone(ZoneInfo(_TZ)).date(),
        )
        first = await live.produce(plan, open_id, close_id)
        assert first["volume_quality"] == "estimated_provisional"
        assert await live.next_decision_status() == "volume_untracked"
        # Late: the close ack and the end reading arrive after yesterday was computed.
        await live.ack(close_id, end)
        await live.reading("water_meter_total", 560.0, "m3", end + _dt.timedelta(minutes=1))
        second = await live.produce(plan, open_id, close_id)
        assert second["status"] == "reconciled", second
        assert second["volume_quality"] == "measured_meter"
        rec = second["reconciliation"]
        assert rec["applied_volume_m3"] == pytest.approx(60.0)
        booked = (day_two or 0.0) + _gross_to_infiltrated(60.0)
        assert await live.ledger_mm(2) == pytest.approx(booked)
        # The later computed day is rebuilt from the booked water, or named stale — never silent.
        assert (
            rec["ledger_chain_stale_from"] is not None or len(rec["ledger_recomputed_dates"]) == 2
        )
        if rec["ledger_chain_stale_from"] is None:
            after = await live.admin.fetchval(
                "SELECT depletion_mm FROM water_ledger WHERE field_id=$1 AND ledger_date=$2",
                live.field_id,
                _local_noon(1).astimezone(ZoneInfo(_TZ)).date(),
            )
            assert float(after) < float(depletion_day_one)
        assert await live.next_decision_status() == "recorded"
        third = await live.produce(plan, open_id, close_id)
        assert third["reconciliation"]["idempotent_replay"] is True
        assert await live.ledger_mm(2) == pytest.approx(booked)


async def test_meter_reset_is_never_negative(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        plan, open_id, close_id = await _measured_run(live, start_m3=99990.0, end_m3=40.0)
        await live.reading("water_meter_total", 5.0, "m3", start + _dt.timedelta(minutes=10))
        out = await live.produce(plan, open_id, close_id)
        assert out["volume_quality"] == "estimated_provisional"
        meter = out["reconciliation"]["truth"]["measurement"]["meter"]
        assert meter["reliable"] is False and meter["volume_m3"] is None
        assert "METER_RESET_IN_INTERVAL" in meter["reasons"]


async def test_meter_beats_flow_time_and_the_conflict_is_named(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        plan, open_id, close_id = await _measured_run(live)
        for minute in (5, 10, 20, 25):  # 36 m3 by flow x time against 90 metered
            await live.reading(
                "water_flow_rate", 20.0, "lps", start + _dt.timedelta(minutes=minute)
            )
        out = await live.produce(plan, open_id, close_id)
        assert out["volume_quality"] == "measured_meter"
        assert out["reconciliation"]["applied_volume_m3"] == pytest.approx(90.0)
        conflict = out["reconciliation"]["truth"]["measurement"]["conflict"]
        assert conflict["resolution"] == "meter_wins"


async def test_units_are_converted_and_an_ambiguous_gallon_is_refused(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        end = start + _dt.timedelta(minutes=30)
        plan = live.plan(start=start)
        open_id = await live.command(plan, "open", start)
        close_id = await live.command(plan, "close", end)
        await live.reading("water_meter_total", 1_000_000.0, "L", start - _dt.timedelta(minutes=1))
        await live.reading("water_meter_total", 1_090_000.0, "L", end + _dt.timedelta(minutes=1))
        await live.reading("water_meter_total", 300_000.0, "gal", end + _dt.timedelta(minutes=3))
        out = await live.produce(plan, open_id, close_id)
        assert out["volume_quality"] == "measured_meter"
        assert out["reconciliation"]["applied_volume_m3"] == pytest.approx(90.0)
        refused = out["producer"]["readings_refused"]
        assert len(refused) == 1 and refused[0].endswith("METER_VOLUME_UNIT_AMBIGUOUS:gal")
        assert await live.count("as_applied_irrigation_observations", plan) == 2


async def test_outcome_scores_the_measured_depth(monkeypatch):
    async with Live(monkeypatch) as live:
        plan, open_id, close_id = await _measured_run(live, end_m3=1060.0)  # 60 of 100 planned
        out = await live.produce(plan, open_id, close_id)
        assert out["status"] == "reconciled", out
        closed = await _finalize(live, out["producer"]["run_id"], out["reconciliation"])
        assert closed.get("status") == "completed", closed
        assert closed["applied_volume_quality"] == "measured_meter"
        assert closed["applied_depth_mm"] == pytest.approx(3.0)  # 60 m3 over 2 ha, not 5 mm


# ── review of #2010 (probes L1–L5 and mutants M4–M13), kept as permanent tests ──


async def test_L1_a_second_meter_is_never_merged(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        end = start + _dt.timedelta(minutes=30)
        unbound = f"aap-wm2-{uuid.uuid4().hex[:6]}"
        await live.add_device(unbound, "water_meter", live.tenant, live.field_id)  # not bound
        plan = live.plan(start=start)
        o = await live.command(plan, "open", start)
        c = await live.command(plan, "close", end)
        await live.reading("water_meter_total", 1000.0, "m3", start - _dt.timedelta(minutes=2))
        await live.reading(
            "water_meter_total", 5000.0, "m3", end + _dt.timedelta(minutes=2), device=unbound
        )
        out = await live.produce(plan, o, c)
        # The unbound meter never counts: the bound one has no end reading.
        assert out["volume_quality"] == "estimated_provisional", out
        assert out["reconciliation"].get("applied_volume_m3") is None


async def test_L1b_two_meters_bound_to_one_actuator_are_ambiguous(monkeypatch):
    async with Live(monkeypatch) as live:
        second = f"aap-wm3-{uuid.uuid4().hex[:6]}"
        await live.add_device(second, "water_meter", live.tenant, live.field_id, live.actuator)
        plan, o, c = await _measured_run(live)
        end = _local_noon(1) + _dt.timedelta(minutes=30)
        await live.reading(
            "water_meter_total", 7000.0, "m3", end + _dt.timedelta(minutes=1), device=second
        )
        await live.reading(
            "water_meter_total",
            6900.0,
            "m3",
            _local_noon(1) - _dt.timedelta(minutes=1),
            device=second,
        )
        out = await live.produce(plan, o, c)
        assert out["volume_quality"] == "estimated_provisional", out
        assert "METER_SERIES_AMBIGUOUS" in out["reconciliation"]["truth"]["limitations"]


async def test_M6_a_bound_device_that_is_not_a_water_meter_never_counts(monkeypatch):
    async with Live(monkeypatch) as live:
        other = f"aap-oth-{uuid.uuid4().hex[:6]}"
        await live.add_device(other, "other", live.tenant, live.field_id, live.actuator)
        start = _local_noon(1)
        end = start + _dt.timedelta(minutes=30)
        plan = live.plan(start=start)
        o = await live.command(plan, "open", start)
        c = await live.command(plan, "close", end)
        for value, at in (
            (1000.0, start - _dt.timedelta(minutes=1)),
            (1090.0, end + _dt.timedelta(minutes=1)),
        ):
            await live.reading("water_meter_total", value, "m3", at, device=other)
        out = await live.produce(plan, o, c)
        assert out["volume_quality"] == "estimated_provisional", out


async def test_L2_adjacent_runs_never_book_the_same_water_twice(monkeypatch):
    async with Live(monkeypatch) as live:
        s1 = _local_noon(1)
        e1 = s1 + _dt.timedelta(minutes=30)
        s2 = e1 + _dt.timedelta(minutes=10)
        e2 = s2 + _dt.timedelta(minutes=30)
        p1, p2 = live.plan(start=s1), live.plan(start=s2)
        o1, c1 = await live.command(p1, "open", s1), await live.command(p1, "close", e1)
        o2, c2 = await live.command(p2, "open", s2), await live.command(p2, "close", e2)
        # Sparse: one reading before both runs, one after both (200 m3 in total).
        await live.reading("water_meter_total", 1000.0, "m3", s1 - _dt.timedelta(minutes=2))
        await live.reading("water_meter_total", 1200.0, "m3", e2 + _dt.timedelta(minutes=2))
        a = await live.produce(p1, o1, c1)
        b = await live.produce(p2, o2, c2)
        booked = [
            r["reconciliation"].get("applied_volume_m3")
            for r in (a, b)
            if r["status"] == "reconciled"
        ]
        assert sum(booked) <= 200.0 + 1e-9, (a, b)
        assert a["volume_quality"] == b["volume_quality"] == "estimated_provisional"


async def test_L2b_a_reading_between_runs_splits_the_water_once(monkeypatch):
    async with Live(monkeypatch) as live:
        s1 = _local_noon(1)
        e1 = s1 + _dt.timedelta(minutes=30)
        s2 = e1 + _dt.timedelta(minutes=10)
        e2 = s2 + _dt.timedelta(minutes=30)
        p1, p2 = live.plan(start=s1), live.plan(start=s2)
        o1, c1 = await live.command(p1, "open", s1), await live.command(p1, "close", e1)
        o2, c2 = await live.command(p2, "open", s2), await live.command(p2, "close", e2)
        await live.reading("water_meter_total", 1000.0, "m3", s1 - _dt.timedelta(minutes=2))
        await live.reading("water_meter_total", 1090.0, "m3", e1 + _dt.timedelta(minutes=5))
        await live.reading("water_meter_total", 1200.0, "m3", e2 + _dt.timedelta(minutes=2))
        a = await live.produce(p1, o1, c1)
        b = await live.produce(p2, o2, c2)
        assert a["volume_quality"] == b["volume_quality"] == "measured_meter", (a, b)
        total = a["reconciliation"]["applied_volume_m3"] + b["reconciliation"]["applied_volume_m3"]
        assert total == pytest.approx(200.0)


async def test_M7_a_bracket_six_hours_away_is_not_measured(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        end = start + _dt.timedelta(minutes=30)
        plan = live.plan(start=start)
        o, c = await live.command(plan, "open", start), await live.command(plan, "close", end)
        await live.reading("water_meter_total", 0.0, "m3", start - _dt.timedelta(hours=6))
        await live.reading("water_meter_total", 900.0, "m3", end + _dt.timedelta(hours=6))
        out = await live.produce(plan, o, c)
        assert out["volume_quality"] == "estimated_provisional", out


async def test_L3_commands_are_bound_to_their_plan(monkeypatch):
    async with Live(monkeypatch) as live:
        p1, o, c = await _measured_run(live)
        p2 = live.plan(start=_local_noon(1))
        a = await live.produce(p1, o, c)
        b = await live.produce(p2, o, c)
        assert a["status"] == "reconciled"
        assert b["producer"]["open"] == {"confirmed": False, "reason": "COMMAND_NOT_BOUND_TO_PLAN"}
        assert b["status"] == "blocked" and b["volume_quality"] == "estimated_provisional"
        assert await live.count("irrigation_water_ledger_reconciliations", p2) == 0


async def test_a_command_already_used_by_another_run_is_refused(monkeypatch):
    async with Live(monkeypatch) as live:
        plan, o, c = await _measured_run(live)
        other = live.plan(start=_local_noon(1))
        seeded = await live.produce(other, await live.command(other, "open", _local_noon(1)))
        # A receipt for this plan's OPEN command already belongs to the other run.
        await live.admin.execute(
            "INSERT INTO as_applied_irrigation_receipts (tenant_id, run_id, controller_id,"
            " receipt_id, state, sequence_number, observed_at, controller_command_digest,"
            " payload_digest, receipt_digest) VALUES ($1::uuid, $2::uuid, $3::uuid, $4,"
            " 'running', 7, now() - interval '1 day', $5, $5, $6)",
            live.tenant,
            seeded["producer"]["run_id"],
            plan.controller_id,
            f"cmd:{o}",
            _D,
            uuid.uuid4().hex * 2,
        )
        out = await live.produce(plan, o, c)
        assert out["producer"]["open"]["reason"] == "COMMAND_ALREADY_USED_BY_ANOTHER_RUN"
        assert out["status"] == "blocked"


async def test_a_command_outside_the_plan_window_is_refused(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        plan = live.plan(start=start)
        late = start + _dt.timedelta(hours=3)
        o = await live.command(plan, "open", late)
        c = await live.command(plan, "close", late + _dt.timedelta(minutes=30))
        out = await live.produce(plan, o, c)
        assert out["producer"]["open"]["reason"] == "COMMAND_OUTSIDE_PLAN_WINDOW"


async def test_M5_an_open_cannot_close_the_interval(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        plan = live.plan(start=start)
        o = await live.command(plan, "open", start)
        second_open = await live.command(plan, "open", start + _dt.timedelta(minutes=30))
        out = await live.produce(plan, o, second_open)
        assert out["producer"]["close"]["reason"] == "COMMAND_KIND_MISMATCH"
        assert out["volume_quality"] == "estimated_provisional"


async def test_M12_a_command_of_another_device_is_refused(monkeypatch):
    async with Live(monkeypatch) as live:
        other_valve = f"aap-act2-{uuid.uuid4().hex[:6]}"
        await live.add_device(other_valve, "actuator", live.tenant, live.field_id)
        start = _local_noon(1)
        plan = live.plan(start=start)
        o = await live.command(plan, "open", start, device=other_valve)
        out = await live.produce(plan, o, None)
        assert out["producer"]["open"]["reason"] == "COMMAND_DEVICE_MISMATCH"


async def test_M13_a_replay_with_another_stored_actuator_is_refused(monkeypatch):
    async with Live(monkeypatch) as live:
        plan, o, c = await _measured_run(live)
        first = await live.produce(plan, o, c)
        async with live.admin.transaction():
            await live.admin.execute("SET LOCAL session_replication_role = replica")  # past v334
            await live.admin.execute(
                "UPDATE as_applied_irrigation_runs SET actuator_device_id='someone-else'"
                " WHERE id=$1::uuid",
                first["producer"]["run_id"],
            )
        again = await live.produce(plan, o, c)
        assert again == {"status": "blocked", "reason": "AS_APPLIED_RUN_PLAN_CONFLICT"}


async def test_L5_a_published_close_with_an_ack_time_but_no_ack_is_not_confirmed(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        end = start + _dt.timedelta(minutes=30)
        plan = live.plan(start=start)
        o = await live.command(plan, "open", start)
        c = await live.command(plan, "close", end, acked=False)
        await live.admin.execute(
            "UPDATE device_commands_log SET device_acked_at=$2 WHERE command_id=$1", c, end
        )
        await live.reading("water_meter_total", 1000.0, "m3", start - _dt.timedelta(minutes=2))
        await live.reading("water_meter_total", 1090.0, "m3", end + _dt.timedelta(minutes=2))
        out = await live.produce(plan, o, c)
        assert out["producer"]["close"] == {
            "confirmed": False,
            "reason": "NOT_DEVICE_ACKED:published",
        }
        assert out["volume_quality"] == "estimated_provisional"


async def _provisional_run(live, *, days_ago=1):
    start = _local_noon(days_ago)
    plan = live.plan(start=start)
    o = await live.command(plan, "open", start)
    out = await live.produce(plan, o, None)  # timer-closed: never measured
    assert out["volume_quality"] == "estimated_provisional"
    return plan


async def _carried(live):
    from api.platform_runtime import tenant_connection

    async with tenant_connection(live._user()) as conn:
        return await live.wla.provisional_automatic_runs(conn, live.field_id)


@contextlib.asynccontextmanager
async def _restricted_after(live, ddl: str):
    """The restricted role after ``ddl``, inside a transaction that is rolled back."""
    role = await live.app_pool.fetchval("SELECT quote_ident(current_user)")
    tx = live.admin.transaction()
    await tx.start()
    try:
        await live.admin.execute(ddl.format(role=role))
        await live.admin.execute(f"SET LOCAL ROLE {role}")
        await live.admin.execute(
            "SELECT set_config('app.current_tenant', $1, true)", str(live.tenant)
        )
        yield live.admin
    finally:
        await tx.rollback()


_REVOKED = "REVOKE ALL ON as_applied_irrigation_runs FROM {role}, PUBLIC"
_BEFORE_V316 = "ALTER TABLE as_applied_irrigation_runs RENAME COLUMN application_profile TO gone"


async def test_a_run_table_the_role_cannot_read_never_says_recorded(monkeypatch):
    """information_schema hides what the role cannot read: a blocking run looked like no run."""
    from api.irrigation_state_guard import fetch_latest_ledger_row

    async with Live(monkeypatch) as live:
        await _provisional_run(live)
        assert await live.next_decision_status() == "volume_untracked"
        async with _restricted_after(live, _REVOKED) as conn:
            row = await fetch_latest_ledger_row(conn, live.field_id)
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await live.wla.resolve_applied_water_status(conn, live.field_id, row)
        # Control: without v316's column there is no automatic run to find.
        async with _restricted_after(live, _BEFORE_V316) as conn:
            row = await fetch_latest_ledger_row(conn, live.field_id)
            assert (
                await live.wla.resolve_applied_water_status(conn, live.field_id, row) == "recorded"
            )


async def test_the_producer_does_not_call_an_unreadable_table_a_missing_migration(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        plan = live.plan(start=start)
        run = {"plan": plan, "actuator_device_id": live.actuator}
        run["open_command_id"] = await live.command(plan, "open", start)
        async with _restricted_after(live, _REVOKED) as conn:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await live.rt.record_automatic_irrigation_as_applied(conn, **run)
        async with _restricted_after(live, _BEFORE_V316) as conn:
            out = await live.rt.record_automatic_irrigation_as_applied(conn, **run)
        assert out["reason"] == "AS_APPLIED_PRODUCER_MIGRATION_V316_REQUIRED"


def _opening(live, plan, number, *, volume=50.0):
    """The authorized plan of one opening of ``plan``'s sealed run, with that opening's volume."""
    said = {k: v for k, v in plan.to_dict().items() if k not in ("plan_digest", "run_opening")}
    said |= {"planned_volume_m3": volume, "planned_depth_mm": volume / (_AREA_HA * 10.0)}
    return live.aa.build_authorized_irrigation_plan(**said, run_opening=number)


async def _two_openings(live, *, soak=8, between=1045.0):
    """Two openings of 10 minutes, ``soak`` apart. One meter reading in the soak ends the first
    and starts the second."""
    minute = _dt.timedelta(minutes=1)
    start = _local_noon(1)
    whole = live.plan(start=start)
    out = []
    at = start
    for number in (1, 2):
        plan = _opening(live, whole, number)
        open_id = await live.command(plan, "open", at)
        close_id = await live.command(plan, "close", at + 10 * minute)
        out.append((plan, open_id, close_id))
        at += (10 + soak) * minute
    readings = [(start - 2 * minute, 1000.0), (start + (20 + soak + 2) * minute, 1095.0)]
    if between is not None:
        readings.append((start + (10 + soak / 2) * minute, between))
    for when, m3 in readings:
        await live.reading("water_meter_total", m3, "m3", when)
    return whole, out


async def test_each_opening_of_a_sealed_run_is_measured_and_booked_as_itself(monkeypatch):
    async with Live(monkeypatch) as live:
        whole, openings = await _two_openings(live)
        before = await live.ledger_mm(1) or 0.0
        runs = []
        # Produced last first: the order of the records says nothing about the water.
        for plan, open_id, close_id in reversed(openings):
            out = await live.produce(plan, open_id, close_id)
            assert out["status"] == "reconciled", out
            assert out["volume_quality"] == "measured_meter"
            runs.append((out["producer"]["run_id"], out["reconciliation"]["applied_volume_m3"]))
        assert [m3 for _run, m3 in runs] == [50.0, 45.0]
        assert await live.ledger_mm(1) == pytest.approx(before + _gross_to_infiltrated(95.0))
        rows = await live.admin.fetch(
            "SELECT id::text AS id, run_opening, planned_volume_m3::float8 AS m3"
            " FROM as_applied_irrigation_runs WHERE execution_plan_id = $1 ORDER BY run_opening",
            whole.execution_plan_id,
        )
        assert [(r["run_opening"], r["m3"]) for r in rows] == [(1, 50.0), (2, 50.0)]
        assert [r["id"] for r in rows] == [runs[1][0], runs[0][0]]
        # The one reading in the soak is evidence of both.
        assert await live.count("as_applied_irrigation_observations", whole) == 4
        assert await live.count("irrigation_water_ledger_reconciliations", whole) == 2
        # Again: nothing new, and nothing booked twice.
        for plan, open_id, close_id in openings:
            again = await live.produce(plan, open_id, close_id)
            assert again["reconciliation"]["idempotent_replay"] is True, again
            assert again["producer"]["observations_inserted"] == 0
        assert await live.ledger_mm(1) == pytest.approx(before + _gross_to_infiltrated(95.0))
        # One opening is not the irrigation: nothing is announced as completed.
        assert not await live.admin.fetchval(
            "SELECT count(*) FROM events WHERE tenant_id = $1::uuid"
            " AND event_type = 'irrigation.execution.completed'",
            live.tenant,
        )


async def test_without_a_reading_in_the_soak_no_opening_takes_the_others_water(monkeypatch):
    async with Live(monkeypatch) as live:
        whole, openings = await _two_openings(live, between=None)
        before = await live.ledger_mm(1)
        # The first is asked when nothing else is registered: the second is known by its commands.
        for (plan, open_id, close_id), missing in zip(
            openings, ("METER_END_READING_REQUIRED", "METER_START_READING_REQUIRED"), strict=True
        ):
            out = await live.produce(plan, open_id, close_id)
            assert out["status"] == "blocked" and out["volume_quality"] == "estimated_provisional"
            assert out["reconciliation"]["provisional_volume_m3"] == 50.0
            assert missing in json.dumps(out["reconciliation"]["truth"]), out
        assert await live.ledger_mm(1) == before
        assert await live.count("irrigation_water_ledger_reconciliations", whole) == 0
        assert await live.next_decision_status() == "volume_untracked"


async def test_a_short_soak_never_books_the_water_of_both_openings_to_one(monkeypatch):
    """A reading inside the tolerance on the far side of the other opening bounds both."""
    async with Live(monkeypatch) as live:
        minute = _dt.timedelta(minutes=1)
        start = _local_noon(1)
        whole = live.plan(start=start)
        first, second = (_opening(live, whole, n) for n in (1, 2))
        ids = [
            await live.command(plan, verb, start + at * minute)
            for plan, verb, at in (
                (first, "open", 0),
                (first, "close", 10),
                (second, "open", 11),
                (second, "close", 15),
            )
        ]
        await live.reading("water_meter_total", 1000.0, "m3", start - 2 * minute)
        await live.reading("water_meter_total", 1070.0, "m3", start + 17 * minute)
        out = await live.produce(first, ids[0], ids[1])
        assert out["status"] == "blocked", out
        assert "METER_BRACKET_SPANS_ANOTHER_RUN" in json.dumps(out["reconciliation"]["truth"])
        # The registered runs say so too, once the plan's other opening is one of them.
        await live.produce(second, ids[2], ids[3])
        async with _restricted_after(live, "SELECT 1") as conn:
            intervals = await live.rt._actuator_command_intervals(conn, out["producer"]["run_id"])
        assert intervals == [(start + 11 * minute, start + 15 * minute)]


async def test_a_command_belongs_to_its_own_opening_alone(monkeypatch):
    async with Live(monkeypatch) as live:
        whole, ((first, open_1, close_1), (second, open_2, _close_2)) = await _two_openings(live)
        for plan, open_id in ((first, open_2), (second, open_1), (whole, open_1)):
            out = await live.produce(plan, open_id)
            assert out["producer"]["open"] == {
                "confirmed": False,
                "reason": "COMMAND_IS_ANOTHER_OPENING",
            }
        # A plan with no openings, and a command that names none, are as before.
        plain, open_id, close_id = await _measured_run(live, days_ago=2)
        assert (await live.produce(plain, open_id, close_id))["status"] == "reconciled"
        out = await live.produce(_opening(live, plain, 1), open_id, close_id)
        assert out["producer"]["open"]["reason"] == "COMMAND_IS_ANOTHER_OPENING"


async def test_the_openings_volume_and_number_are_what_was_registered(monkeypatch):
    async with Live(monkeypatch) as live:
        whole, ((plan, open_id, close_id), _second) = await _two_openings(live)
        run = (await live.produce(plan, open_id, close_id))["producer"]["run_id"]
        again = await live.produce(_opening(live, whole, 1, volume=60.0), open_id, close_id)
        assert again == {"status": "blocked", "reason": "AS_APPLIED_RUN_PLAN_CONFLICT"}
        row = dict(
            await live.admin.fetchrow(
                "SELECT * FROM as_applied_irrigation_runs WHERE id = $1::uuid", run
            )
        )
        assert live.rt._plan_from_row(row) == plan
        assert live.rt._plan_from_row({**row, "run_opening": 2}).plan_digest != plan.plan_digest
        for number in (0, True, 1.0):
            with pytest.raises(ValueError, match="RUN_OPENING_INVALID"):
                _opening(live, whole, number)
        with pytest.raises(asyncpg.UniqueViolationError):
            await live.admin.execute(
                "INSERT INTO as_applied_irrigation_runs SELECT (jsonb_populate_record(r,"
                " jsonb_build_object('id', gen_random_uuid()))).* FROM as_applied_irrigation_runs r"
                " WHERE id = $1::uuid",
                run,
            )


async def test_before_v335_only_the_whole_plan_can_be_recorded(monkeypatch):
    before = "ALTER TABLE as_applied_irrigation_runs RENAME COLUMN run_opening TO gone"
    async with Live(monkeypatch) as live:
        plan, open_id, close_id = await _measured_run(live)
        run = {"actuator_device_id": live.actuator, "open_command_id": open_id}
        async with _restricted_after(live, before) as conn:
            out = await live.rt.record_automatic_irrigation_as_applied(
                conn, plan=_opening(live, plan, 1), **run
            )
            assert out["reason"] == "AS_APPLIED_RUN_OPENING_MIGRATION_V335_REQUIRED"
            for replay in (False, True):
                out = await live.rt.record_automatic_irrigation_as_applied(
                    conn, plan=plan, close_command_id=close_id, **run
                )
                assert out["status"] == "reconciled", out
                assert bool(out["reconciliation"].get("idempotent_replay")) is replay


async def test_L4_provisional_blocks_only_inside_its_window(monkeypatch):
    """The window ends with a booking or a later ledger anchor, never with age."""
    async with Live(monkeypatch) as live:
        plan = await _provisional_run(live)
        assert await live.next_decision_status() == "volume_untracked"
        # Age does not put its water into the balance: past the former 72 hours it still blocks.
        await live.admin.execute(
            "UPDATE water_ledger SET ledger_date = ledger_date - 30"
            " WHERE field_id=$1 AND decision LIKE '%bootstrap%'",
            live.field_id,
        )
        # The day after 28 skipped ones, as the worker estimates it: dry down to its capacity.
        await live.admin.execute(
            "UPDATE water_ledger SET depletion_mm = 120, decision = CASE ledger_date WHEN $2"
            " THEN 'auto:missing_days_consumption_estimated' ELSE decision END"
            " WHERE field_id=$1 AND decision NOT LIKE '%bootstrap%'",
            live.field_id,
            _local_noon(2).astimezone(ZoneInfo(_TZ)).date(),
        )
        async with live.admin.transaction():
            await live.admin.execute("SET LOCAL session_replication_role = replica")  # past v334
            await live.admin.execute(
                "UPDATE as_applied_irrigation_receipts SET observed_at = now() - make_interval("
                "hours => $2) WHERE run_id IN (SELECT id FROM as_applied_irrigation_runs"
                " WHERE execution_plan_id=$1)",
                plan.execution_plan_id,
                73,
            )
        assert await live.next_decision_status() == "volume_untracked"
        assert (await _carried(live)) == {
            "blocking": [plan.execution_plan_id],
            "carried_unmeasured": [],
        }


async def test_L4_a_later_ledger_anchor_releases_a_provisional_run(monkeypatch):
    async with Live(monkeypatch) as live:
        plan = await _provisional_run(live, days_ago=2)
        assert await live.next_decision_status() == "volume_untracked"
        # (b) the chain re-anchors after the run (a computed zero depletion yesterday).
        await live.admin.execute(
            "UPDATE water_ledger SET depletion_mm = 0, irrigation_mm = 40 WHERE field_id=$1 AND ledger_date=$2",
            live.field_id,
            _local_noon(1).astimezone(ZoneInfo(_TZ)).date(),
        )
        assert await live.next_decision_status() == "recorded"
        assert (await _carried(live))["carried_unmeasured"] == [plan.execution_plan_id]


@pytest.mark.parametrize(("refused", "status"), [(True, "recorded"), (False, "volume_untracked")])
async def test_M9_a_run_with_no_confirmed_open_does_not_block(monkeypatch, refused, status):
    """Unless the OPEN may have run all the same: an unanswered command is not a refused one."""
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        plan = live.plan(start=start)
        o = await live.command(plan, "open", start, acked=False)
        c = await live.command(plan, "close", start + _dt.timedelta(minutes=30))
        out = await live.produce(plan, o, c)  # only the close is confirmed
        assert out["volume_quality"] == "estimated_provisional"
        if refused:
            await live.admin.execute(
                "UPDATE device_commands_log SET delivery_state = 'device_rejected',"
                " device_rejected_at = now() WHERE command_id = $1",
                o,
            )
        assert await live.next_decision_status() == status


async def test_M10_verified_water_not_entered_in_the_balance_still_blocks(monkeypatch):
    async with Live(monkeypatch) as live:
        await live.admin.execute(
            "UPDATE fields SET irrigation_efficiency_pct = NULL WHERE field_id=$1", live.field_id
        )
        plan, o, c = await _measured_run(live)
        out = await live.produce(plan, o, c)
        assert out["status"] == "persisted", out  # verified, not booked (efficiency unknown)
        assert await live.next_decision_status() == "volume_untracked"


async def test_late_meter_after_a_derived_booking_is_recorded_as_a_conflict(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        end = start + _dt.timedelta(minutes=30)
        plan = live.plan(start=start)
        o, c = await live.command(plan, "open", start), await live.command(plan, "close", end)
        for minute in (5, 10, 20, 25):
            await live.reading(
                "water_flow_rate", 50.0, "lps", start + _dt.timedelta(minutes=minute)
            )
        first = await live.produce(plan, o, c)
        assert first["volume_quality"] == "derived_flow_time"
        before = await live.ledger_mm(1)
        await live.reading("water_meter_total", 1000.0, "m3", start - _dt.timedelta(minutes=1))
        await live.reading("water_meter_total", 1120.0, "m3", end + _dt.timedelta(minutes=1))
        late = await live.produce(plan, o, c)
        conflict = late["producer"]["late_evidence_after_booking"]
        assert conflict["status"] == "RECORDED_NOT_REBOOKED"
        assert conflict["booked_quality"] == "derived_flow_time"
        assert conflict["later_quality"] == "measured_meter"
        assert conflict["difference_m3"] == pytest.approx(30.0)
        assert await live.ledger_mm(1) == before  # never booked twice
        stored = await live.admin.fetch(
            "SELECT t.status, t.water_ledger_eligible, t.snapshot"
            " FROM canonical_as_applied_irrigation_truths t"
            " JOIN as_applied_irrigation_runs r ON r.id = t.run_id"
            " WHERE r.execution_plan_id=$1 AND t.blocking_reasons ? 'LATE_EVIDENCE_AFTER_BOOKING'",
            plan.execution_plan_id,
        )
        assert len(stored) == 1
        # K15: recorded, never bookable (status, column and snapshot all say so).
        assert stored[0]["status"] == "blocked"
        assert stored[0]["water_ledger_eligible"] is False
        assert json.loads(stored[0]["snapshot"])["water_ledger_eligible"] is False
        # And a further replay still books nothing (reconciliation is one row per run).
        again = await live.produce(plan, o, c)
        assert again["reconciliation"]["idempotent_replay"] is True
        assert await live.ledger_mm(1) == before
        assert await live.count("irrigation_water_ledger_reconciliations", plan) == 1


async def test_B1_a_meter_not_bound_to_the_actuator_never_counts(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        end = start + _dt.timedelta(minutes=30)
        unbound = f"aap-wm4-{uuid.uuid4().hex[:6]}"
        await live.add_device(unbound, "water_meter", live.tenant, live.field_id)
        plan = live.plan(start=start)
        o, c = await live.command(plan, "open", start), await live.command(plan, "close", end)
        for value, at in (
            (1000.0, start - _dt.timedelta(minutes=1)),
            (1090.0, end + _dt.timedelta(minutes=1)),
        ):
            await live.reading("water_meter_total", value, "m3", at, device=unbound)
        out = await live.produce(plan, o, c)
        assert out["volume_quality"] == "estimated_provisional", out


async def test_B2_a_short_run_inside_the_bracket_tolerance_is_not_booked_twice(monkeypatch):
    async with Live(monkeypatch) as live:
        s1 = _local_noon(1)
        e1 = s1 + _dt.timedelta(minutes=30)
        s2, e2 = e1 + _dt.timedelta(minutes=2), e1 + _dt.timedelta(minutes=6)
        p1, p2 = live.plan(start=s1), live.plan(start=s2)
        o1, c1 = await live.command(p1, "open", s1), await live.command(p1, "close", e1)
        o2, c2 = await live.command(p2, "open", s2), await live.command(p2, "close", e2)
        await live.reading("water_meter_total", 1000.0, "m3", s1 - _dt.timedelta(minutes=2))
        await live.reading("water_meter_total", 1100.0, "m3", e1 + _dt.timedelta(minutes=9))
        await live.produce(p2, o2, c2)  # B exists first, so A sees it
        a = await live.produce(p1, o1, c1)
        assert a["volume_quality"] == "estimated_provisional", a
        assert "METER_BRACKET_SPANS_ANOTHER_RUN" in a["reconciliation"]["truth"]["limitations"]


async def test_K13_a_swept_controller_plan_is_refused_by_the_valve_producer(monkeypatch):
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        valve = live.plan(start=start)
        swept = live.aa.build_authorized_irrigation_plan(
            **{
                k: v
                for k, v in valve.to_dict().items()
                if k not in {"plan_digest", "application_profile"}
            }
        )
        o = await live.command(swept, "open", start)
        out = await live.produce(swept, o, None)
        assert out == {"status": "blocked", "reason": "AS_APPLIED_PLAN_PROFILE_NOT_VALVE"}


@pytest.mark.parametrize("order", ["A_then_B", "B_then_A"])
async def test_N3_the_overlap_check_does_not_depend_on_production_order(monkeypatch, order):
    # A 0-30, B opens 2 minutes after A closes (32-62). A's end reading (35) is inside B, and
    # B's start reading (25) is inside A: neither may book the other's water, whichever is
    # produced first. True total 180 m3.
    async with Live(monkeypatch) as live:
        s1 = _local_noon(1)
        e1 = s1 + _dt.timedelta(minutes=30)
        s2 = e1 + _dt.timedelta(minutes=2)
        e2 = s2 + _dt.timedelta(minutes=30)
        p1, p2 = live.plan(start=s1), live.plan(start=s2)
        a = (p1, await live.command(p1, "open", s1), await live.command(p1, "close", e1))
        b = (p2, await live.command(p2, "open", s2), await live.command(p2, "close", e2))
        for offset, value in ((-2, 1000.0), (25, 1070.0), (35, 1092.0), (65, 1180.0)):
            await live.reading("water_meter_total", value, "m3", s1 + _dt.timedelta(minutes=offset))
        runs = (a, b) if order == "A_then_B" else (b, a)
        outs = [await live.produce(*run) for run in runs]
        for out in outs:
            assert out["volume_quality"] == "estimated_provisional", out
            assert (
                "METER_BRACKET_SPANS_ANOTHER_RUN" in out["reconciliation"]["truth"]["limitations"]
            )


async def test_N3_a_manual_open_on_the_actuator_also_excludes_its_water(monkeypatch):
    # An OPEN with no plan (a person's command) between A's close and its end reading.
    async with Live(monkeypatch) as live:
        start = _local_noon(1)
        end = start + _dt.timedelta(minutes=30)
        plan = live.plan(start=start)
        o, c = await live.command(plan, "open", start), await live.command(plan, "close", end)
        manual = live.plan(start=end)  # only used to mint a command; payload rewritten below
        m = await live.command(manual, "open", end + _dt.timedelta(minutes=3))
        await live.admin.execute(
            "UPDATE device_commands_log SET payload='{\"duration_sec\": 300}'::jsonb"
            " WHERE command_id=$1",
            m,
        )
        await live.reading("water_meter_total", 1000.0, "m3", start - _dt.timedelta(minutes=1))
        await live.reading("water_meter_total", 1150.0, "m3", end + _dt.timedelta(minutes=9))
        out = await live.produce(plan, o, c)
        assert out["volume_quality"] == "estimated_provisional", out
