"""DOK measurements cannot contradict their canonical irrigation and harvest owners."""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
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


_DIESEL = dict(
    evidence_id="aaaaaaaa-0000-0000-0000-000000000001",
    task_id="00000000-0000-0000-0000-000000000001",
    field_id="f1",
    season_id="s1",
    occurred_on="2026-07-01",
    kind="diesel",
    unit="L",
    quantity=4,
    factor_ref="bbbbbbbb-0000-0000-0000-000000000001",
    source="fixture",
    valid_from="2026-01-01",
    valid_through="2026-12-31",
    kg_co2e_per_unit=2.5,
)


def _pin_activities(monkeypatch, activities, registry=None):
    import hashlib

    record = registry or dict(
        tenant_id=_TENANT, farm_id="farm-a", revision="v1", readings={}, factors={}
    )
    raw = json.dumps([dict(record, activities=activities)])
    monkeypatch.setenv("SAHOOL_EXTENSION_PUMP_JSON", raw)
    monkeypatch.setenv("SAHOOL_EXTENSION_PUMP_SHA256", hashlib.sha256(raw.encode()).hexdigest())


@pytest.mark.unit
@pytest.mark.parametrize(
    "case", ["match", "wrong_scope", "expired", "forged_pin", "total", "grid", "factor"]
)
def test_owner_pump_registry(monkeypatch, case):
    import hashlib

    from api import farm_ledger_amounts as ledger

    def checked_pump(rows, farm, **kwargs):
        registry = ledger._pinned_registry(_TENANT, farm, required=True)
        return ledger._pump_evidence(rows, registry, **kwargs)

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
            checked_pump([row, row], "farm-a")
        with pytest.raises(ValueError, match="pump_outside_season"):
            checked_pump(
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
        key = ("f1", "s1")
        start = datetime.fromisoformat("2025-12-31T22:00:00+00:00")
        end = datetime.fromisoformat("2026-05-01T10:00:00+00:00")
        windows = {key: dict(timezone="Asia/Aden", sowing_date=start.date(), season_end=end.date())}
        for spans in (
            None,
            {key: (start + timedelta(days=1), end)},
            {key: (start, end - timedelta(days=1))},
        ):
            with pytest.raises(ValueError, match="pump_meter_window_mismatch"):
                checked_pump([row], "farm-a", windows=windows, meter_spans=spans)
        original = checked_pump([row], "farm-a", windows=windows, meter_spans={key: (start, end)})
        assert original["matched_readings"] == 1 and original["revision"] == "v1"
        assert len(original["sha256"]) == 64 and original["sha256"] != pin

        # R9 receipts bound the entire input. An unchanged, validated deployment
        # may replay that pin, but a different pin must never pass as current.
        def replay(previous):
            return checked_pump(
                [row],
                "farm-a",
                windows=windows,
                meter_spans={key: (start, end)},
                recorded_sha256=previous,
            )

        assert replay(pin) == dict(original, sha256=pin)
        assert replay(original["sha256"]) == original
        assert replay("0" * 64) == original
        for changed, same in [
            (json.loads(raw) + [dict(json.loads(raw)[0], farm_id="other")], True),
            (json.loads(raw.replace("pump-1", "pump-2")), False),
        ]:
            updated = json.dumps(changed)
            monkeypatch.setenv("SAHOOL_EXTENSION_PUMP_JSON", updated)
            monkeypatch.setenv(
                "SAHOOL_EXTENSION_PUMP_SHA256", hashlib.sha256(updated.encode()).hexdigest()
            )
            assert replay(pin)["sha256"] != pin
            assert (checked_pump([row], "farm-a") == original) is same
        from uuid import UUID

        task = UUID(_DIESEL["task_id"])
        fertilizer = dict(
            _DIESEL,
            evidence_id="aaaaaaaa-0000-0000-0000-000000000002",
            factor_ref="bbbbbbbb-0000-0000-0000-000000000002",
            kind="fertilizer",
            unit="kg_N",
            quantity=5,
            kg_co2e_per_unit=3,
        )
        record = json.loads(raw)[0]
        period = dict(sowing_date=date(2026, 1, 1), season_end=date(2026, 10, 1))

        def emissions(*activities):
            _pin_activities(monkeypatch, activities, record)
            registry = ledger._pinned_registry(_TENANT, "farm-a", required=True)
            pump = ledger._pump_evidence([row], registry)
            return ledger._task_emissions(registry, row, task, period, _NOW.date(), pump)

        assert emissions() is None
        for source, other in ((_DIESEL, fertilizer), (fertilizer, _DIESEL)):
            zero = emissions(dict(source, quantity=0))
            assert zero["matched_activities"] == 1
            assert zero[f"{source['kind']}_kg_co2e"] == zero["covered_total_kg_co2e"] == 0
            assert zero[f"{other['kind']}_kg_co2e"] is None
            with pytest.raises(ValueError, match="invalid_pump_registry"):
                emissions(dict(source, quantity=-1))
        partial = emissions(_DIESEL, fertilizer)
        assert partial["grid_kg_co2e"] is None
        assert partial["covered_total_kg_co2e"] == 25
        assert emissions(dict(_DIESEL, task_id=str(UUID(int=2)))) is None
        record["readings"]["power-a"]["task_id"] = str(task)
        grid_only = emissions()
        assert grid_only["covered_total_kg_co2e"] == 1 and grid_only["matched_activities"] == 0
        assert grid_only["diesel_kg_co2e"] is None and grid_only["fertilizer_kg_co2e"] is None
        complete = emissions(_DIESEL, fertilizer)
        assert complete["grid_kg_co2e"] == 1 and complete["diesel_kg_co2e"] == 10
        assert complete["fertilizer_kg_co2e"] == 15 and complete["covered_total_kg_co2e"] == 26
        assert complete["matched_activities"] == 2
        assert complete == emissions(fertilizer, _DIESEL)
        assert complete["sha256"] != emissions(dict(_DIESEL, quantity=5), fertilizer)["sha256"]
        for invalid in (
            [dict(_DIESEL, unit="kg_N")],
            [dict(_DIESEL, valid_through="2026-06-30")],
            [_DIESEL, dict(_DIESEL, evidence_id=_DIESEL["evidence_id"].upper())],
            [_DIESEL, dict(fertilizer, factor_ref=_DIESEL["factor_ref"])],
        ):
            with pytest.raises(ValueError, match="invalid_activity_evidence"):
                emissions(*invalid)
        for change in (
            dict(field_id="other"),
            dict(season_id="s2"),
            dict(occurred_on="2025-12-31", valid_from="2025-12-31"),
            dict(occurred_on="2026-09-16"),
        ):
            with pytest.raises(ValueError, match="activity_scope_mismatch"):
                emissions(dict(_DIESEL, **change))
        for value in (1e308, 1e-300):
            with pytest.raises(ValueError, match="invalid_emissions_total"):
                emissions(dict(_DIESEL, quantity=value, kg_co2e_per_unit=value))
        # Even a valid pin must not select an ambiguous or malformed registry.
        for payload, reason in (
            (
                raw.replace('"revision":', '"revision": "shadow", "revision":'),
                "invalid_pump_registry",
            ),
            (json.dumps(json.loads(raw) * 2), "unique_pump_registry_required"),
            ("[]", "unique_pump_registry_required"),
        ):
            monkeypatch.setenv("SAHOOL_EXTENSION_PUMP_JSON", payload)
            monkeypatch.setenv(
                "SAHOOL_EXTENSION_PUMP_SHA256", hashlib.sha256(payload.encode()).hexdigest()
            )
            with pytest.raises(ValueError, match=f"^{reason}$"):
                checked_pump([row], "farm-a")
    else:
        with pytest.raises(ValueError, match="pump_|grid_factor"):
            checked_pump([row], "farm-a")


@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get("DOK_TEST_DSN"), reason="DOK_TEST_DSN not set")
async def test_owner_task_bookings_scope_currencies_and_reversals(monkeypatch):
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
        # Only the trial window bounds task postings. Include the sowing day
        # itself, and exclude an otherwise valid booking one day earlier.
        windows = [{"timezone": "Asia/Aden", "sowing_date": date(2026, 6, 1)} for _ in range(4)]
        windows[2]["sowing_date"] = date(2026, 7, 1)
        await conn.execute(
            """INSERT INTO farm_ledger_entries(
                tenant_id,entry_id,task_id,field_id,farm_id,season_id,entry_type,amount,currency,occurred_on)
               VALUES ($1,'early',$2,'f1','farm-a','s1','expense',40,'USD','2026-06-30')""",
            _TENANT,
            task,
        )
        result = await owner_economics(conn, study, "farm-a", task, _NOW, windows=windows)
        usd, yer = result["task_bookings"]
        assert usd["currency"] == "USD" and usd["booked_margin"] == "75.00"
        assert yer["cost"] == "30.00" and yer["booked_margin"] is None
        assert usd["booked_return_on_cost_pct"] == "300.0000"
        assert yer["booked_return_on_cost_pct"] is None
        assert not result["causal_attribution"]
        # UTC 23:00 is already the next farm day. A subsequent reversal cannot
        # retroactively cancel a cost at the observation cutoff.
        await conn.execute("""UPDATE farm_ledger_entries SET occurred_on='2026-09-16' WHERE entry_id='sale';
            UPDATE farm_ledger_entries SET occurred_on='2026-09-17' WHERE entry_id='undo'""")
        revised = await owner_economics(conn, study, "farm-a", task, _NOW, windows=windows)
        assert revised["task_bookings"][0]["booked_margin"] == "65.00"
        assert revised["task_bookings"][0]["booked_return_on_cost_pct"] == "185.7143"
        with pytest.raises(ValueError, match="owner_evidence_required"):
            await owner_economics(conn, study, "farm-b", task, _NOW, windows=windows)
        # Pinned nitrogen or fuel evidence can stand alone with no posted amount.
        await conn.execute("DELETE FROM farm_ledger_entries")
        windows[2]["season_end"] = date(2026, 10, 1)
        _pin_activities(monkeypatch, [_DIESEL])
        observed = await owner_economics(conn, study, "farm-a", task, _NOW, windows=windows)
        assert not observed["task_bookings"] and observed["pump_registry"] is None
        assert observed["emissions"]["covered_total_kg_co2e"] == 10
        assert observed["emissions"]["fertilizer_kg_co2e"] is None
        assert observed["emissions"]["grid_kg_co2e"] is None
        with pytest.raises(ValueError, match="owner_evidence_required"):
            await owner_economics(conn, study, "farm-b", task, _NOW, windows=windows)
    finally:
        await conn.close()
