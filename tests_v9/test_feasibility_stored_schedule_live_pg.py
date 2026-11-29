"""Feasibility derives annual quantities from a STORED hourly schedule, under RLS.

The chain this certifies: a schedule the platform solved and persisted
(``hourly_irrigation_mpc_schedules``, v179, written by the real orchestrator writer)
is referenced in a lifecycle scenario by its ``schedule_digest`` only; the economics
route's reader (``load_stored_mpc_schedules``) returns that record for its tenant, the
derivation uses it with custody ``stored_tenant_record``, and another tenant cannot
resolve the same digest.

Measured through a NOSUPERUSER / NOBYPASSRLS role inside one transaction with
``app.current_tenant`` set (the shape ``tenant_connection`` gives the route). Everything
is rolled back at the end; nothing is left in the database and nothing executes irrigation.

Run: ``TEST_DATABASE_URL=<restricted role DSN> pytest -m integration <this file>``. CI runs
it as ``sahool_app_test`` with ``FEASIBILITY_STORED_SCHEDULE_CERTIFICATION_REQUIRED=1``,
where a missing driver, a missing DSN or a privileged role is a failure, not a skip.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))

pytestmark = [pytest.mark.integration, pytest.mark.security]

CERTIFICATION_REQUIRED = os.getenv("FEASIBILITY_STORED_SCHEDULE_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
except ImportError:
    if CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg", reason="asyncpg is not installed")

_DSN = os.getenv("TEST_DATABASE_URL") or ""
if CERTIFICATION_REQUIRED and not _DSN:
    raise RuntimeError(
        "FEASIBILITY_STORED_SCHEDULE_CERTIFICATION_REQUIRED=1 needs TEST_DATABASE_URL"
    )
pytestmark.append(
    pytest.mark.skipif(not _DSN, reason="needs TEST_DATABASE_URL (a restricted application role)")
)

_TENANT_A = "aaaaaaaa-0000-4000-8000-0000000fea5a"
_TENANT_B = "bbbbbbbb-0000-4000-8000-0000000fea5b"
_START = datetime(2026, 7, 13, 6, tzinfo=UTC)


def _solved_schedule() -> dict:
    from api.hourly_energy_aware_irrigation_mpc import solve_hourly_energy_aware_mpc

    schedule = solve_hourly_energy_aware_mpc(
        tenant_id=_TENANT_A,
        field_id="field-feasibility",
        season_id="season-feasibility",
        canonical_water_state={
            "operational_eligible": True,
            "taw_mm": 120.0,
            "raw_mm": 60.0,
            "depletion_mm": 70.0,
            "water_state_digest": "a" * 64,
            "weather_snapshot_digest": "b" * 64,
            "soil_profile_digest": "c" * 64,
            "season_state_digest": "d" * 64,
        },
        irrigation_capability={
            "status": "verified",
            "maximum_flow_lps": 50.0,
            "maximum_daily_depth_mm": 15.0,
            "maximum_safe_depth_mm_event": 10.0,
            "specific_energy_kwh_m3": 0.3,
            "irrigation_capability_digest": "e" * 64,
        },
        commissioning_gate={
            "status": "executable",
            "execution_allowed": True,
            "executability_digest": "f" * 64,
        },
        hourly_forecast=[
            {
                "hour": (_START + timedelta(hours=i)).isoformat(),
                "etc_mm": 0.2,
                "effective_rain_mm": 0.0,
                "maximum_available_power_kw": 100.0,
                "maximum_starting_kva": 100.0,
                "energy_cost_per_kwh": 0.2,
                "renewable_fraction": 0.5,
                "energy_window_digest": str(i % 10) * 64,
            }
            for i in range(24)
        ],
        area_ha=50.0,
    ).to_dict()
    assert schedule["scheduled_volume_m3"] > 0
    return schedule


def _scenario_referencing(digest: str) -> dict:
    def option(kind, capital, price, **quantities):
        return {
            "source": kind,
            "source_ref": "synthetic quote",
            "boq": [
                {
                    "item": "equipment",
                    "unit": "set",
                    "quantity": 1,
                    "unit_price": capital,
                    "service_life_years": 10,
                }
            ],
            "annual_maintenance": 10,
            "energy_price_per_kwh": price,
            **quantities,
        }

    stored_reference = {
        "method": "representative_period_scaling.v1",
        "periods": [
            {
                "source_kind": "hourly_energy_aware_mpc",
                "source_digest": digest,
                "source_ref": "stored summer schedule",
                "represented_hours_per_year": 2160,
            }
        ],
    }
    return {
        "currency": "YER",
        "horizon_years": 2,
        "discount_rate": 0,
        "baseline": "grid",
        "options": [
            option("grid", 100, 2, derived_from=stored_reference),
            option("diesel", 200, 3, annual_delivered_m3=1000, annual_energy_kwh=100),
            option("solar", 400, 0, annual_delivered_m3=1000, annual_energy_kwh=100),
        ],
    }


async def test_stored_schedule_resolves_for_its_tenant_only():
    import api.main  # noqa: F401 — main first: it registers the routers it imports last
    from api.feasibility_models import LifecycleScenario
    from api.irrigation_runtime_orchestrator import _persist_schedule
    from api.routers.economics import load_stored_mpc_schedules

    conn = await asyncpg.connect(_DSN)
    try:
        role = await conn.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        if role["rolsuper"] or role["rolbypassrls"]:
            message = "the RLS half needs a NOSUPERUSER NOBYPASSRLS role in TEST_DATABASE_URL"
            if CERTIFICATION_REQUIRED:
                pytest.fail(message)
            pytest.skip(message)
        transaction = conn.transaction()
        await transaction.start()
        try:
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", _TENANT_A)
            schedule = _solved_schedule()
            digest = schedule["schedule_digest"]
            await _persist_schedule(conn, schedule)

            stored = await load_stored_mpc_schedules(
                conn, tenant_id=_TENANT_A, digests=[digest, "0" * 64]
            )
            assert list(stored) == [digest]
            assert stored[digest] == json.loads(json.dumps(schedule, default=str))

            scenario = LifecycleScenario.model_validate(_scenario_referencing(digest))
            assert scenario.stored_schedule_digests() == [digest]
            scenario.attach_stored_schedules(stored)
            grid = scenario.evaluate()["options"][0]
            period = grid["quantity_provenance"]["derivation"]["periods"][0]
            assert period["source_custody"] == "stored_tenant_record"
            assert period["source_digest"] == digest
            # Storage-corrected net demand: 24 h × 0.2 mm/h over 50 ha at 0.3 kWh/m³.
            assert grid["assumptions"]["annual_energy_kwh"] == pytest.approx(
                4.8 * 500 * 0.3 * 2160 / 24
            )

            # Another tenant's context cannot see the record, whichever tenant it names.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", _TENANT_B)
            assert (
                await load_stored_mpc_schedules(conn, tenant_id=_TENANT_B, digests=[digest]) == {}
            )
            assert (
                await load_stored_mpc_schedules(conn, tenant_id=_TENANT_A, digests=[digest]) == {}
            )
            other = LifecycleScenario.model_validate(_scenario_referencing(digest))
            with pytest.raises(ValueError, match="no stored schedule"):
                other.attach_stored_schedules({})
        finally:
            await transaction.rollback()
    finally:
        await conn.close()
