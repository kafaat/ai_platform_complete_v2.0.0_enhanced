"""Calibrated soil moisture reaches the water balance on a migrated PostgreSQL (SM-05, live).

The worker's read (``calibrated_sensor_prior``) runs here as the restricted NOBYPASSRLS role
against real ``soil_observations`` (v155) and ``soil_regional_calibrations`` (v165) rows: the
reading of the local day before the ledger date under an approved calibration gives the prior
depletion; another tenant's calibration, a draft one and a reading from the ledger day itself
give nothing.

Run: ``TEST_DATABASE_ADMIN_URL=… TEST_DATABASE_URL=… pytest -m integration``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

# Switch read before any import (test_certification_switch_precedes_importorskip): on the
# certifying CI step a missing asyncpg or database fails the run, not a green skip.
_CERTIFICATION_REQUIRED = os.getenv("SOIL_CALIBRATION_CERTIFICATION_REQUIRED") == "1"
try:
    import asyncpg
except ImportError:
    if _CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
ADMIN = os.getenv("TEST_DATABASE_ADMIN_URL") or ""
APP = os.getenv("TEST_DATABASE_URL") or ""
if not (ADMIN and APP) and _CERTIFICATION_REQUIRED:
    raise RuntimeError(
        "SOIL_CALIBRATION_CERTIFICATION_REQUIRED=1 but TEST_DATABASE_ADMIN_URL or"
        " TEST_DATABASE_URL is not set"
    )
pytestmark.append(
    pytest.mark.skipif(not (ADMIN and APP), reason="declared skip (not a pass): no database")
)
TZ = "Asia/Aden"
LEDGER_DAY = date(2026, 12, 21)
ZONE = {"field_capacity": 0.30, "wilting_point": 0.15, "taw_mm": 90.0, "raw_mm": 45.0}


def _module():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    from api import water_ledger_inputs

    return water_ledger_inputs


def _payload(**over):
    payload = {
        "slope": 0.9,
        "intercept": -2.0,
        "unit": "vwc_pct",
        "rmse_vwc_pct": 1.7,
        "sample_count": 6,
        "reference_method": "gravimetric_105C",
        "source_ids": ["probe-7"],
        "depth_from_cm": 10,
        "depth_to_cm": 30,
        "valid_from": "2026-12-01T00:00:00+03:00",
        "valid_until": "2027-03-01T00:00:00+03:00",
        "approved_by": "agronomist-1",
    }
    payload.update(over)
    return payload


async def _reading(
    admin, tenant, field, *, observed_at, value=25.0, unit="%", quality="uncalibrated"
):
    observation_id = f"obs-{uuid.uuid4().hex[:12]}"
    await admin.execute(
        "INSERT INTO soil_observations (observation_id, contract_version, tenant_id, field_id,"
        " property, value_json, unit, depth_from_cm, depth_to_cm, observed_at, received_at,"
        " source_type, source_id, quality_status, confidence, idempotency_key)"
        " VALUES ($1, 'soil-observation.v1', $2::uuid, $3, 'soil_moisture', $4::jsonb, $6,"
        " 10, 30, $5::timestamptz, now(), 'sensor', 'probe-7', $7, 0.4, $1)",
        observation_id,
        tenant,
        field,
        json.dumps(value),
        datetime.fromisoformat(observed_at),
        unit,
        quality,
    )
    return observation_id


async def _seed(
    admin,
    tenant,
    field,
    *,
    observed_at,
    value=25.0,
    status="approved",
    cal_tenant=None,
    unit="%",
    quality="uncalibrated",
    superseded_by=None,
    runs=(),
    booked=None,
    payload=None,
):
    observation_id = await _reading(
        admin, tenant, field, observed_at=observed_at, value=value, unit=unit, quality=quality
    )
    if superseded_by is not None:
        replacement = await _reading(
            admin, tenant, field, observed_at=superseded_by, value=value, quality="rejected"
        )
        await admin.execute(
            "INSERT INTO soil_observation_supersessions (tenant_id, superseded_observation_id,"
            " replacement_observation_id, reason) VALUES ($1::uuid, $2, $3, 'correction')",
            tenant,
            observation_id,
            replacement,
        )
    for started, stopped in runs:
        await admin.execute(
            "INSERT INTO irrigation_runs (tenant_id, field_id, started_at, stopped_at, volume_mm,"
            " status) VALUES ($1::uuid, $2, $3::timestamptz, $4::timestamptz, 30, $5)",
            tenant,
            field,
            datetime.fromisoformat(started),
            datetime.fromisoformat(stopped) if stopped else None,
            "completed" if stopped else "running",
        )
    if booked is not None:
        mm, reported_by = booked
        await admin.execute(
            "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, irrigation_mm,"
            " irrigation_reported_by, depletion_mm, created_by)"
            " VALUES ($1::uuid, $2, $3, $4, $5, 40, 'water-balance-auto')",
            tenant,
            field,
            LEDGER_DAY - timedelta(days=1),
            mm,
            reported_by,
        )
    await admin.execute(
        "INSERT INTO soil_regional_calibrations (calibration_id, tenant_id, field_id, governorate,"
        " product_type, status, payload) VALUES ($1, $2, $3, 'sanaa', $4, $5, $6::jsonb)",
        f"cal-{uuid.uuid4().hex[:12]}",
        cal_tenant or tenant,
        field,
        _module().PRODUCT_TYPE,
        status,
        json.dumps(_payload(**(payload or {}))),
    )


async def _prior(tenant, field, dsn=None):
    app = await asyncpg.connect(dsn or APP)
    try:
        async with app.transaction():
            await app.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            return await _module().calibrated_sensor_prior(
                app,
                tenant_id=tenant,
                field_id=field,
                ledger_date=LEDGER_DAY,
                ledger_tz=TZ,
                zone=ZONE,
            )
    finally:
        await app.close()


def _case(**seed):
    async def run():
        tenant, field = str(uuid.uuid4()), f"f-{uuid.uuid4().hex[:10]}"
        admin = await asyncpg.connect(ADMIN)
        try:
            await _seed(admin, tenant, field, **seed)
        finally:
            await admin.close()
        return await _prior(tenant, field)

    return asyncio.run(run())


def test_yesterdays_reading_under_an_approved_calibration_is_the_prior_depletion():
    dr, trace = _case(observed_at="2026-12-20T18:00:00+03:00")
    assert dr == 57.0 and trace["used"] and trace["raw_vwc_pct"] == 25.0
    assert trace["corrected_vwc_pct"] == 20.5 and trace["uncertainty_mm"] == 10.2


def test_a_draft_calibration_gives_nothing():
    dr, trace = _case(observed_at="2026-12-20T18:00:00+03:00", status="draft")
    assert dr is None and trace["reason"] == "calibration_not_approved"


def test_another_tenants_calibration_is_invisible():
    dr, trace = _case(observed_at="2026-12-20T18:00:00+03:00", cal_tenant=str(uuid.uuid4()))
    assert dr is None and trace["reason"] == "no_calibration"


def test_a_reading_from_the_ledger_day_itself_is_not_yesterdays_state():
    dr, trace = _case(observed_at="2026-12-21T06:00:00+03:00")
    assert dr is None and trace["reason"] == "no_sensor_reading"


EVENING = "2026-12-20T18:00:00+03:00"


# F1 — the reading is eligible by the repo's soil-moisture policy, and in the probe's own unit.
@pytest.mark.parametrize("quality", ["rejected", "suspect"])
def test_a_rejected_or_suspect_reading_does_not_anchor(quality):
    dr, trace = _case(observed_at=EVENING, quality=quality)
    assert dr is None and trace["reason"] == "no_sensor_reading"


def test_an_accepted_reading_anchors():
    dr, trace = _case(observed_at=EVENING, quality="accepted")
    assert dr == 57.0 and trace["used"]


def test_a_superseded_reading_does_not_anchor():
    # The correction itself is rejected, so nothing of the day is eligible.
    dr, trace = _case(observed_at=EVENING, superseded_by="2026-12-20T19:00:00+03:00")
    assert dr is None and trace["reason"] == "no_sensor_reading"


@pytest.mark.parametrize("unit,value", [("m3/m3", 0.25), ("vwc_pct", 25.0), ("available_pct", 60)])
def test_a_reading_in_another_unit_than_the_probe_index_does_not_anchor(unit, value):
    dr, trace = _case(observed_at=EVENING, unit=unit, value=value)
    assert dr is None and trace["reason"] == "no_sensor_reading"


@pytest.mark.parametrize("observed_at", ["2026-12-19T18:00:00+03:00", "2026-12-10T18:00:00+03:00"])
def test_an_older_reading_within_the_calibrations_validity_does_not_anchor(observed_at):
    # Inside the calibration's window, so only the read's own day bound keeps it out.
    dr, trace = _case(observed_at=observed_at)
    assert dr is None and trace["reason"] == "no_sensor_reading"


# F2 — the anchor follows yesterday's last irrigation, or does not happen.
def test_a_reading_after_the_irrigation_stopped_anchors():
    dr, trace = _case(
        observed_at=EVENING,
        runs=[("2026-12-20T06:00:00+03:00", "2026-12-20T08:00:00+03:00")],
        booked=(30.0, None),
    )
    assert dr == 57.0 and trace["used"]


def test_a_reading_before_the_irrigation_does_not_anchor():
    dr, trace = _case(
        observed_at="2026-12-20T06:00:00+03:00",
        runs=[("2026-12-20T07:00:00+03:00", "2026-12-20T09:00:00+03:00")],
        booked=(30.0, None),
    )
    assert dr is None and trace["reason"] == "no_sensor_reading"


def test_a_run_without_a_stop_time_blocks_the_anchor():
    dr, trace = _case(
        observed_at=EVENING,
        runs=[("2026-12-20T07:00:00+03:00", None)],
        booked=(30.0, None),
    )
    assert dr is None and trace["reason"] == "irrigation_end_unknown"


def test_a_run_open_since_the_day_before_blocks_the_anchor():
    """N2: a run started the day before yesterday and never stopped was still running."""
    dr, trace = _case(observed_at=EVENING, runs=[("2026-12-19T22:00:00+03:00", None)])
    assert dr is None and trace["reason"] == "irrigation_end_unknown"


def test_a_reading_exactly_at_the_stop_time_does_not_anchor():
    """The reading must come after the water stopped, not at the same instant."""
    dr, trace = _case(
        observed_at=EVENING,
        runs=[("2026-12-20T16:00:00+03:00", EVENING)],
        booked=(30.0, None),
    )
    assert dr is None and trace["reason"] == "no_sensor_reading"


def test_a_run_stopped_before_yesterday_does_not_hold_the_anchor():
    """Water that stopped the day before yesterday is not yesterday's: the reading anchors."""
    dr, trace = _case(
        observed_at=EVENING,
        runs=[("2026-12-19T06:00:00+03:00", "2026-12-19T08:00:00+03:00")],
    )
    assert dr == 57.0 and trace["used"]


@pytest.mark.parametrize("reported_by", ["farmer-1", None])
def test_water_of_unknown_time_blocks_the_anchor(reported_by):
    # Reported by a person, or booked with no run behind it.
    dr, trace = _case(observed_at=EVENING, booked=(30.0, reported_by))
    assert dr is None and trace["reason"] == "irrigation_time_unknown"


# Scope of the calibration itself, through the live read.
def test_an_expired_calibration_does_not_anchor():
    dr, trace = _case(observed_at=EVENING, payload={"valid_until": "2026-12-15T00:00:00+03:00"})
    assert dr is None and trace["reason"] == "calibration_expired_or_not_yet_valid"


def test_a_calibration_for_another_depth_does_not_anchor():
    dr, trace = _case(observed_at=EVENING, payload={"depth_from_cm": 30, "depth_to_cm": 60})
    assert dr is None and trace["reason"] == "calibration_other_depth"


def test_a_naive_validity_is_refused_with_its_reason():
    dr, trace = _case(observed_at=EVENING, payload={"valid_from": "2026-12-01T00:00:00"})
    assert dr is None and trace["reason"] == "calibration_validity_needs_timezone"


@pytest.mark.parametrize(
    "reading_tenant,calibration_tenant,reason",
    [("other", "other", "no_sensor_reading"), ("mine", "other", "no_calibration")],
)
def test_the_queries_filter_by_tenant_without_relying_on_rls(
    reading_tenant, calibration_tenant, reason
):
    """Through the owner (RLS bypassed): another tenant's reading or calibration stays out."""

    async def run():
        ids = {"mine": str(uuid.uuid4()), "other": str(uuid.uuid4())}
        field = f"f-{uuid.uuid4().hex[:10]}"
        admin = await asyncpg.connect(ADMIN)
        try:
            assert await admin.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
            ), "this check needs a role that bypasses RLS"
            await _seed(
                admin,
                ids[reading_tenant],
                field,
                observed_at=EVENING,
                cal_tenant=ids[calibration_tenant],
            )
        finally:
            await admin.close()
        return await _prior(ids["mine"], field, dsn=ADMIN)

    dr, trace = asyncio.run(run())
    assert dr is None and trace["reason"] == reason
