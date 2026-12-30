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
