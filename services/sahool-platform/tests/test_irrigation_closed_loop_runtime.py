from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from api import irrigation_closed_loop_runtime as mod

D = "a" * 64
RUN = "00000000-0000-0000-0000-000000000001"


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
    conn = FakeConn(efficiency_pct=None)
    out = await mod.reconcile_irrigation_run(conn, run_id=RUN, now=datetime.now(UTC))
    assert out["status"] == "reconciled"
    assert out["depletion_after_mm"] is None
    assert out["ledger_booked"] is False
    assert out["applied_depth_mm"] == pytest.approx(1.2)
    assert any("application_efficiency_unknown" in n for n in out["ledger_limitations"])
    assert not any("INSERT INTO water_ledger" in sql for sql, _ in conn.writes)
    assert any("irrigation_water_ledger_reconciliations" in sql for sql, _ in conn.writes)


def test_ledger_date_is_the_ledger_zone_date(monkeypatch):
    monkeypatch.setenv("WATER_LEDGER_TIMEZONE", "Asia/Aden")
    late = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)  # 02:30 on 1 December in Aden
    assert mod.ledger_date_for(late).isoformat() == "2026-12-01"


@pytest.mark.parametrize("pct", [None, 0, -5, 120, float("nan"), True, "x"])
def test_unusable_efficiency_is_none(pct):
    assert mod.application_efficiency_fraction(pct) is None
