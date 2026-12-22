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
from datetime import date, datetime
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration]

asyncpg = pytest.importorskip("asyncpg")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
ADMIN = os.getenv("TEST_DATABASE_ADMIN_URL") or ""
APP = os.getenv("TEST_DATABASE_URL") or ""
pytestmark.append(
    pytest.mark.skipif(not (ADMIN and APP), reason="declared skip (not a pass): no database")
)
TZ = "Asia/Aden"
LEDGER_DAY = date(2026, 12, 21)
ZONE = {"field_capacity": 0.30, "wilting_point": 0.15, "taw_mm": 90.0, "raw_mm": 45.0}


def _module():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    from api import soil_moisture_calibration

    return soil_moisture_calibration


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


async def _seed(
    admin, tenant, field, *, observed_at, value=25.0, status="approved", cal_tenant=None
):
    await admin.execute(
        "INSERT INTO soil_observations (observation_id, contract_version, tenant_id, field_id,"
        " property, value_json, unit, depth_from_cm, depth_to_cm, observed_at, received_at,"
        " source_type, source_id, quality_status, confidence, idempotency_key)"
        " VALUES ($1, 'soil-observation.v1', $2::uuid, $3, 'soil_moisture', $4::jsonb, '%',"
        " 10, 30, $5::timestamptz, now(), 'sensor', 'probe-7', 'uncalibrated', 0.4, $1)",
        f"obs-{uuid.uuid4().hex[:12]}",
        tenant,
        field,
        json.dumps(value),
        datetime.fromisoformat(observed_at),
    )
    await admin.execute(
        "INSERT INTO soil_regional_calibrations (calibration_id, tenant_id, field_id, governorate,"
        " product_type, status, payload) VALUES ($1, $2, $3, 'sanaa', $4, $5, $6::jsonb)",
        f"cal-{uuid.uuid4().hex[:12]}",
        cal_tenant or tenant,
        field,
        _module().PRODUCT_TYPE,
        status,
        json.dumps(_payload()),
    )


async def _prior(tenant, field):
    app = await asyncpg.connect(APP)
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
