"""The real water-balance worker, end to end: a calibrated probe reading changes today's entry.

SM-05/07/08 on a migrated PostgreSQL, through ``run_water_ledger_once`` itself (the harness of
``test_water_ledger_et0_provenance_live_pg.py``: weather and ET0 owners stubbed, the decision
bridge off). The root zone is stubbed to a canonical one with measured FC/WP, because building a
canonical soil profile is another module's subject; everything else is the production path:

- yesterday's row booked 30 mm of irrigation;
- a sensor reading from yesterday evening, under an approved calibration, gives 57.0 mm;
- today's row starts from that measurement, names it, and names how the soil answered the water.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid

import pytest

from tests_v9.test_water_ledger_et0_provenance_live_pg import TZ, _today, _World

pytestmark = [pytest.mark.integration, pytest.mark.slow]

ZONE = {
    "taw_mm": 90.0,
    "raw_mm": 45.0,
    "root_depth_m": 0.6,
    "field_capacity": 0.30,
    "wilting_point": 0.15,
    "source": "canonical_root_zone",
    "root_zone_texture_fallback": False,
    "depletion_fraction": 0.5,
    "depletion_fraction_default": False,
}


def _calibration(status="approved"):
    return {
        "slope": 0.9,
        "intercept": -2.0,
        "unit": "vwc_pct",
        "rmse_vwc_pct": 1.7,
        "sample_count": 6,
        "reference_method": "gravimetric_105C",
        "source_ids": ["probe-7"],
        "depth_from_cm": 10,
        "depth_to_cm": 30,
        "valid_from": "2026-01-01T00:00:00+03:00",
        "valid_until": "2027-12-31T00:00:00+03:00",
        "approved_by": "agronomist-1",
        "status": status,
    }


async def _canonical_zone(conn, **_kw):
    return dict(ZONE)


def _run(monkeypatch, *, yesterday_depletion, status="approved"):
    async def go():
        from api import water_ledger_inputs

        monkeypatch.setattr(water_ledger_inputs, "ledger_root_zone", _canonical_zone)
        async with _World(monkeypatch, archive_rain=0.0) as w:
            today = _today()
            field = await w.field(elevation=2300.0, lat=15.35)
            await w.ledger(
                field,
                today - dt.timedelta(days=1),
                et0_mm=5.0,
                kc=1.0,
                etc_mm=5.0,
                rain_mm=0.0,
                irrigation_mm=30.0,
                depletion_mm=yesterday_depletion,
                deficit_mm=0.0,
                confidence=0.7,
                decision="auto:daily_balance",
                created_by="water-balance-auto",
                rain_source="observed",
                taw_mm=90.0,
                raw_mm=45.0,
            )
            evening = dt.datetime.combine(
                today - dt.timedelta(days=1),
                dt.time(18, 0),
                tzinfo=dt.timezone(dt.timedelta(hours=3)),
            )
            await w.admin.execute(
                "INSERT INTO soil_observations (observation_id, contract_version, tenant_id,"
                " field_id, property, value_json, unit, depth_from_cm, depth_to_cm, observed_at,"
                " received_at, source_type, source_id, quality_status, confidence,"
                " idempotency_key) VALUES ($1, 'soil-observation.v1', $2::uuid, $3,"
                " 'soil_moisture', '25.0'::jsonb, '%', 10, 30, $4, now(), 'sensor', 'probe-7',"
                " 'uncalibrated', 0.4, $1)",
                f"obs-{uuid.uuid4().hex[:12]}",
                w.tenant,
                field,
                evening,
            )
            await w.admin.execute(
                "INSERT INTO soil_regional_calibrations (calibration_id, tenant_id, field_id,"
                " governorate, product_type, status, payload) VALUES ($1, $2, $3, 'field',"
                " 'soil_moisture_sensor_linear', $4, $5::jsonb)",
                f"smc_{uuid.uuid4().hex[:12]}",
                w.tenant,
                field,
                status,
                json.dumps(_calibration(status)),
            )
            try:
                await w.workers.run_water_ledger_once(w.pool)
                return await w.row(field, today)
            finally:
                await w.admin.execute("DELETE FROM soil_observations WHERE field_id = $1", field)
                await w.admin.execute(
                    "DELETE FROM soil_regional_calibrations WHERE field_id = $1", field
                )

    return asyncio.run(go())


def test_an_approved_reading_starts_todays_balance_and_the_soil_answered_as_booked(monkeypatch):
    row = _run(monkeypatch, yesterday_depletion=40.0)  # 40 vs 57: within 2 sigma (20.4 mm)
    assert row is not None, "the worker wrote no entry"
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "prior_depletion_from_calibrated_sensor" in notes
    assert "irrigation_response_as_expected" in notes
    assert "calibrated_sensor_disagrees_with_balance" not in notes
    # today = 57.0 measured + today's ETc (no rain, no irrigation), above RAW 45 mm
    assert float(row["depletion_mm"]) > 57.0 and float(row["deficit_mm"]) > 0


def test_a_probe_far_drier_than_booked_is_flagged_for_a_field_check(monkeypatch):
    row = _run(monkeypatch, yesterday_depletion=10.0)  # 10 vs 57: the water did not arrive
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "calibrated_sensor_disagrees_with_balance" in notes
    assert "irrigation_response_less_than_booked" in notes


def test_a_draft_calibration_leaves_the_carried_balance_alone(monkeypatch):
    row = _run(monkeypatch, yesterday_depletion=10.0, status="draft")
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "prior_depletion_from_calibrated_sensor" not in notes
    assert not [n for n in notes if n.startswith("irrigation_response")]
    assert float(row["depletion_mm"]) < 45.0  # 10 mm carried + ETc, no measurement used


assert TZ == "Asia/Aden"
