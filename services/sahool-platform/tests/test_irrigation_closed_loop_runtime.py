from __future__ import annotations

import datetime as _datetime_module
from datetime import UTC, datetime, timedelta

import pytest
from api import irrigation_closed_loop_runtime as mod

D = "a" * 64
RUN = "00000000-0000-0000-0000-000000000001"


#: Midday in the ledger's zone (Asia/Aden). The fakes date their receipts a few minutes before
#: "now"; with the real clock, a run in the first minutes after local midnight booked the water on
#: the previous day and took the past-chain path these fakes do not serve (CI run 51168080759,
#: 21:0x UTC = 00:0x Aden: three KeyError 'ledger_date'). The past-chain path has its own tests.
FIXED_NOW = _datetime_module.datetime(2026, 12, 22, 9, 0, tzinfo=UTC)


class _FixedClock(_datetime_module.datetime):
    @classmethod
    def now(cls, tz=None):
        return FIXED_NOW if tz is not None else FIXED_NOW.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch):
    import sys

    import api.irrigation_closed_loop_runtime as runtime

    monkeypatch.setattr(runtime, "datetime", _FixedClock)
    monkeypatch.setattr(sys.modules[__name__], "datetime", _FixedClock)


class FakeConn:
    def __init__(self, efficiency_pct=100.0):
        self.reconciliation = None
        self.writes = []
        self.efficiency_pct = efficiency_pct
        self.reads = []

    async def fetchrow(self, sql, *args):
        now = datetime.now(UTC)
        if "as_applied_irrigation_runs" in sql:
            return {
                "id": RUN,
                "tenant_id": "11111111-1111-1111-1111-111111111111",
                "field_id": "field-1",
                "season_id": "season-1",
                "machine_id": "22222222-2222-2222-2222-222222222222",
                "controller_id": "33333333-3333-3333-3333-333333333333",
                "decision_id": "decision-1",
                "authorization_id": "auth-1",
                "execution_plan_id": "plan-1",
                "planned_start_at": now - timedelta(minutes=20),
                "planned_end_at": now - timedelta(minutes=5),
                "planned_depth_mm": 1.2,
                "planned_volume_m3": 60.0,
                "planned_area_ha": 5.0,
                "irrigation_capability_digest": D,
                "commissioning_certification_digest": D,
                "decision_content_digest": D,
                "created_at": now - timedelta(minutes=20),
            }
        if "irrigation_water_ledger_reconciliations" in sql:
            return None
        return None

    async def fetch(self, sql, *args):
        now = datetime.now(UTC)
        if "as_applied_irrigation_receipts" in sql:
            # running -> completed brackets the 20 runtime-minutes measured below.
            return [
                {
                    "controller_id": "33333333-3333-3333-3333-333333333333",
                    "receipt_id": "r0",
                    "state": "running",
                    "sequence_number": 0,
                    "observed_at": now - timedelta(minutes=22),
                    "controller_command_digest": D,
                    "payload_digest": D,
                },
                {
                    "controller_id": "33333333-3333-3333-3333-333333333333",
                    "receipt_id": "r1",
                    "state": "completed",
                    "sequence_number": 1,
                    "observed_at": now - timedelta(minutes=2),
                    "controller_command_digest": D,
                    "payload_digest": D,
                },
            ]
        values = [
            ("flow", 50.0, "lps"),
            ("pressure", 2.5, "bar"),
            ("runtime", 20.0, "minutes"),
            ("position", 0.0, "percent"),
            ("position", 100.0, "percent"),
        ]
        return [
            {
                "controller_id": "33333333-3333-3333-3333-333333333333",
                "observation_type": kind,
                "sequence_number": i + 1,
                "observed_at": now - timedelta(minutes=6 - i),
                "value": value,
                "unit": unit,
                "source_message_id": f"m{i}",
                "payload_digest": D,
            }
            for i, (kind, value, unit) in enumerate(values)
        ]

    async def fetchval(self, sql, *args):
        if "irrigation_efficiency_pct" in sql:
            return self.efficiency_pct
        if "INSERT INTO water_ledger" in sql:
            self.writes.append((sql, args))
            return 1
        self.reads.append((sql, args))
        return 20.0

    async def execute(self, sql, *args):
        self.writes.append((sql, args))
        return "OK"


@pytest.mark.asyncio
async def test_verified_run_reconciles_measured_water():
    conn = FakeConn()
    out = await mod.reconcile_irrigation_run(conn, run_id=RUN, now=datetime.now(UTC))
    assert out["status"] == "reconciled"
    assert out["reconciled"] is True
    assert out["applied_depth_mm"] == pytest.approx(1.2)
    assert out["depletion_after_mm"] == pytest.approx(18.8)
    # F2: the after-value is the applied-balance model, labelled as such; the old key is an alias.
    assert out["applied_balance_depletion_mm"] == pytest.approx(18.8)
    assert out["depletion_after_basis"] == "applied_balance_model"
    assert any("INSERT INTO water_ledger" in sql for sql, _ in conn.writes)


@pytest.mark.asyncio
async def test_missing_run_fails_closed():
    class Missing(FakeConn):
        async def fetchrow(self, sql, *args):
            if "as_applied_irrigation_runs" in sql:
                return None
            return await super().fetchrow(sql, *args)

    out = await mod.reconcile_irrigation_run(Missing(), run_id=RUN)
    assert out == {"status": "blocked", "reason": "AS_APPLIED_RUN_NOT_FOUND"}


@pytest.mark.asyncio
async def test_runtime_outside_receipt_window_writes_no_water_ledger_row():
    """W-WATER-02: 300 runtime-minutes cannot fit a 20-minute running->completed window."""

    class LongRuntime(FakeConn):
        async def fetchrow(self, sql, *args):
            row = await super().fetchrow(sql, *args)
            if row is not None and "as_applied_irrigation_runs" in sql:
                row = {**row, "planned_volume_m3": 900.0, "planned_depth_mm": 18.0}
            return row

        async def fetch(self, sql, *args):
            rows = await super().fetch(sql, *args)
            if "as_applied_irrigation_observations" in sql:
                rows = [
                    {**r, "value": 300.0} if r["observation_type"] == "runtime" else r for r in rows
                ]
            return rows

    conn = LongRuntime()
    out = await mod.reconcile_irrigation_run(conn, run_id=RUN, now=datetime.now(UTC))
    assert out["status"] == "blocked"
    assert out["reason"] == "AS_APPLIED_TRUTH_NOT_LEDGER_ELIGIBLE"
    assert "AS_APPLIED_RUNTIME_EXCEEDS_RECEIPT_WINDOW" in out["truth"]["blocking_reasons"]
    assert not any("INSERT INTO water_ledger" in sql for sql, _ in conn.writes)


@pytest.mark.asyncio
async def test_single_position_sample_writes_no_zero_depth_ledger_row():
    """W-WATER-02: an unknown applied depth was booked as 0.0 mm in the water ledger."""

    class OnePosition(FakeConn):
        async def fetch(self, sql, *args):
            rows = await super().fetch(sql, *args)
            if "as_applied_irrigation_observations" in sql:
                rows = rows[:-1]
            return rows

    conn = OnePosition()
    out = await mod.reconcile_irrigation_run(conn, run_id=RUN, now=datetime.now(UTC))
    assert out["status"] == "blocked"
    assert "POSITION_COVERAGE_UNMEASURED" in out["truth"]["blocking_reasons"]
    assert not any("INSERT INTO water_ledger" in sql for sql, _ in conn.writes)


# ── verified water enters the balance as infiltrated depth, on the worker's day ──


@pytest.mark.asyncio
async def test_gross_depth_enters_the_balance_times_the_field_efficiency():
    """Gross 1.2 mm at the field's 70 % efficiency is 0.84 mm infiltrated: Dr 20 → 19.16, not
    20 → 18.8 (the full gross depth subtracted as if it were net)."""
    conn = FakeConn(efficiency_pct=70.0)
    out = await mod.reconcile_irrigation_run(conn, run_id=RUN, now=datetime.now(UTC))
    assert out["status"] == "reconciled"
    assert out["depletion_after_mm"] == pytest.approx(19.16)
    assert out["applied_depth_mm"] == pytest.approx(1.2)  # the measured gross depth
    assert out["infiltrated_depth_mm"] == pytest.approx(0.84)
    # today: the worker recomputes the day; nothing was rebuilt here and nothing is stale
    assert out["balance_recomputed_by_worker"] is True
    assert (out["ledger_recomputed_dates"], out["ledger_chain_stale_from"]) == ([], None)
    upsert = [args for sql, args in conn.writes if "INSERT INTO water_ledger" in sql]
    assert len(upsert) == 1
    field_id, ledger_date, irrigation_mm, created_by, reporter = upsert[0]
    assert irrigation_mm == pytest.approx(0.84)
    # A reported irrigation on the worker's row: the worker keeps the day and adds its ETc.
    assert created_by == "water-balance-auto" and reporter.startswith("as_applied:")
    # "before" is the balance strictly before the ledger date, not the latest row of any date.
    before_sql, before_args = conn.reads[-1]
    assert "ledger_date < $2" in before_sql and before_args[1] == ledger_date


@pytest.mark.asyncio
async def test_without_a_persisted_efficiency_nothing_enters_the_balance():
    """Unbooked verified water is recorded 'persisted' (retryable), never 'reconciled'."""
    conn = FakeConn(efficiency_pct=None)
    out = await mod.reconcile_irrigation_run(conn, run_id=RUN, now=datetime.now(UTC))
    assert out["status"] == "persisted" and out["reconciled"] is False, out
    assert out["reason"] == "VERIFIED_WATER_NOT_BOOKED"
    assert out["depletion_after_mm"] is None
    assert out["ledger_booked"] is False
    assert out["applied_depth_mm"] == pytest.approx(1.2)
    assert any("application_efficiency_unknown" in n for n in out["ledger_limitations"])
    assert not any("INSERT INTO water_ledger" in sql for sql, _ in conn.writes)
    (stored,) = [a for sql, a in conn.writes if "INTO irrigation_water_ledger_reconc" in sql]
    assert stored[11] == "persisted", "the unbooked run was stored in a terminal status"


class StoredConn(FakeConn):
    """A run already stored in ``irrigation_water_ledger_reconciliations``."""

    def __init__(self, status, payload, efficiency_pct=70.0):
        super().__init__(efficiency_pct=efficiency_pct)
        self.status, self.payload = status, payload

    async def fetchrow(self, sql, *args):
        if "irrigation_water_ledger_reconciliations" in sql:
            return {"status": self.status, "payload": mod.json.dumps(self.payload)}
        return await super().fetchrow(sql, *args)

    async def fetchval(self, sql, *args):
        if "UPDATE irrigation_water_ledger_reconciliations" in sql:
            self.writes.append((sql, args))
            claimed = self.status == "persisted"
            self.status = "reconciled"
            return 1 if claimed else None
        return await super().fetchval(sql, *args)


async def _unbooked_payload():
    out = await mod.reconcile_irrigation_run(
        FakeConn(efficiency_pct=None), run_id=RUN, now=datetime.now(UTC)
    )
    return {k: v for k, v in out.items() if k != "truth"}


@pytest.mark.asyncio
async def test_a_replay_books_verified_water_that_was_not_booked():
    """The field's efficiency was set after the first reconcile. The replay returned the stored
    refusal for ever; now it books the water once and the run becomes 'reconciled'."""
    conn = StoredConn("persisted", await _unbooked_payload(), efficiency_pct=70.0)
    out = await mod.reconcile_irrigation_run(conn, run_id=RUN, now=datetime.now(UTC))
    assert out["status"] == "reconciled" and out["ledger_booked"] is True, out
    assert out["booking_retried"] is True and "reason" not in out
    assert out["infiltrated_depth_mm"] == pytest.approx(0.84)
    upserts = [a for sql, a in conn.writes if "INSERT INTO water_ledger" in sql]
    assert len(upserts) == 1 and upserts[0][2] == pytest.approx(0.84)
    final = [a for sql, a in conn.writes if "SET status=$2" in sql]
    assert final and final[-1][1] == "reconciled"
    # A second replay finds the row reconciled: nothing is booked again.
    again = await mod.reconcile_irrigation_run(conn, run_id=RUN, now=datetime.now(UTC))
    assert again["idempotent_replay"] is True
    assert len([1 for sql, _ in conn.writes if "INSERT INTO water_ledger" in sql]) == 1


@pytest.mark.asyncio
async def test_a_replay_that_still_cannot_book_stays_retryable():
    conn = StoredConn("persisted", await _unbooked_payload(), efficiency_pct=None)
    out = await mod.reconcile_irrigation_run(conn, run_id=RUN, now=datetime.now(UTC))
    assert out["status"] == "persisted" and out["ledger_booked"] is False, out
    assert not any("INSERT INTO water_ledger" in sql for sql, _ in conn.writes)
    final = [a for sql, a in conn.writes if "SET status=$2" in sql]
    assert final[-1][1] == "persisted", "a failed retry must leave the run retryable"


@pytest.mark.asyncio
async def test_a_replay_of_a_booked_run_is_a_no_op():
    payload = {"status": "reconciled", "ledger_booked": True, "observed_at": "2026-11-30T08:00"}
    conn = StoredConn("reconciled", payload, efficiency_pct=70.0)
    out = await mod.reconcile_irrigation_run(conn, run_id=RUN, now=datetime.now(UTC))
    assert out == {**payload, "idempotent_replay": True}
    assert [sql for sql, _ in conn.writes if "advisory" not in sql] == []


@pytest.mark.asyncio
async def test_the_closed_loop_does_not_complete_on_unbooked_water(monkeypatch):
    async def unbooked(conn, *, run_id, now=None):
        return {"status": "persisted", "reason": "VERIFIED_WATER_NOT_BOOKED"}

    class Fresh(FakeConn):
        async def fetchrow(self, sql, *args):
            if "irrigation_closed_loop_records" in sql:
                return None
            return await super().fetchrow(sql, *args)

    monkeypatch.setattr(mod, "reconcile_irrigation_run", unbooked)
    out = await mod.finalize_irrigation_closed_loop(
        Fresh(),
        run_id=RUN,
        measured_at=datetime.now(UTC),
        expected_depletion_after_mm=10.0,
        source_digests={"x": D},
        observed_depletion_after_mm=12.0,
    )
    assert out == {"status": "blocked", "reason": "VERIFIED_WATER_NOT_BOOKED"}


def test_ledger_date_is_the_ledger_zone_date(monkeypatch):
    monkeypatch.setenv("WATER_LEDGER_TIMEZONE", "Asia/Aden")
    late = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)  # 02:30 on 1 December in Aden
    assert mod.ledger_date_for(late).isoformat() == "2026-12-01"


@pytest.mark.parametrize("pct", [None, 0, -5, 120, float("nan"), True, "x"])
def test_unusable_efficiency_is_none(pct):
    assert mod.application_efficiency_fraction(pct) is None


# ── a verified booking on a past day: the rebuild plan ──


def _ledger_row(day, *, depletion, decision="auto:daily_balance", created_by="water-balance-auto"):
    return {
        "ledger_date": datetime(2026, 11, day).date(),
        "depletion_mm": depletion,
        "created_by": created_by,
        "rain_source": "reanalysis",
        "rain_mm": 0.0,
        "etc_mm": 5.0,
        "irrigation_mm": 10.0 if day == 27 else 0.0,
        "decision": decision,
        "taw_mm": 100.0,
        "raw_mm": 50.0,
    }


def test_the_booked_day_and_the_days_after_it_are_rebuilt():
    rows = [
        _ledger_row(26, depletion=30.0),
        _ledger_row(27, depletion=35.0, decision="auto:irrigation_unobserved"),
        _ledger_row(28, depletion=40.0),
    ]
    updates, stale, carries = mod.plan_verified_chain_recompute(rows, rows[1]["ledger_date"])
    assert [u["depletion_mm"] for u in updates] == [25.0, 30.0]
    # one verified run is not the day total: the unmeasured-run flag stays on the booked day
    assert updates[0]["decision"] == "auto:irrigation_unobserved"
    assert [u["expected_depletion_mm"] for u in updates] == [35.0, 40.0]
    assert (stale, carries) == (None, False)


def test_a_rebuilt_past_day_still_names_the_experts_activation():
    decision = "auto:irrigation_unobserved;depletion_fraction_expert:v-1"
    rows = [_ledger_row(26, depletion=30.0), _ledger_row(27, depletion=35.0, decision=decision)]
    updates, _, _ = mod.plan_verified_chain_recompute(rows, rows[1]["ledger_date"])
    assert [u["decision"] for u in updates] == [decision]


def test_a_persons_entry_ends_the_rebuild_and_a_gap_marks_the_chain_stale():
    booked = _ledger_row(27, depletion=35.0)
    person = _ledger_row(28, depletion=12.0, decision="manual", created_by="u-farmer")
    after_person = _ledger_row(29, depletion=17.0)
    updates, stale, _ = mod.plan_verified_chain_recompute(
        [_ledger_row(26, depletion=30.0), booked, person, after_person], booked["ledger_date"]
    )
    assert [u["ledger_date"].day for u in updates] == [27] and stale is None
    # a day after a gap started from an estimate: it is stale, not rebuilt
    gap = _ledger_row(29, depletion=50.0, decision="auto:missing_days_consumption_estimated")
    updates, stale, _ = mod.plan_verified_chain_recompute(
        [_ledger_row(26, depletion=30.0), booked, gap], booked["ledger_date"]
    )
    assert [u["ledger_date"].day for u in updates] == [27]
    assert stale == gap["ledger_date"]
    # the booked day was never computed, but a later day was: that later day is stale
    uncomputed = {**_ledger_row(27, depletion=None), "decision": None}
    updates, stale, carries = mod.plan_verified_chain_recompute(
        [_ledger_row(26, depletion=30.0), uncomputed, gap], uncomputed["ledger_date"]
    )
    assert (updates, stale, carries) == ([], gap["ledger_date"], False)
    # ... and with nothing computed after it the worker counts it as a skipped day's water
    assert mod.plan_verified_chain_recompute(
        [_ledger_row(26, depletion=30.0), uncomputed], uncomputed["ledger_date"]
    ) == ([], None, True)
