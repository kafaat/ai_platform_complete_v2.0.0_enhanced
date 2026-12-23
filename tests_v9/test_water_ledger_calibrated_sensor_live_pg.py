"""The real water-balance worker, end to end: a calibrated probe reading changes today's entry.

SM-05/07/08 on a migrated PostgreSQL, through ``run_water_ledger_once`` itself (the harness of
``test_water_ledger_et0_provenance_live_pg.py``: weather and ET0 owners stubbed, the decision
bridge off). The root zone is stubbed to a canonical one with measured FC/WP, because building a
canonical soil profile is another module's subject; everything else is the production path:

- yesterday's row booked 30 mm of irrigation, from a run that stopped at 08:00;
- a sensor reading from yesterday evening, under an approved calibration, gives 57.0 mm;
- today's row starts from that measurement, names it, and names how the soil answered the water.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import uuid

import pytest

# Switch read before any import (test_certification_switch_precedes_importorskip): the harness
# module below skips itself when asyncpg or the database is missing; on the certifying CI step
# that must fail instead.
_CERTIFICATION_REQUIRED = os.getenv("SOIL_CALIBRATION_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg  # noqa: F401 - imported for the switch's sake; the harness uses it
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    pytest.importorskip("asyncpg")

from tests_v9.test_water_ledger_et0_provenance_live_pg import _WHY, TZ, _today, _World  # noqa: E402

if _WHY and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        f"SOIL_CALIBRATION_CERTIFICATION_REQUIRED=1 but the live database is unusable: {_WHY}"
    )

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    # The harness module's skip does not carry over to its importers: declare it here.
    pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"),
]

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


def _run(
    monkeypatch,
    *,
    yesterday_depletion,
    status="approved",
    reading_at=dt.time(18, 0),
    run=(dt.time(6, 0), dt.time(8, 0)),
    prior_age_days=1,
    calibration=None,
):
    async def go():
        from api import water_ledger_inputs

        monkeypatch.setattr(water_ledger_inputs, "ledger_root_zone", _canonical_zone)
        async with _World(monkeypatch, archive_rain=0.0) as w:
            today = _today()
            field = await w.field(elevation=2300.0, lat=15.35)
            yesterday = today - dt.timedelta(days=1)
            local = dt.timezone(dt.timedelta(hours=3))
            await w.ledger(
                field,
                today - dt.timedelta(days=prior_age_days),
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
            if run is not None:
                await w.admin.execute(
                    "INSERT INTO irrigation_runs (tenant_id, field_id, started_at, stopped_at,"
                    " volume_mm, status) VALUES ($1::uuid, $2, $3, $4, 30, 'completed')",
                    w.tenant,
                    field,
                    dt.datetime.combine(
                        yesterday - dt.timedelta(days=prior_age_days - 1), run[0], tzinfo=local
                    ),
                    dt.datetime.combine(
                        yesterday - dt.timedelta(days=prior_age_days - 1), run[1], tzinfo=local
                    ),
                )
            evening = dt.datetime.combine(yesterday, reading_at, tzinfo=local)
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
                json.dumps({**_calibration(status), **(calibration or {})}),
            )
            try:
                await w.workers.run_water_ledger_once(w.pool)
                return await w.row(field, today)
            finally:
                await w.admin.execute("DELETE FROM soil_observations WHERE field_id = $1", field)
                await w.admin.execute("DELETE FROM irrigation_runs WHERE field_id = $1", field)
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


def test_the_flag_does_not_move_the_balance_the_probe_sets_it(monkeypatch):
    """Agreeing or not, today starts from the probe's 57.0 mm: the flag is a note only."""
    agree = _run(monkeypatch, yesterday_depletion=40.0)
    disagree = _run(monkeypatch, yesterday_depletion=10.0)
    assert "calibrated_sensor_disagrees_with_balance" in disagree["decision"]
    assert "calibrated_sensor_disagrees_with_balance" not in agree["decision"]
    assert float(agree["depletion_mm"]) == float(disagree["depletion_mm"])
    assert float(agree["deficit_mm"]) == float(disagree["deficit_mm"])


def test_a_reading_before_yesterdays_irrigation_does_not_erase_the_booked_water(monkeypatch):
    """F2: a morning reading taken before the 07:00-09:00 run is not the end of the day."""
    row = _run(
        monkeypatch,
        yesterday_depletion=10.0,
        reading_at=dt.time(6, 0),
        run=(dt.time(7, 0), dt.time(9, 0)),
    )
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "prior_depletion_from_calibrated_sensor" not in notes
    assert float(row["depletion_mm"]) < 45.0  # 10 mm carried + ETc: the water still counts


def test_an_older_balance_is_not_compared_with_yesterdays_probe(monkeypatch):
    """F7: three days of unbooked use lie between a balance from day -3 and the probe."""
    row = _run(monkeypatch, yesterday_depletion=10.0, prior_age_days=3, run=None)
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "prior_depletion_from_calibrated_sensor" in notes
    assert "calibrated_sensor_disagrees_with_balance" not in notes
    assert not [n for n in notes if n.startswith("irrigation_response")]


@pytest.mark.parametrize(
    "calibration",
    [
        {"valid_until": "2026-01-02T00:00:00+03:00"},  # expired before the reading
        {"depth_from_cm": 30, "depth_to_cm": 60},  # another depth
        {"source_ids": ["probe-9"]},  # another probe
    ],
)
def test_a_calibration_out_of_scope_leaves_the_chain_through_the_worker(monkeypatch, calibration):
    row = _run(monkeypatch, yesterday_depletion=10.0, calibration=calibration)
    notes = row["decision"].removeprefix("auto:").split(";")
    assert "prior_depletion_from_calibrated_sensor" not in notes
    assert float(row["depletion_mm"]) < 45.0


assert TZ == "Asia/Aden"
