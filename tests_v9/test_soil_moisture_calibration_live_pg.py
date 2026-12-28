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
from decimal import Decimal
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
ZONE = {
    "field_capacity": 0.30,
    "wilting_point": 0.15,
    "taw_mm": 90.0,
    "raw_mm": 45.0,
    "root_depth_m": 0.6,
}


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
    admin,
    tenant,
    field,
    *,
    observed_at,
    value=25.0,
    unit="%",
    quality="uncalibrated",
    received_after=60,
    source_id="probe-7",
    observation_id=None,
):
    observation_id = observation_id or f"obs-{uuid.uuid4().hex[:12]}"
    await admin.execute(
        "INSERT INTO soil_observations (observation_id, contract_version, tenant_id, field_id,"
        " property, value_json, unit, depth_from_cm, depth_to_cm, observed_at, received_at,"
        " source_type, source_id, quality_status, confidence, idempotency_key)"
        " VALUES ($1, 'soil-observation.v1', $2::uuid, $3, 'soil_moisture', $4::jsonb, $6,"
        " 10, 30, $5::timestamptz, $5::timestamptz + make_interval(secs => $8), 'sensor',"
        " $9, $7, 0.4, $1)",
        observation_id,
        tenant,
        field,
        json.dumps(value),
        datetime.fromisoformat(observed_at),
        unit,
        quality,
        received_after,
        source_id,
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


async def _prior(tenant, field, dsn=None, *, zone=None):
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
                zone=ZONE if zone is None else zone,
            )
    finally:
        await app.close()


def _case(*, zone=None, **seed):
    async def run():
        tenant, field = str(uuid.uuid4()), f"f-{uuid.uuid4().hex[:10]}"
        admin = await asyncpg.connect(ADMIN)
        try:
            await _seed(admin, tenant, field, **seed)
        finally:
            await admin.close()
        return await _prior(tenant, field, zone=zone)

    return asyncio.run(run())


def test_yesterdays_reading_under_an_approved_calibration_is_the_prior_depletion():
    dr, trace = _case(observed_at="2026-12-20T18:00:00+03:00")
    assert dr == 57.0 and trace["used"] and trace["raw_vwc_pct"] == 25.0
    assert trace["corrected_vwc_pct"] == 20.5 and trace["uncertainty_mm"] == 10.2


def test_a_live_owner_probe_straddling_the_active_root_zone_is_not_anchored():
    dr, trace = _case(
        observed_at="2026-12-20T18:00:00+03:00",
        zone={**ZONE, "root_depth_m": 0.2, "taw_mm": 30.0, "raw_mm": 15.0},
    )
    assert dr is None and trace["reason"] == "reading_outside_root_zone"


def test_an_owner_calibration_with_scalar_source_id_is_not_applied():
    dr, trace = _case(
        observed_at="2026-12-20T18:00:00+03:00",
        payload={"source_ids": "other-probe-7"},
    )
    assert dr is None and trace["reason"] == "calibration_source_ids_invalid"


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
    [("other", "mine", "no_sensor_reading"), ("mine", "other", "no_calibration")],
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


# F2, second half: which runs account for yesterday's booked water. The automatic rows are the
# evidence a controller leaves (receipts, observations); the booking and the ledger row are
# written by the platform's own writers (reconcile_irrigation_run, the manual reconcile route).
_D = "a" * 64
#: 50 L/s for 20 minutes over 5 ha is 1.2 mm gross; the field's efficiency is 80 %.
_FLOW, _MINUTES, _AREA_HA, _EFFICIENCY_PCT = 50.0, 20, 5.0, 80.0
_RUN_MM = 1.2 * 0.8
_ANCHORS = (True, "approved_calibration_applied")
_FIELD_SQL = (
    "INSERT INTO fields (field_id, name, tenant_id, lat, lon, crop, area_ha,"
    " irrigation_efficiency_pct) VALUES ($1, $1, $2::uuid, 15.3, 44.2, 'maize', $3, $4)"
)


def _at(clock, day=20):
    return datetime.fromisoformat(f"2026-12-{day}T{clock}:00+03:00")


class _Measured:
    """One field, its runs, and the reading of 18:00 under an approved calibration."""

    def __init__(self, *, efficiency=_EFFICIENCY_PCT, reading="18:00"):
        self.tenant, self.field = str(uuid.uuid4()), f"f-{uuid.uuid4().hex[:10]}"
        self.efficiency, self.reading, self.sequence = efficiency, reading, 0

    async def __aenter__(self):
        _module()
        from api import canonical_as_applied_irrigation, irrigation_closed_loop_runtime

        self.builders, self.runtime = (
            canonical_as_applied_irrigation,
            irrigation_closed_loop_runtime,
        )
        self.admin = await asyncpg.connect(ADMIN)
        await self.admin.execute(_FIELD_SQL, self.field, self.tenant, _AREA_HA, self.efficiency)
        await _seed(self.admin, self.tenant, self.field, observed_at=_at(self.reading).isoformat())
        return self

    async def __aexit__(self, *exc):
        await forget(self.admin, self.tenant)
        await self.admin.close()

    async def as_app(self, call):
        app = await asyncpg.connect(APP)
        try:
            async with app.transaction():
                await app.execute("SELECT set_config('app.current_tenant', $1, true)", self.tenant)
                return await call(app)
        finally:
            await app.close()

    async def receipt(self, run, state, at):
        self.sequence += 1
        row = self.builders.build_execution_receipt(
            tenant_id=self.tenant,
            field_id=self.field,
            machine_id=run["machine"],
            controller_id=run["controller"],
            execution_plan_id=run["plan"],
            receipt_id=f"r{self.sequence}",
            state=state,
            sequence_number=self.sequence,
            observed_at=at,
            controller_command_digest=_D,
            payload_digest=_D,
        )
        await self.admin.execute(
            "INSERT INTO as_applied_irrigation_receipts (tenant_id, run_id, controller_id,"
            " receipt_id, state, sequence_number, observed_at, controller_command_digest,"
            " payload_digest, receipt_digest)"
            " VALUES ($1::uuid, $2::uuid, $3::uuid, $4, $5, $6, $7, $8, $8, $9)",
            self.tenant,
            run["id"],
            run["controller"],
            row.receipt_id,
            state,
            self.sequence,
            at,
            _D,
            row.receipt_digest,
        )

    async def observation(self, run, kind, value, unit, at):
        self.sequence += 1
        row = self.builders.build_as_applied_observation(
            tenant_id=self.tenant,
            field_id=self.field,
            machine_id=run["machine"],
            controller_id=run["controller"],
            execution_plan_id=run["plan"],
            observation_type=kind,
            sequence_number=self.sequence,
            observed_at=at,
            value=value,
            unit=unit,
            source_message_id=f"m{self.sequence}",
            payload_digest=_D,
        )
        await self.admin.execute(
            "INSERT INTO as_applied_irrigation_observations (tenant_id, run_id, controller_id,"
            " observation_type, sequence_number, observed_at, value, unit, source_message_id,"
            " payload_digest, observation_digest)"
            " VALUES ($1::uuid, $2::uuid, $3::uuid, $4, $5, $6, $7, $8, $9, $10, $11)",
            self.tenant,
            run["id"],
            run["controller"],
            kind,
            self.sequence,
            at,
            value,
            unit,
            row.source_message_id,
            _D,
            row.observation_digest,
        )

    async def plan(self, start):
        run = {k: str(uuid.uuid4()) for k in ("id", "machine", "controller", "plan")}
        await self.admin.execute(
            "INSERT INTO as_applied_irrigation_runs (id, tenant_id, field_id, season_id,"
            " machine_id, controller_id, decision_id, authorization_id, execution_plan_id,"
            " plan_digest, planned_depth_mm, planned_volume_m3, planned_area_ha,"
            " irrigation_capability_digest, commissioning_certification_digest,"
            " decision_content_digest, planned_start_at, planned_end_at)"
            " VALUES ($1::uuid, $2::uuid, $3, 's', $4::uuid, $5::uuid, 'd', 'a', $6, $7, 1.2, 60,"
            " $8, $7, $7, $7, $9, $10)",
            run["id"],
            self.tenant,
            self.field,
            run["machine"],
            run["controller"],
            run["plan"],
            _D,
            _AREA_HA,
            start,
            start + timedelta(minutes=_MINUTES),
        )
        return run

    async def reconcile(self, run, now):
        return await self.as_app(
            lambda app: self.runtime.reconcile_irrigation_run(app, run_id=run["id"], now=now)
        )

    async def automatic(self, start, *, closed=True, measured=True, expect="reconciled"):
        """A controller run of 20 minutes, reconciled by the platform's own writer."""
        run = await self.plan(start)
        await self.receipt(run, "running", start)
        if measured:
            for minute, kind, value, unit in (
                (5, "position", 0.0, "percent"),
                (8, "flow", _FLOW, "lps"),
                (9, "pressure", 2.5, "bar"),
                (18, "position", 100.0, "percent"),
                (19, "runtime", float(_MINUTES), "minutes"),
            ):
                await self.observation(run, kind, value, unit, start + timedelta(minutes=minute))
        if closed:
            await self.receipt(run, "completed", start + timedelta(minutes=_MINUTES))
        out = await self.reconcile(run, start + timedelta(minutes=_MINUTES + 5))
        assert out["status"] == expect, out
        return run

    async def manual(self, monkeypatch, start, stop, *, state="verified", booked=True):
        """A manual measured execution, booked by the real reconcile route."""
        from types import SimpleNamespace

        from api import platform_runtime
        from api.routers import irrigation_engineering as route

        execution, plan = str(uuid.uuid4()), str(uuid.uuid4())
        digests = [uuid.uuid4().hex * 2 for _ in range(3)]
        window = (_at("00:00", 19), _at("00:00", 22))
        await self.admin.execute(
            "INSERT INTO irrigation_manual_execution_sources (tenant_id, execution_plan_id,"
            " decision_id, review_id, candidate_lineage_id, field_id, season_id, system_id,"
            " target_depth_mm, target_volume_m3, valid_from, valid_until, water_truth_digest,"
            " plan_digest, source_payload, created_by)"
            " VALUES ($1::uuid, $2, 'd', 'r', 'l', $3, 's', 'sys', 6, 300, $4, $5, $6, $7,"
            " '{}'::jsonb, 'planner')",
            self.tenant,
            plan,
            self.field,
            *window,
            _D,
            digests[0],
        )
        await self.admin.execute(
            "INSERT INTO irrigation_manual_executions (execution_id, tenant_id, field_id,"
            " season_id, system_id, recommendation_id, recommendation_digest, decision_id,"
            " execution_plan_id, plan_digest, water_truth_digest, execution_mode, state,"
            " target_depth_mm, target_volume_m3, valid_from, valid_until, idempotency_key,"
            " created_by, started_at, stopped_at, confirmation, as_applied, as_applied_digest,"
            " verification_digest, ledger_eligible)"
            " VALUES ($1::uuid, $2::uuid, $3, 's', 'sys', $4, $5, 'd', $4, $5, $6,"
            " 'manual_measured', $7, 6, 300, $8, $9, $4, 'planner', $10, $11, $12::jsonb,"
            " $13::jsonb, $14, $15, TRUE)",
            execution,
            self.tenant,
            self.field,
            plan,
            digests[0],
            _D,
            state,
            *window,
            start,
            stop,
            json.dumps({"stopped_at": stop.isoformat() if stop else None}),
            json.dumps({"actual_volume_m3": 300.0, "actual_depth_mm": 6.0}),
            digests[1],
            digests[2],
        )
        if not booked:
            return
        pool = await asyncpg.create_pool(APP, min_size=1, max_size=1)
        try:
            monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
            out = await route.reconcile_manual_execution_to_water_ledger(
                execution, user=SimpleNamespace(tenant_id=self.tenant, user_id="u", role="manager")
            )
        finally:
            await pool.close()
        assert out["status"] == "reconciled" and out["ledger_date"] == "2026-12-20", out

    async def valve(self, start, stop, *, mm=None, tenant=None, field=None):
        await self.admin.execute(
            "INSERT INTO irrigation_runs (tenant_id, field_id, started_at, stopped_at, volume_mm,"
            " status) VALUES ($1::uuid, $2, $3, $4, $5, $6)",
            tenant or self.tenant,
            field or self.field,
            start,
            stop,
            mm,
            "completed" if stop else "running",
        )

    async def row(self, *, tenant=None, irrigation=0.0, rain=0.0, decision="auto:daily_balance"):
        """Yesterday's ledger row as the worker leaves it."""
        await self.admin.execute(
            "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, irrigation_mm, rain_mm,"
            " depletion_mm, decision, created_by)"
            " VALUES ($1::uuid, $2, $3, $4, $5, 40, $6, 'water-balance-auto')",
            tenant or self.tenant,
            self.field,
            LEDGER_DAY - timedelta(days=1),
            irrigation,
            rain,
            decision,
        )

    async def booked(self):
        return await self.admin.fetchrow(
            "SELECT irrigation_mm, irrigation_reported_by, created_by FROM water_ledger"
            " WHERE field_id = $1 AND ledger_date = $2",
            self.field,
            LEDGER_DAY - timedelta(days=1),
        )

    async def ledger(self, assignment, *args):
        """A later write on yesterday's ledger row by someone else."""
        status = await self.admin.execute(
            f"UPDATE water_ledger SET {assignment} WHERE field_id = $1 AND ledger_date = $2",
            self.field,
            LEDGER_DAY - timedelta(days=1),
            *args,
        )
        assert status == "UPDATE 1", status

    async def prior(self):
        return await _prior(self.tenant, self.field)


async def _anchored(live):
    dr, trace = await live.prior()
    return dr == 57.0 and trace["used"], trace.get("reason")


async def test_a_measured_run_with_a_known_stop_lets_the_later_reading_anchor():
    async with _Measured() as live:
        await live.automatic(_at("06:00"))
        row = await live.booked()
        assert row["irrigation_mm"] == pytest.approx(_RUN_MM)
        assert row["irrigation_reported_by"].startswith("as_applied:")
        assert await _anchored(live) == _ANCHORS


@pytest.mark.parametrize("reading", ["05:00", "06:10", "06:20"])
async def test_a_reading_before_or_at_the_measured_stop_does_not_anchor(reading):
    async with _Measured(reading=reading) as live:
        await live.automatic(_at("06:00"))
        assert await _anchored(live) == (False, "no_sensor_reading")


@pytest.mark.parametrize(
    "reading,expected", [("18:00", _ANCHORS), ("08:00", (False, "no_sensor_reading"))]
)
async def test_two_closed_measured_runs_anchor_after_the_last_of_them(reading, expected):
    async with _Measured(reading=reading) as live:
        # Reconciled in the other order: the reporter then names the EARLIER run.
        await live.automatic(_at("10:00"))
        await live.automatic(_at("06:00"))
        assert (await live.booked())["irrigation_mm"] == pytest.approx(2 * _RUN_MM)
        assert await _anchored(live) == expected


async def test_a_later_run_still_open_blocks_the_anchor():
    async with _Measured() as live:
        await live.automatic(_at("06:00"))
        await live.automatic(_at("10:00"), closed=False, expect="blocked")
        assert await _anchored(live) == (False, "irrigation_end_unknown")


@pytest.mark.parametrize("reopened", ["06:20", "10:00"])
async def test_a_run_reopened_at_or_after_its_close_is_open(reopened):
    async with _Measured() as live:
        run = await live.automatic(_at("06:00"))
        await live.receipt(run, "running", _at(reopened))
        assert await _anchored(live) == (False, "irrigation_end_unknown")


async def test_a_valve_run_after_the_measured_one_moves_the_stop():
    """The other record of yesterday's water: its later stop counts, its open run blocks."""
    for stop, expected in ((_at("19:00"), "no_sensor_reading"), (None, "irrigation_end_unknown")):
        async with _Measured() as live:
            await live.automatic(_at("06:00"))
            await live.admin.execute(
                "INSERT INTO irrigation_runs (tenant_id, field_id, started_at, stopped_at, status)"
                " VALUES ($1::uuid, $2, $3, $4, $5)",
                live.tenant,
                live.field,
                _at("16:00"),
                stop,
                "completed" if stop else "running",
            )
            assert await _anchored(live) == (False, expected)


async def test_a_run_whose_water_is_not_booked_blocks_the_anchor():
    async with _Measured() as live:  # closed, never measured: provisional
        await live.automatic(_at("06:00"))
        await live.automatic(_at("10:00"), measured=False, expect="blocked")
        assert await _anchored(live) == (False, "irrigation_not_booked")
    async with _Measured(efficiency=None) as live:  # verified, but it did not enter the ledger
        await live.automatic(_at("06:00"), expect="persisted")
        assert await _anchored(live) == (False, "irrigation_not_booked")


async def test_a_run_booked_on_the_next_day_still_ends_yesterdays_water():
    """It crossed midnight: none of yesterday's figure is its own, and no reading follows it."""
    async with _Measured() as live:
        await live.automatic(_at("06:00"))
        await live.automatic(_at("23:50"))
        assert (await live.booked())["irrigation_mm"] == pytest.approx(_RUN_MM)
        assert await _anchored(live) == (False, "no_sensor_reading")


async def test_another_fields_open_runs_do_not_hold_the_anchor(monkeypatch):
    async with _Measured() as live, _Measured() as neighbour:
        neighbour.tenant = live.tenant
        await neighbour.automatic(_at("10:00"), closed=False, expect="blocked")
        await neighbour.manual(monkeypatch, _at("10:00"), None, state="started", booked=False)
        await live.automatic(_at("06:00"))
        assert await _anchored(live) == _ANCHORS


async def test_a_plan_no_device_confirmed_blocks_its_own_day_only():
    async with _Measured() as live:
        await live.plan(_at("06:00", 19))
        await live.plan(_at("06:00", 21))
        assert await _anchored(live) == _ANCHORS
        await live.plan(_at("06:00"))
        assert await _anchored(live) == (False, "irrigation_not_booked")


async def test_an_unmeasured_run_that_ended_the_day_before_does_not_hold_the_anchor():
    async with _Measured() as live:
        await live.automatic(_at("06:00", 19), measured=False, expect="blocked")
        assert await _anchored(live) == _ANCHORS


@pytest.mark.parametrize("evidence", ["observation", "receipt", "truth"])
async def test_evidence_after_the_booking_blocks_the_anchor(evidence):
    async with _Measured() as live:
        run = await live.automatic(_at("06:00"))
        if evidence == "observation":
            await live.observation(run, "flow", 90.0, "lps", _at("06:12"))
        elif evidence == "receipt":
            await live.receipt(run, "stopped", _at("06:15"))
        else:
            await live.admin.execute(
                "INSERT INTO canonical_as_applied_irrigation_truths (tenant_id, run_id, status,"
                " verification_status, source_lineage, blocking_reasons, limitations,"
                " as_applied_digest, snapshot) VALUES ($1::uuid, $2::uuid, 'blocked',"
                " 'unverified', '{}', '[\"LATE_EVIDENCE_AFTER_BOOKING\"]', '[]', $3, '{}')",
                live.tenant,
                run["id"],
                uuid.uuid4().hex * 2,
            )
        assert await _anchored(live) == (False, "irrigation_corrected_after_booking")


@pytest.mark.parametrize(
    "change,expected",
    [
        # The truth no longer names what it read, or is no longer verified.
        ("snapshot = snapshot - 'source_receipt_digests'", "irrigation_corrected_after_booking"),
        (
            "snapshot = snapshot - 'source_observation_digests'",
            "irrigation_corrected_after_booking",
        ),
        ("status = 'blocked'", "irrigation_not_booked"),
    ],
)
async def test_a_booked_truth_that_does_not_support_its_booking_blocks(change, expected):
    async with _Measured() as live:
        run = await live.automatic(_at("06:00"))
        async with live.admin.transaction():
            await live.admin.execute("SET LOCAL session_replication_role = replica")  # past v334
            await live.admin.execute(
                "UPDATE canonical_as_applied_irrigation_truths"
                f" SET {change} WHERE run_id = $1::uuid",
                run["id"],
            )
        assert await _anchored(live) == (False, expected)


@pytest.mark.parametrize(
    "assignment,args",
    [
        # A person's report over the measured figure: theirs alone, and theirs on top of it.
        ("irrigation_reported_by = $3", ("farmer-1",)),
        ("irrigation_mm = irrigation_mm + 5, irrigation_reported_by = $3", ("farmer-1",)),
        # A reporter that only looks like a booking.
        ("irrigation_reported_by = $3", ("as_applied:" + "b" * 64,)),
        # More, or less, water than the run booked, under the run's own reporter.
        ("irrigation_mm = irrigation_mm + 5", ()),
        ("irrigation_mm = irrigation_mm / 2", ()),
        # A row a person took over.
        ("created_by = $3", ("farmer-1",)),
    ],
)
async def test_water_the_measured_runs_do_not_account_for_blocks_the_anchor(assignment, args):
    async with _Measured() as live:
        await live.automatic(_at("06:00"))
        await live.ledger(assignment, *args)
        assert await _anchored(live) == (False, "irrigation_time_unknown")


async def test_a_booking_that_does_not_state_its_depth_blocks_the_anchor():
    async with _Measured() as live:
        run = await live.automatic(_at("06:00"))
        await live.admin.execute(
            "UPDATE irrigation_water_ledger_reconciliations"
            " SET payload = payload - 'infiltrated_depth_mm' WHERE run_id = $1::uuid",
            run["id"],
        )
        _dr, trace = await live.prior()
        assert trace["refusal"] == f"irrigation_time_unknown:as_applied_run:{run['id']}"


async def test_a_run_booked_to_yesterday_accounts_for_it_whenever_it_ran():
    """The booking's own date decides whose water it is, not the hours of the run."""
    async with _Measured() as live:
        run = await live.automatic(_at("06:00", 19))
        await live.row(irrigation=_RUN_MM)
        assert await _anchored(live) == (False, "irrigation_time_unknown")
        await live.admin.execute(
            "UPDATE irrigation_water_ledger_reconciliations SET ledger_date = $2"
            " WHERE run_id = $1::uuid",
            run["id"],
            _at("00:00").date(),
        )
        assert await _anchored(live) == _ANCHORS


async def test_a_manual_measured_execution_anchors_after_its_stop(monkeypatch):
    for reading, expected in (("18:00", _ANCHORS), ("07:00", (False, "no_sensor_reading"))):
        async with _Measured(reading=reading) as live:
            await live.manual(monkeypatch, _at("06:00"), _at("08:00"))
            row = await live.booked()
            assert row["irrigation_mm"] == pytest.approx(4.8)
            assert row["irrigation_reported_by"].startswith("manual_as_applied:")
            assert await _anchored(live) == expected


async def test_a_manual_and_an_automatic_run_are_summed(monkeypatch):
    async with _Measured() as live:
        await live.manual(monkeypatch, _at("06:00"), _at("08:00"))
        await live.automatic(_at("10:00"))
        assert (await live.booked())["irrigation_mm"] == pytest.approx(4.8 + _RUN_MM)
        assert await _anchored(live) == _ANCHORS


@pytest.mark.parametrize(
    "state,start,stop,expected",
    [
        ("started", _at("10:00"), None, (False, "irrigation_end_unknown")),
        ("confirmed", _at("10:00"), _at("11:00"), (False, "irrigation_not_booked")),
        ("cancelled", _at("10:00"), _at("11:00"), (False, "irrigation_not_booked")),
        ("confirmed", _at("10:00", 19), _at("11:00", 19), _ANCHORS),
        ("approved", None, None, _ANCHORS),  # no water went in
    ],
)
async def test_a_manual_execution_not_booked_yet(monkeypatch, state, start, stop, expected):
    async with _Measured() as live:
        await live.automatic(_at("06:00"))
        await live.manual(monkeypatch, start, stop, state=state, booked=False)
        assert await _anchored(live) == expected


@pytest.mark.parametrize("booked", [35.0, 25.0])
def test_booked_water_the_valve_runs_do_not_explain_blocks_the_anchor(booked):
    dr, trace = _case(
        observed_at=EVENING,
        runs=[("2026-12-20T06:00:00+03:00", "2026-12-20T08:00:00+03:00")],
        booked=(booked, None),
    )
    assert dr is None and trace["reason"] == "irrigation_time_unknown"


def test_a_valve_run_that_crossed_midnight_is_not_yesterdays_figure():
    """Started the day before, stopped yesterday 01:00: the worker dates its volume by its start."""
    dr, trace = _case(
        observed_at=EVENING,
        runs=[("2026-12-19T23:00:00+03:00", "2026-12-20T01:00:00+03:00")],
        booked=(0.0, None),
    )
    assert dr == 57.0 and trace["used"]


async def test_the_volume_of_an_aborted_valve_run_is_water_the_ledger_lacks():
    async with _Measured() as live:
        await live.admin.execute(
            "INSERT INTO irrigation_runs (tenant_id, field_id, started_at, stopped_at, volume_mm,"
            " status) VALUES ($1::uuid, $2, $3, $4, 12, 'aborted')",
            live.tenant,
            live.field,
            _at("06:00"),
            _at("07:00"),
        )
        assert await _anchored(live) == (False, "irrigation_time_unknown")


async def test_a_run_across_midnight_is_booked_only_in_its_own_start_days_figure():
    """Through the owner. The 19th at 23:00 to the 20th at 17:00, 30 mm, asked on the 21st."""

    async def lacking(live):
        day = (live.tenant, live.field, LEDGER_DAY, TZ)
        window, _water = await _module()._anchor_window(live.admin, day)
        assert window.why_not is None and window.not_before == _at("17:00")
        return window.unbooked

    figure = (
        "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, irrigation_mm, created_by)"
        " VALUES ($1::uuid, $2, $3, 30, 'water-balance-auto')"
    )
    async with _Measured() as live:
        await live.valve(_at("23:00", 19), _at("17:00"), mm=30)
        assert await lacking(live)  # no row that day
        stranger = str(uuid.uuid4())
        await live.admin.execute(figure, stranger, live.field, _at("00:00", 19).date())
        assert await lacking(live)  # another tenant's figure is not this field's
        await live.admin.execute("DELETE FROM water_ledger WHERE field_id = $1", live.field)
        await live.admin.execute(figure, live.tenant, live.field, _at("00:00", 19).date())
        assert not await lacking(live)
        await live.valve(_at("05:00", 19), _at("06:00", 19), mm=5, tenant=stranger)
        assert not await lacking(live)
        # Aden is UTC+3: 01:00 is still the 18th in UTC, and the 19th's figure must hold it too.
        await live.valve(_at("01:00", 19), _at("02:00", 19), mm=5)
        assert await lacking(live)


@pytest.mark.parametrize(
    "mm,created_by,reporter,missing",
    [
        # 0.7 + 0.1 is just under 0.8 in floating point: the same water.
        (0.7 + 0.1, "water-balance-auto", None, False),
        (0.79, "water-balance-auto", None, True),
        # A figure nobody made from these runs may be other water, however large it is.
        (40.0, "water-balance-auto", "farmer-1", True),
        (40.0, "farmer-1", None, True),
        (40.0, None, None, True),
    ],
)
async def test_a_run_across_midnight_is_booked_only_by_the_workers_own_figure(
    mm, created_by, reporter, missing
):
    """Aden is UTC+3: the first run starts at 01:00 on the 19th, still the 18th in UTC."""
    async with _Measured() as live:
        await live.valve(_at("01:00", 19), _at("17:00"), mm=Decimal("0.7"))
        await live.valve(_at("05:00", 19), _at("06:00", 19), mm=Decimal("0.1"))
        await live.admin.execute(
            "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, irrigation_mm,"
            " created_by, irrigation_reported_by) VALUES ($1::uuid, $2, $3, $4, $5, $6)",
            live.tenant,
            live.field,
            _at("00:00", 19).date(),
            mm,
            created_by,
            reporter,
        )
        day = (live.tenant, live.field, LEDGER_DAY, TZ)
        window, _water = await _module()._anchor_window(live.admin, day)
        assert window.not_before == _at("17:00") and window.unbooked is missing


async def test_another_tenants_runs_are_out_without_relying_on_rls(monkeypatch):
    async with _Measured() as live, _Measured() as other:
        other.field = live.field
        await other.plan(_at("06:00"))
        await other.manual(monkeypatch, _at("10:00"), None, state="started", booked=False)
        dr, trace = await _prior(live.tenant, live.field, dsn=ADMIN)
        assert dr == 57.0 and trace["used"]


# ── the reads keep to their own field, tenant and local day ──
async def _through_owner(live):
    """As ``_anchored``, through the owner: RLS does not hide what a query forgot to filter."""
    dr, trace = await _prior(live.tenant, live.field, dsn=ADMIN)
    return dr == 57.0 and trace["used"], trace["reason"]


async def test_an_older_measured_run_never_closed_blocks_the_anchor():
    """Opened three days ago with no confirmed close: the stated limit, with no time bound."""
    async with _Measured() as live:
        run = await live.automatic(_at("06:00", 18), closed=False, expect="blocked")
        dr, trace = await live.prior()
        assert dr is None and trace["refusal"] == (
            f"irrigation_end_unknown:as_applied_run:{run['id']}"
        )
        assert trace["day_notes"] == [f"calibrated_sensor_not_used:{trace['refusal']}"]
        # The close arrives, and says when: only then does a later reading anchor.
        await live.receipt(run, "completed", _at("06:20", 18))
        assert await _anchored(live) == _ANCHORS


async def test_a_valve_run_of_another_field_or_tenant_does_not_hold_the_anchor():
    async with _Measured() as live:
        await live.valve(_at("06:00"), None, field="another-field")
        await live.valve(_at("06:00"), None, tenant=str(uuid.uuid4()))
        assert await _through_owner(live) == _ANCHORS


async def test_another_tenants_ledger_row_is_not_this_fields_water():
    async with _Measured() as live:
        await live.row(tenant=str(uuid.uuid4()), irrigation=30.0)
        assert await _through_owner(live) == _ANCHORS


async def test_the_day_of_a_valve_run_is_local():
    """Aden is UTC+3: 01:00 on the 20th is still the 19th in UTC."""
    async with _Measured() as live:
        await live.valve(_at("01:00"), _at("02:00"), mm=12)
        await live.row(irrigation=12.0)
        assert await _anchored(live) == _ANCHORS
    async with _Measured() as live:  # opened today, still running
        await live.valve(_at("01:00", 21), None)
        assert await _anchored(live) == _ANCHORS
    async with _Measured(reading="00:30") as live:  # it stopped after the reading
        await live.valve(_at("22:00", 19), _at("01:00"))
        assert await _anchored(live) == (False, "no_sensor_reading")


async def test_the_day_of_a_measured_run_is_local():
    async with _Measured() as live:  # yesterday 00:30 to 00:50, not booked
        await live.automatic(_at("00:30"), measured=False, expect="blocked")
        assert await _anchored(live) == (False, "irrigation_not_booked")
    async with _Measured() as live:  # opened today 01:00, still running
        await live.automatic(_at("01:00", 21), closed=False, expect="blocked")
        assert await _anchored(live) == _ANCHORS


@pytest.mark.parametrize("state", ["completed", "stopped", "failed"])
async def test_any_terminal_receipt_closes_a_run_even_without_an_open(state):
    """Closed and unmeasured is "not booked", which is not "its end is unknown"."""
    for opened in (True, False):
        async with _Measured() as live:
            run = await live.plan(_at("06:00"))
            if opened:
                await live.receipt(run, "running", _at("06:00"))
            await live.receipt(run, state, _at("06:20"))
            assert await _anchored(live) == (False, "irrigation_not_booked")


# ── rain: a daily total has no hour ──
@pytest.mark.parametrize("reading", ["06:00", "18:00", "23:59"])
async def test_a_rainy_day_gives_no_anchor_at_any_hour(reading):
    async with _Measured(reading=reading) as live:
        await live.row(rain=60.0)
        dr, trace = await live.prior()
        assert (dr, trace["reason"]) == (None, "rain_time_unknown")
        assert trace["day_notes"] == ["calibrated_sensor_not_used:rain_time_unknown"]


@pytest.mark.parametrize(
    "row,unknown",
    [
        ({"rain": 0.0}, False),
        ({"rain": 0.0, "decision": "auto:precipitation_assumed_zero"}, True),
        ({"rain": None}, True),
        (None, True),
    ],
)
async def test_rain_nobody_recorded_is_named_beside_the_anchor(row, unknown):
    async with _Measured() as live:
        if row is not None:
            await live.row(**row)
        dr, trace = await live.prior()
        assert dr == 57.0
        start = f"calibrated_start:57.0:10.2:{trace['observation_id']}@{trace['calibration_id']}:"
        start += trace["day_notes"][0].split(":", 4)[4]
        assert datetime.fromisoformat(start.split(":", 4)[4]) == _at("18:00")
        assert trace["day_notes"][0] == start
        assert trace["day_notes"][1].startswith("calibrated_revision:v1:")
        assert trace["day_notes"][2:] == ["calibrated_day_rain_unknown"] * unknown


async def test_a_failed_read_keeps_the_start_and_what_it_said_of_the_rain(monkeypatch):
    """The stored start of today stays, still beside its unknown rain; without one, no anchor."""

    async def fails(*_args):
        raise RuntimeError("read failed")

    async with _Measured() as live:
        _dr, first = await live.prior()
        monkeypatch.setattr(_module(), "_calibrated_sensor_prior", fails)
        dr, trace = await live.prior()
        assert (dr, trace["refusal"]) == (None, "sensor_read_failed:RuntimeError")
        await live.admin.execute(
            "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, decision, created_by)"
            " VALUES ($1::uuid, $2, $3, $4, 'water-balance-auto')",
            live.tenant,
            live.field,
            LEDGER_DAY,
            "auto:prior_depletion_from_calibrated_sensor;" + ";".join(first["day_notes"]),
        )
        dr, trace = await live.prior()
        assert (dr, trace["uncertainty_mm"]) == (57.0, 10.2)
        assert trace["day_notes"] == [
            *first["day_notes"][:2],
            "calibrated_sensor_not_checked:sensor_read_failed:RuntimeError",
            "calibrated_day_rain_unknown",
        ]


async def test_a_start_is_kept_when_the_water_of_the_day_before_cannot_be_read(monkeypatch):
    """Every pass over a day may be its last: the start is in today's row, and it stays."""
    async with _Measured() as live:
        _dr, first = await live.prior()
        await live.admin.execute(
            "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, decision, created_by)"
            " VALUES ($1::uuid, $2, $3, $4, 'water-balance-auto')",
            live.tenant,
            live.field,
            LEDGER_DAY,
            "auto:prior_depletion_from_calibrated_sensor;" + ";".join(first["day_notes"]),
        )
        monkeypatch.setattr(
            _module(), "YESTERDAY_BOOKED_WATER_SQL", "SELECT $1::uuid, $2::text, $3::date, 1 / 0"
        )
        dr, trace = await live.prior()
        assert (dr, trace["reason"]) == (57.0, "stored_start_kept")
        assert trace["day_notes"][:2] == first["day_notes"][:2]
        assert trace["day_notes"][2:] == [
            "calibrated_sensor_not_checked:sensor_read_failed:DivisionByZeroError",
            "calibrated_day_rain_unknown",
        ]


async def test_a_failed_read_keeps_only_this_tenants_start(monkeypatch):
    """Through the owner, so RLS does not hide what the query forgot to filter."""

    async def fails(*_args):
        raise RuntimeError("read failed")

    async with _Measured() as live:
        _dr, first = await live.prior()
        monkeypatch.setattr(_module(), "_calibrated_sensor_prior", fails)
        await live.admin.execute(
            "INSERT INTO water_ledger (tenant_id, field_id, ledger_date, decision, created_by)"
            " VALUES ($1::uuid, $2, $3, $4, 'water-balance-auto')",
            str(uuid.uuid4()),
            live.field,
            LEDGER_DAY,
            "auto:prior_depletion_from_calibrated_sensor;" + ";".join(first["day_notes"]),
        )
        dr, trace = await _prior(live.tenant, live.field, dsn=ADMIN)
        assert (dr, trace["refusal"]) == (None, "sensor_read_failed:RuntimeError")


async def test_a_day_whose_own_row_cannot_be_read_does_not_cost_the_transaction():
    """Both reads fail in the database; the caller's transaction must still write the day."""

    async def go(app):
        # Shadows the real table for this session only: every read of it fails.
        await app.execute("CREATE TEMP TABLE water_ledger (nothing int) ON COMMIT DROP")
        out = await _module().calibrated_sensor_prior(
            app,
            tenant_id=live.tenant,
            field_id=live.field,
            ledger_date=LEDGER_DAY,
            ledger_tz=TZ,
            zone=ZONE,
        )
        return out, await app.fetchval("SELECT 1")

    async with _Measured() as live:
        (dr, trace), alive = await live.as_app(go)
        assert (dr, trace["refusal"], alive) == (
            None,
            "sensor_read_failed:UndefinedColumnError",
            1,
        )


# ── the farm operations ledger: a day, no time ──
async def _farm(live, *, water=None, operation="irrigation", status="completed", day=20, **over):
    ids = {"tenant": live.tenant, "field": live.field, **over}
    name = f"op-{uuid.uuid4().hex[:10]}"
    await live.admin.execute(
        "INSERT INTO farm_operation_ledger (operation_id, tenant_id, field_id, operation_type,"
        " operation_date, status) VALUES ($1, $2::uuid, $3, $4, $5, $6)",
        name,
        ids["tenant"],
        ids["field"],
        operation,
        _at("00:00", day).date(),
        status,
    )
    if water is not None:
        await live.admin.execute(
            "INSERT INTO farm_water_records (tenant_id, operation_id, record_date, field_id,"
            " hours_operated, water_volume_m3) VALUES ($1::uuid, $2, $3, $4, $5, $6)",
            ids["tenant"],
            name,
            _at("00:00", day).date(),
            ids["field"],
            *water,
        )
    return name


@pytest.mark.parametrize(
    "farm",
    [
        {"water": (6.0, None)},  # hours only
        {"water": (None, 500.0)},  # a volume, no time, and not in the ledger
        {"water": (6.0, 500.0), "operation": "fertilization"},  # water with another operation
        {"water": None},  # an irrigation with nothing recorded about its water
    ],
)
async def test_a_farm_irrigation_of_yesterday_gives_no_anchor(farm):
    async with _Measured() as live:
        name = await _farm(live, **farm)
        dr, trace = await live.prior()
        assert (dr, trace["refusal"]) == (None, f"irrigation_time_unknown:farm_operation:{name}")


async def test_the_field_named_only_on_the_water_record_is_the_one_watered():
    """The operation names no field, or another: the record says where the water went."""
    for operation_field in (None, "another-field"):
        async with _Measured() as live:
            name = await _farm(live, water=(6.0, None))
            await live.admin.execute("SET session_replication_role = replica")
            await live.admin.execute(
                "UPDATE farm_operation_ledger SET field_id = $2 WHERE operation_id = $1",
                name,
                operation_field,
            )
            _dr, trace = await live.prior()
            assert trace["refusal"] == f"irrigation_time_unknown:farm_operation:{name}"


async def test_a_farm_operation_that_put_no_water_here_yesterday_is_out():
    async with _Measured() as live:
        for farm in (
            {"water": (None, 0.0)},  # measured: none
            {"operation": "weeding"},
            {"water": (6.0, None), "status": "planned"},
            {"water": (6.0, None), "day": 19},
            {"water": (6.0, None), "day": 21},
            {"water": (6.0, None), "field": "another-field"},
            {"water": (6.0, None), "tenant": str(uuid.uuid4())},
        ):
            await _farm(live, **farm)
        assert await _through_owner(live) == _ANCHORS


# ── every refusal of a reading is stated ──
@pytest.mark.parametrize(
    "seed,detail",
    [
        ({"quality": "suspect"}, "reading_quality_not_eligible"),
        ({"unit": "m3/m3", "value": 0.25}, "reading_not_in_probe_unit"),
        ({"value": "wet"}, "reading_not_a_number"),
        ({"superseded_by": "2026-12-20T17:00:00+03:00"}, "reading_superseded"),
    ],
)
def test_the_reason_says_what_kept_the_reading_out(seed, detail):
    dr, trace = _case(observed_at=EVENING, **seed)
    assert (dr, trace["refusal"]) == (None, f"no_sensor_reading:{detail}")
    assert trace["day_notes"] == [f"calibrated_sensor_not_used:no_sensor_reading:{detail}"]


async def test_two_channels_that_disagree_at_one_depth_do_not_start_the_day():
    """The calibration names the source and the depth, not the channel it was fitted on."""
    async with _Measured() as live:
        at = _at("18:00").isoformat()
        same = await _reading(live.admin, live.tenant, live.field, observed_at=at)
        assert await _anchored(live) == _ANCHORS, "two channels that agree are one reading"
        other = await _reading(live.admin, live.tenant, live.field, observed_at=at, value=40.0)
        dr, trace = await live.prior()
        assert (dr, trace["refusal"]) == (None, "no_sensor_reading:reading_channels_disagree")
        for change in (
            "source_id = 'probe-8'",
            "quality_status = 'rejected'",
            "depth_to_cm = 60",
            "field_id = 'another'",
            "property = 'soil_temperature'",
        ):
            await live.admin.execute(
                f"UPDATE soil_observations SET {change} WHERE observation_id = $1", other
            )
            _dr, trace = await live.prior()
            assert trace.get("refusal") != "no_sensor_reading:reading_channels_disagree", change
            await live.admin.execute(
                "UPDATE soil_observations SET source_id = 'probe-7', depth_to_cm = 30,"
                " quality_status = 'uncalibrated', property = 'soil_moisture', field_id = $2"
                " WHERE observation_id = $1",
                other,
                live.field,
            )
        # The way out of it: the wrong one is corrected.
        await live.admin.execute(
            "INSERT INTO soil_observation_supersessions (tenant_id, superseded_observation_id,"
            " replacement_observation_id, reason) VALUES ($1::uuid, $2, $3, 'wrong channel')",
            live.tenant,
            other,
            same,
        )
        assert await _anchored(live) == _ANCHORS
        assert same != other


from tests_v9.test_agronomic_settings_live_pg import farm_of, forget, store  # noqa: E402


async def _accept(live, value, *, farm=None):
    """The accepted difference between two sensors of the field's farm, as its route stores it."""
    farm = farm or await farm_of(live.admin, live.tenant, live.field)
    await store(live.admin, live.tenant, farm, "soil_moisture_accepted_difference", value)


async def test_two_sensors_within_the_farms_accepted_difference_start_the_day():
    """ADR-0064. The reading of 25 % anchors; its neighbour of the same minute reads 27 %."""

    def said(number):
        return {"value": number, "decided_by": "Dr A., report 12"}

    async with _Measured() as live:
        at, alone = _at("18:00").isoformat(), (await live.prior())[0]
        assert alone is not None
        await _reading(live.admin, live.tenant, live.field, observed_at=at, value=27.0)

        async def refusal():
            dr, trace = await live.prior()
            assert (dr is None) is ("refusal" in trace), trace
            said = [n for n in trace["day_notes"] if n.startswith("calibrated_difference")]
            return dr, trace.get("refusal"), said

        apart = (None, "no_sensor_reading:reading_channels_disagree", [])
        unread = (None, "sensor_read_failed:SettingRefused", [])
        assert await refusal() == apart, "no setting: any difference is a disagreement"
        await _accept(live, said(5), farm="fm-another")
        assert await refusal() == apart, "another farm's setting, and the field is on none"
        await farm_of(live.admin, live.tenant, live.field)
        assert await refusal() == apart, "on a farm that set nothing"
        for value, note in (
            (said(2), "2"),  # exactly as far apart as accepted
            (said(1.9), None),
            (said(5), "5"),
            ({}, None),  # unset again
        ):
            await _accept(live, value)
            started = (alone, None, [f"calibrated_difference_accepted:{note}"])
            assert await refusal() == (started if note else apart), value
        # What is stored and is no value is not unset: whether they agree is then not known.
        await _accept(live, _NO_VALUE)
        assert await refusal() == unread
        # Alone, the setting had no part in it, and the day does not name it.
        await live.admin.execute(
            "UPDATE soil_observations SET quality_status = 'rejected' WHERE field_id = $1"
            " AND value_json <> '25.0'::jsonb",
            live.field,
        )
        for value in (_NO_VALUE, said(2)):
            await _accept(live, value)
            assert await refusal() == (alone, None, [])


_NO_VALUE = {"value": 900, "decided_by": "typed around the route"}


@pytest.mark.parametrize("before", ["a", "z"])
async def test_of_two_accepted_sensors_the_lower_one_starts_the_day(before):
    """Whatever their ids are; the reading of the field itself (25 %) is named ``obs-…``."""
    async with _Measured() as live:
        at = _at("18:00").isoformat()
        await _accept(live, {"value": 2, "decided_by": "Dr A., report 12"})
        alone = (await live.prior())[0]
        for value, started in ((27.0, alone), (24.0, None)):
            other = f"{before}-{uuid.uuid4().hex}"
            await _reading(
                live.admin,
                live.tenant,
                live.field,
                observed_at=at,
                value=value,
                observation_id=other,
            )
            dr, trace = await live.prior()
            assert trace["used"], trace
            if started is None:
                assert dr > alone and trace["raw_vwc_pct"] == 24.0
            else:
                assert dr == started and trace["raw_vwc_pct"] == 25.0
            await live.admin.execute(
                "UPDATE soil_observations SET quality_status = 'rejected'"
                " WHERE observation_id = $1",
                other,
            )


@pytest.mark.parametrize("accepted", [None, 5])
async def test_a_lower_probe_without_a_calibration_does_not_stand_before_the_calibrated(accepted):
    """The raw indexes of two sources do not compare, so the setting does not order them."""
    async with _Measured() as live:
        if accepted:
            await _accept(live, {"value": accepted, "decided_by": "Dr A., report 12"})
        await _reading(
            live.admin,
            live.tenant,
            live.field,
            observed_at=_at("18:00").isoformat(),
            value=5.0,
            source_id="probe-9",
            observation_id=f"a-{uuid.uuid4().hex}",
        )
        assert await _anchored(live) == _ANCHORS


_CALIBRATED = ("m", 25.0, "probe-7", "18:00", "uncalibrated", (10, 30))


@pytest.mark.parametrize(
    ("accepted", "others", "anchors"),
    [
        # Of two sources at one instant the higher id comes first, as before the setting. What is
        # refused, or older, does not lift the source it belongs to.
        (None, [("a", 5.0, "probe-9", "18:00", "uncalibrated", (10, 30))], True),
        (None, [("p", 5.0, "probe-9", "18:00", "uncalibrated", (10, 30))], False),
        (
            None,
            [
                ("p", 5.0, "probe-9", "18:00", "uncalibrated", (10, 30)),
                ("z", 25.0, "probe-7", "18:00", "rejected", (10, 30)),
            ],
            False,
        ),
        (
            None,
            [
                ("p", 5.0, "probe-9", "18:00", "uncalibrated", (10, 30)),
                ("z", 25.0, "probe-7", "17:00", "uncalibrated", (10, 30)),
            ],
            False,
        ),
        # The setting is about one depth: the drier layer below does not stand for this one.
        (5, [("a", 5.0, "probe-7", "18:00", "uncalibrated", (40, 60))], True),
    ],
)
async def test_which_reading_is_looked_at_first(accepted, others, anchors):
    async with _Measured() as live:
        await live.admin.execute("DELETE FROM soil_observations WHERE field_id = $1", live.field)
        if accepted:
            await _accept(live, {"value": accepted, "decided_by": "Dr A., report 12"})
        for name, value, source, clock, quality, depth in (_CALIBRATED, *others):
            key = await _reading(
                live.admin,
                live.tenant,
                live.field,
                observed_at=_at(clock).isoformat(),
                value=value,
                source_id=source,
                quality=quality,
                observation_id=f"{name}-{uuid.uuid4().hex}",
            )
            await live.admin.execute(
                "UPDATE soil_observations SET depth_from_cm = $2, depth_to_cm = $3"
                " WHERE observation_id = $1",
                key,
                *depth,
            )
        assert (await _anchored(live))[0] is anchors


async def test_an_older_reading_does_not_stand_in_for_two_nobody_could_compare():
    """Under the strict rule the pair of 18:00 is out and 17:00 starts the day; under a setting the
    pair may start it. Which of the two holds is not known while the setting is no value."""
    async with _Measured(reading="17:00") as live:
        for value in (25.0, 27.0):
            await _reading(
                live.admin,
                live.tenant,
                live.field,
                observed_at=_at("18:00").isoformat(),
                value=value,
            )
        assert await _anchored(live) == _ANCHORS
        await _accept(live, _NO_VALUE)
        assert (await live.prior())[1]["refusal"] == "sensor_read_failed:SettingRefused"


async def _still_begins(live, trace):
    """What the evidence says now of a stored day that began with ``trace``."""
    row = {
        "ledger_date": LEDGER_DAY,
        "decision": "auto:prior_depletion_from_calibrated_sensor;" + ";".join(trace["day_notes"]),
    }

    async def reconcile(conn):
        return await _module().withdrawn_anchors(
            conn, tenant_id=live.tenant, field_id=live.field, ledger_tz=TZ, rows=[row]
        )

    return (await live.as_app(reconcile))[LEDGER_DAY]


async def test_a_stored_start_names_its_difference_in_full():
    """Rounded to six digits, the note refused the very reading that it had accepted."""
    async with _Measured() as live:
        farm = await farm_of(live.admin, live.tenant, live.field)
        await _accept(live, {"value": 2.123454, "decided_by": "Dr A., report 12"}, farm=farm)
        at = _at("18:00").isoformat()
        await _reading(live.admin, live.tenant, live.field, observed_at=at, value=27.123454)
        dr, trace = await live.prior()
        assert dr == 57.0 and "calibrated_difference_accepted:2.123454" in trace["day_notes"]
        await _accept(live, {}, farm=farm)
        assert await _still_begins(live, trace) == (None, False, False)


async def test_a_stored_start_outlives_a_change_of_the_accepted_difference(monkeypatch):
    """ADR-0064: a changed value counts from the next water day. A stored one keeps the difference
    it was made with, and a setting that cannot be read is no evidence against it."""

    def said(number):
        return {"value": number, "decided_by": "Dr A., report 12"}

    kept, unread = (None, False, False), (None, False, True)
    disagree = ("no_sensor_reading:reading_channels_disagree", False, False)
    async with _Measured() as live:
        dr, single = await live.prior()
        assert dr == 57.0
        assert await _still_begins(live, single) == kept
        await _accept(live, _NO_VALUE)
        assert await _still_begins(live, single) == kept, "no other sensor: the setting has no part"

        await _accept(live, said(2))
        at = _at("18:00").isoformat()
        await _reading(live.admin, live.tenant, live.field, observed_at=at, value=27.0)
        dr, trace = await live.prior()
        assert dr == 57.0 and "calibrated_difference_accepted:2" in trace["day_notes"]
        for value, of_the_single in (
            (said(2), kept),
            (said(1), disagree),
            ({}, disagree),
            (_NO_VALUE, unread),
        ):
            await _accept(live, value)
            assert await _still_begins(live, trace) == kept, value
            # The other sensor came after this one had begun its day: as before the setting.
            assert await _still_begins(live, single) == of_the_single, value

        await _accept(live, said(2))
        from shared.agronomy import agronomic_settings

        with monkeypatch.context() as patched:
            gone = agronomic_settings.SETTINGS_SQL.replace("JOIN settings", "JOIN settings_gone")
            patched.setattr(agronomic_settings, "SETTINGS_SQL", gone)
            assert await _still_begins(live, trace) == kept
            assert await _still_begins(live, single) == unread
            assert (await live.prior())[1]["refusal"].startswith("sensor_read_failed:")

        # Further apart than it was made with is a disagreement still.
        await _reading(live.admin, live.tenant, live.field, observed_at=at, value=29.0)
        assert await _still_begins(live, trace) == disagree
        await _accept(live, said(5))
        assert await _still_begins(live, trace) == kept, "what the farm accepts now counts too"
        # An unread setting hides nothing that the other evidence says.
        await _accept(live, _NO_VALUE)
        await live.admin.execute(
            "UPDATE soil_regional_calibrations SET status = 'draft' WHERE field_id = $1", live.field
        )
        gone = await _still_begins(live, single)
        assert gone.why is not None and "channels" not in gone.why, gone


async def test_a_reading_before_the_stop_names_the_run_that_stopped_last():
    async with _Measured(reading="08:00") as live:
        await live.automatic(_at("06:00"))
        last = await live.automatic(_at("10:00"))
        _dr, trace = await live.prior()
        assert trace["refusal"] == (
            f"no_sensor_reading:reading_not_after_irrigation_stop:as_applied_run:{last['id']}"
        )


async def test_a_reading_dated_after_its_receipt_is_refused():
    async with _Measured(reading="09:00") as live:
        await _reading(
            live.admin,
            live.tenant,
            live.field,
            observed_at=_at("20:00").isoformat(),
            value=5.0,
            received_after=-1,
        )
        assert await _anchored(live) == _ANCHORS  # the sound one of 09:00, not 5.0 at 20:00
        await live.admin.execute(
            "DELETE FROM soil_observations WHERE field_id = $1 AND received_at > observed_at",
            live.field,
        )
        _dr, trace = await live.prior()
        assert trace["refusal"] == "no_sensor_reading:reading_dated_after_its_receipt"


async def test_a_reading_received_the_instant_it_was_taken_anchors():
    async with _Measured() as live:
        await live.admin.execute(
            "UPDATE soil_observations SET received_at = observed_at WHERE field_id = $1",
            live.field,
        )
        assert await _anchored(live) == _ANCHORS


async def test_a_field_without_a_calibration_says_nothing_about_the_sensor():
    async with _Measured() as live:
        await live.admin.execute(
            "DELETE FROM soil_regional_calibrations WHERE field_id = $1", live.field
        )
        dr, trace = await live.prior()
        assert (dr, trace["reason"], trace["day_notes"]) == (None, "no_calibration", [])


@pytest.mark.parametrize(
    "change,reason",
    [
        ("coefficients", "calibration_revision_changed"),
        ("revoked", "calibration_not_approved"),
        ("raw", "observation_revision_changed"),
        ("unchanged", None),
    ],
)
async def test_historical_anchor_revalidates_exact_owner_revision(change, reason):
    async with _Measured() as live:
        dr, trace = await live.prior()
        assert dr == 57.0
        row = {
            "ledger_date": LEDGER_DAY,
            "decision": "auto:prior_depletion_from_calibrated_sensor;"
            + ";".join(trace["day_notes"]),
        }
        if change == "coefficients":
            await live.admin.execute(
                "UPDATE soil_regional_calibrations SET payload = jsonb_set(payload, '{slope}', '1.1') WHERE tenant_id=$1 AND field_id=$2",
                live.tenant,
                live.field,
            )
        elif change == "revoked":
            await live.admin.execute(
                "UPDATE soil_regional_calibrations SET status='draft' WHERE tenant_id=$1 AND field_id=$2",
                live.tenant,
                live.field,
            )
        elif change == "raw":
            await live.admin.execute(
                "UPDATE soil_observations SET value_json='26'::jsonb WHERE tenant_id=$1::uuid AND field_id=$2",
                live.tenant,
                live.field,
            )

        async def reconcile(conn):
            return await _module().withdrawn_anchors(
                conn, tenant_id=live.tenant, field_id=live.field, ledger_tz=TZ, rows=[row]
            )

        result = await live.as_app(reconcile)
        assert result[LEDGER_DAY].why == reason
        assert not result[LEDGER_DAY].unread
        start = _module().measured_start(row)
        assert start.calibration_id == trace["calibration_id"]
        assert len(start.calibration_revision) == len(start.observation_revision) == 64


async def test_historical_anchor_without_revision_is_not_retroactively_verified():
    async with _Measured() as live:
        dr, trace = await live.prior()
        assert dr == 57.0
        row = {
            "ledger_date": LEDGER_DAY,
            "decision": "auto:prior_depletion_from_calibrated_sensor;" + trace["day_notes"][0],
        }

        async def reconcile(conn):
            return await _module().withdrawn_anchors(
                conn, tenant_id=live.tenant, field_id=live.field, ledger_tz=TZ, rows=[row]
            )

        result = await live.as_app(reconcile)
        assert result[LEDGER_DAY].unread and result[LEDGER_DAY].why is None


async def test_a_day_whose_start_went_says_when_the_water_could_not_be_read(monkeypatch):
    async with _Measured() as live:
        row = {
            "ledger_date": LEDGER_DAY,
            "decision": "auto:calibrated_sensor_anchor_withdrawn:57.0:irrigation_after_reading",
        }
        assert _module().measured_start(row) is None

        async def reconcile(conn):
            return await _module().withdrawn_anchors(
                conn, tenant_id=live.tenant, field_id=live.field, ledger_tz=TZ, rows=[row]
            )

        assert (await live.as_app(reconcile))[LEDGER_DAY] == (None, False, False)
        # The table of the farm's own irrigation is gone; the other two still answer.
        sql = _module().YESTERDAY_FARM_IRRIGATION_SQL
        assert "farm_operation_ledger" in sql
        monkeypatch.setattr(
            _module(),
            "YESTERDAY_FARM_IRRIGATION_SQL",
            sql.replace("farm_operation_ledger", "farm_operation_ledger_gone"),
        )
        assert (await live.as_app(reconcile))[LEDGER_DAY] == (None, False, True)


async def test_failed_historical_water_owner_read_is_not_a_verified_anchor(monkeypatch):
    """... and does not keep the anchor of the next day from being looked at."""
    async with _Measured() as live:
        dr, trace = await live.prior()
        assert dr == 57.0
        row = {
            "ledger_date": LEDGER_DAY,
            "decision": "auto:prior_depletion_from_calibrated_sensor;"
            + ";".join(trace["day_notes"]),
        }
        fails = f"1 / (CASE WHEN $3::date = '{LEDGER_DAY}' THEN 0 ELSE 1 END)"
        monkeypatch.setattr(
            _module(),
            "YESTERDAY_BOOKED_WATER_SQL",
            f"WITH asked AS MATERIALIZED ({_module().YESTERDAY_BOOKED_WATER_SQL.strip()})"
            f" SELECT asked.* FROM (SELECT {fails} AS one) q LEFT JOIN asked ON one = 1",
        )
        # The next day names a calibration that is not there, which only a look at it can say.
        after = {
            "ledger_date": LEDGER_DAY + timedelta(days=1),
            "decision": row["decision"].replace(trace["calibration_id"], "smc_gone"),
        }

        async def reconcile(conn):
            return await _module().withdrawn_anchors(
                conn, tenant_id=live.tenant, field_id=live.field, ledger_tz=TZ, rows=[row, after]
            )

        result = await live.as_app(reconcile)
        assert result[LEDGER_DAY].unread and result[LEDGER_DAY].why is None
        assert result[after["ledger_date"]].why is not None, result
