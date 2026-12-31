"""DOK measurements cannot contradict their canonical irrigation and harvest owners."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from api import harvest_models
from api import task_irrigation_observations as source
from core.canonical_schemas import UserRole, UserSchema
from core.impact_measurement import ImpactObservation
from test_extension_observations import _FLOW, _NOW, _PARSE, _TENANT, _meter_rows


@pytest.mark.unit
@pytest.mark.parametrize(
    ("which", "offset", "expected"),
    [
        ("start_reading", 1, False),
        ("end_reading", -1, False),
        ("start_reading", -11, False),
        ("end_reading", 11, False),
        ("start_reading", -10, True),
        ("end_reading", 10, True),
        ("start_reading", 0, True),
        ("end_reading", "no-offset", False),
        ("start_reading", "malformed", False),
    ],
)
async def test_meter_bracket_must_cover_the_canonical_execution(
    monkeypatch, which, offset, expected
):
    run, truth = _meter_rows(_TENANT, "f1", "s1", _NOW)
    reading = truth["snapshot"]["measurement"]["meter"][which]
    at = datetime.fromisoformat(reading["at"])
    reading["at"] = (
        (at + timedelta(minutes=offset)).isoformat()
        if isinstance(offset, int)
        else at.replace(tzinfo=None).isoformat()
        if offset == "no-offset"
        else "not a timestamp"
    )
    # Model a source snapshot whose digest has already passed the recorded-run check.
    monkeypatch.setattr(source, "_as_recorded", lambda *_: True)
    conn = AsyncMock()
    conn.fetchrow.return_value = dict(
        run_row=json.dumps(run), truth_row=json.dumps(truth), applied_volume_m3=92
    )
    if expected:
        result = await source._meter(conn, _PARSE(_FLOW), _TENANT, "f1", "s1", _NOW)
        assert result["metered_m3"] == 92
    else:
        with pytest.raises(ValueError, match="inconsistent_meter_evidence"):
            await source._meter(conn, _PARSE(_FLOW), _TENANT, "f1", "s1", _NOW)


def _row(*, quantity=2000.0, area=2.0):
    return ImpactObservation(
        tenant_id=_TENANT,
        field_id="f1",
        season_id="s1",
        crop_id="wheat",
        soil_class="loam",
        irrigation_method="drip",
        observed_at=_NOW,
        area_ha=area,
        evidence_id="reported-1",
        yield_kg=quantity,
        revenue=100.0,
        total_cost=50.0,
        currency="USD",
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("quantity", "area", "owner", "conflicting"),
    [
        (2000.0, 2.0, {"quantity_kg": 2000.0, "field_area_ha": 2.0}, False),
        (2001.0, 2.0, {"quantity_kg": 2000.0, "field_area_ha": 2.0}, True),
        (2000.0, 1.0, {"quantity_kg": 2000.0, "field_area_ha": 2.0}, True),
        (1234.0, 2.0, None, False),
        (None, 2.0, None, False),
    ],
)
async def test_yield_report_must_not_contradict_owner(
    monkeypatch, quantity, area, owner, conflicting
):
    read = AsyncMock(return_value=owner)
    monkeypatch.setattr(harvest_models, "read_sealed_season_harvest", read)
    conn = AsyncMock()
    user = UserSchema("owner", _TENANT, UserRole.OWNER, "owner")
    row = _row(quantity=quantity, area=area)
    if conflicting:
        with pytest.raises(ValueError, match="reported_yield_conflicts_with_harvest"):
            await source.validate_yield_reports(conn, user, (row,))
    else:
        assert await source.validate_yield_reports(conn, user, (row,)) is None
    if quantity is None:
        read.assert_not_awaited()
    else:
        read.assert_awaited_once_with(conn, user, "f1", "s1")


@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get("DOK_TEST_DSN"), reason="DOK_TEST_DSN not set")
async def test_yield_report_reads_sealed_owner_and_preserves_unsealed_reports():
    import asyncpg

    conn = await asyncpg.connect(os.environ["DOK_TEST_DSN"])
    try:
        await conn.execute("""
            CREATE TEMP TABLE fields(tenant_id uuid, field_id text, farm_id text);
            CREATE TEMP TABLE seasons(
                tenant_id uuid, field_id text, season_id text, harvest_digest text,
                harvested_area_ha numeric, harvest_field_area_ha numeric, actual_yield_kg_ha numeric,
                harvest_farm_id text, harvest_reconciled_at timestamptz,
                harvest_snapshot_at timestamptz, harvest_reconciled_by text
            );
            CREATE TEMP TABLE harvest_lots(tenant_id uuid, field_id text, season_id text, quantity_kg numeric);
            """)
        await conn.execute("INSERT INTO fields VALUES($1::uuid,'f1','farm1')", _TENANT)
        await conn.execute(
            """INSERT INTO seasons VALUES($1::uuid,'f1','s1',repeat('a',64),
                1,2,2000,'farm1',now(),now(),'reviewer')""",
            _TENANT,
        )
        await conn.execute(
            "INSERT INTO harvest_lots VALUES($1::uuid,'f1','s1',1200),($1::uuid,'f1','s1',800)",
            _TENANT,
        )
        # Another tenant's data cannot alter the owner projection.
        await conn.execute(
            "INSERT INTO harvest_lots VALUES($1::uuid,'f1','s1',999)",
            "00000000-0000-0000-0000-0000000000b2",
        )
        user = UserSchema("owner", _TENANT, UserRole.OWNER, "owner")
        partial = _row()
        owner = await harvest_models.read_sealed_season_harvest(conn, user, "f1", "s1")
        assert owner["harvested_area_ha"] == 1.0 and owner["field_area_ha"] == 2.0
        assert owner["actual_yield_t_ha"] == 2.0
        # DOK reports mass per full field, not yield per harvested hectare.
        assert await source.validate_yield_reports(conn, user, (partial,)) is None
        assert partial.yield_kg / partial.area_ha == 1000.0
        with pytest.raises(ValueError, match="reported_yield_conflicts_with_harvest"):
            await source.validate_yield_reports(conn, user, (_row(area=1.0),))
        with pytest.raises(ValueError, match="reported_yield_conflicts_with_harvest"):
            await source.validate_yield_reports(conn, user, (_row(quantity=2001.0),))
        await conn.execute("UPDATE seasons SET harvest_digest=NULL")
        await source.validate_yield_reports(conn, user, (_row(quantity=2001.0),))
    finally:
        await conn.close()


@pytest.mark.unit
@pytest.mark.parametrize(
    "case", ["match", "wrong_scope", "expired", "forged_pin", "total", "grid", "factor"]
)
def test_owner_pump_registry(monkeypatch, case):
    import hashlib

    from api.farm_ledger_amounts import _pump_evidence

    row = _row().model_copy(
        update={
            "meter_ref": "meter-a",
            "metered_m3": 90,
            "energy_ref": "power-a",
            "energy_kwh": 20,
            "grid_pumping_kwh": 2,
            "factor_ref": "grid-a",
            "grid_kg_co2e_per_kwh": 0.5,
        }
    )
    raw = json.dumps(
        [
            {
                "tenant_id": _TENANT,
                "farm_id": "farm-a",
                "revision": "v1",
                "readings": {
                    "power-a": {
                        "field_id": "f2" if case == "wrong_scope" else "f1",
                        "season_id": "s1",
                        "meter_ref": "meter-a",
                        "device_ref": "pump-1",
                        "starts_on": "2026-01-01",
                        "ends_on": "2026-05-01",
                        "start_kwh": 100,
                        "end_kwh": 121 if case == "total" else 120,
                        "grid_start_kwh": 50,
                        "grid_end_kwh": 53 if case == "grid" else 52,
                        "factor_ref": "grid-a",
                    }
                },
                "factors": {
                    "grid-a": {
                        "source": "test-utility",
                        "valid_from": "2026-01-01",
                        "valid_through": "2026-04-30" if case == "expired" else "2026-05-01",
                        "kg_co2e_per_kwh": 0.6 if case == "factor" else 0.5,
                    }
                },
            }
        ]
    )
    pin = hashlib.sha256(raw.encode()).hexdigest()
    monkeypatch.setenv("SAHOOL_EXTENSION_PUMP_JSON", raw)
    monkeypatch.setenv("SAHOOL_EXTENSION_PUMP_SHA256", "x" if case == "forged_pin" else pin)
    if case == "match":
        with pytest.raises(ValueError, match="pump_register_mismatch"):
            _pump_evidence([row, row], "farm-a")
        with pytest.raises(ValueError, match="pump_outside_season"):
            _pump_evidence(
                [row],
                "farm-a",
                windows={
                    ("f1", "s1"): {
                        "timezone": "Asia/Aden",
                        "sowing_date": _NOW.date(),
                        "season_end": _NOW.date(),
                    }
                },
            )
        assert _pump_evidence([row], "farm-a") == {
            "revision": "v1",
            "sha256": pin,
            "matched_readings": 1,
        }
    else:
        with pytest.raises(ValueError, match="pump_|grid_factor"):
            _pump_evidence([row], "farm-a")


@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get("DOK_TEST_DSN"), reason="DOK_TEST_DSN not set")
async def test_owner_task_bookings_scope_currencies_and_reversals():
    import asyncpg
    from api.farm_ledger_amounts import owner_economics
    from core.impact_measurement import ImpactStudy

    study = ImpactStudy(current=_row(), baseline=_row(), control=_row(), control_baseline=_row())
    task = "00000000-0000-0000-0000-000000000001"
    conn = await asyncpg.connect(os.environ["DOK_TEST_DSN"])
    try:
        await conn.execute("""
            CREATE TEMP TABLE farm_ledger_entries(
                tenant_id uuid, entry_id text, request_digest text, task_id uuid,
                field_id text, farm_id text, season_id text, entry_type text,
                amount numeric(18,2), currency text, occurred_on date DEFAULT '2026-07-01',
                sync_status text DEFAULT 'synced', reverses_entry_id text, settles_entry_id text
            );
            CREATE TEMP TABLE task_expense_links(
                tenant_id uuid, entry_id text, field_id text, task_id uuid
            );
        """)
        await conn.executemany(
            """INSERT INTO farm_ledger_entries(
                    tenant_id,entry_id,task_id,field_id,farm_id,season_id,entry_type,amount,currency,reverses_entry_id)
               VALUES ($1,$2,$3,$4,'farm-a','s1',$5,$6,$7,$8)""",
            [
                (_TENANT, "sale", task, "f1", "income", 100, "USD", None),
                (_TENANT, "cost", None, None, "expense", 25, "USD", None),
                (_TENANT, "other", task, "f2", "expense", 80, "USD", None),
                (_TENANT, "payment", task, "f1", "payment", 25, "USD", None),
                (_TENANT, "foreign", task, "f1", "expense", 30, "YER", None),
                (_TENANT, "void", task, "f1", "expense", 10, "USD", None),
                (_TENANT, "undo", task, "f1", "expense", 10, "USD", "void"),
            ],
        )
        await conn.execute(
            "INSERT INTO task_expense_links VALUES($1,'cost','f1',$2)", _TENANT, task
        )
        result = await owner_economics(
            conn, study, "farm-a", task, _NOW, windows=[{"timezone": "Asia/Aden"}] * 4
        )
        usd, yer = result["task_bookings"]
        assert usd["currency"] == "USD" and usd["booked_margin"] == "75.00"
        assert yer["cost"] == "30.00" and yer["booked_margin"] is None
        assert not result["causal_attribution"]
        # UTC 23:00 is already the next farm day. A subsequent reversal cannot
        # retroactively cancel a cost at the observation cutoff.
        await conn.execute("""UPDATE farm_ledger_entries SET occurred_on='2026-09-16' WHERE entry_id='sale';
            UPDATE farm_ledger_entries SET occurred_on='2026-09-17' WHERE entry_id='undo'""")
        revised = await owner_economics(
            conn, study, "farm-a", task, _NOW, windows=[{"timezone": "Asia/Aden"}] * 4
        )
        assert revised["task_bookings"][0]["booked_margin"] == "65.00"
        with pytest.raises(ValueError, match="owner_evidence_required"):
            await owner_economics(
                conn, study, "farm-b", task, _NOW, windows=[{"timezone": "Asia/Aden"}] * 4
            )
    finally:
        await conn.close()
