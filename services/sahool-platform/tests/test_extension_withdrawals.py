"""Reconcile full withdrawal periods. Live tests use temp tables or rollback-only migrated data."""

import json
import os
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from api import task_irrigation_observations as withdrawals
from core.impact_measurement import ImpactStudy
from test_extension_observations import meter_evidence, seed_extension_observations

_NOW = datetime(2026, 9, 15, 23, tzinfo=UTC)
_SCOPE = dict(tenant_id=str(UUID(int=1)), field_id="f1", season_id="s1")


def _study(ref, volume=92):
    def observation(field, season, current):
        return dict(
            tenant_id=_SCOPE["tenant_id"],
            field_id=field,
            season_id=season,
            period_id="after" if current else "before",
            evidence_id="ev-" + season,
            crop_id="wheat",
            soil_class="loam",
            irrigation_method="drip",
            observed_at=_NOW if current else _NOW.replace(year=2025),
            area_ha=2,
            yield_kg=3000,
        )

    return ImpactStudy(
        baseline=observation("f1", "s0", False),
        current=observation("f1", "s1", True) | dict(meter_ref=ref, metered_m3=volume),
        control_baseline=observation("f2", "x0", False),
        control=observation("f2", "x1", True),
    )


@pytest.mark.unit
def test_ref_canonical_nonempty_and_duplicate_free():
    a, b = uuid4(), uuid4()
    assert withdrawals.meter_bundle_ref([a]) == str(a)
    assert withdrawals.meter_bundle_ref([a, b]) == withdrawals.meter_bundle_ref([b, a.hex])
    for ids in ([], [a, a.hex]):
        with pytest.raises(ValueError):
            withdrawals.meter_bundle_ref(ids)


@pytest.mark.unit
@pytest.mark.parametrize("error", [None, "sum", "overlap", "digest", "mismatch", "partial"])
async def test_two_run_aggregate(monkeypatch, error):
    a, b = uuid4(), uuid4()
    conn = AsyncMock()
    conn.fetchrow.return_value = {"run_ids": [b, a], "manual": False}

    async def resolve(db, obs, **scope):
        assert scope == {**_SCOPE, "now": _NOW}
        if obs.run_id == a and error == "partial":
            raise ValueError("unreconciled")
        hours = 1 if obs.run_id == a or error == "overlap" else 2
        start = _NOW - timedelta(hours=hours)
        return dict(
            meter_ref=str(a if error == "mismatch" else obs.run_id),
            as_applied_digest=str(a if error == "digest" else obs.run_id),
            meter_start_at=start.isoformat(),
            meter_end_at=(start + timedelta(minutes=30)).isoformat(),
            metered_m3=46.0,
        )

    monkeypatch.setattr(withdrawals, "resolve_observation", resolve)
    report = _study(withdrawals.meter_bundle_ref([a, b]), 46 if error == "sum" else 92)
    if error:
        with pytest.raises(ValueError):
            await withdrawals.validate_withdrawals(conn, report, now=_NOW)
    else:
        await withdrawals.validate_withdrawals(conn, report, now=_NOW)


@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get("DOK_TEST_DSN"), reason="requires PostgreSQL")
async def test_live_meter_run_must_cover_the_period():
    import asyncpg

    conn = await asyncpg.connect(os.environ["DOK_TEST_DSN"])
    try:
        sources = await seed_extension_observations(conn, **_SCOPE, now=_NOW)
        ref = sources["flow_meter"]["run_id"]
        report = _study(ref)
        manual = """INSERT INTO pg_temp.irrigation_manual_executions
                  VALUES ($1,'f1','s1','stopped',$2,$2)"""
        await conn.execute(manual, uuid4(), _NOW)
        # Another field, another season, and an irrigation nobody ever started.
        for field, season, state in (
            ("f2", "s1", "stopped"),
            ("f1", "s0", "stopped"),
            ("f1", "s1", "planned"),
        ):
            await conn.execute(
                "INSERT INTO pg_temp.irrigation_manual_executions VALUES ($1,$2,$3,$4)",
                _SCOPE["tenant_id"],
                field,
                season,
                state,
            )
        for field, season in (("f2", "s1"), ("f1", "s0")):
            await conn.execute(
                """INSERT INTO pg_temp.as_applied_irrigation_runs (id,tenant_id,field_id,season_id)
                   VALUES ($1,$2,$3,$4)""",
                uuid4(),
                _SCOPE["tenant_id"],
                field,
                season,
            )
        await withdrawals.validate_withdrawals(conn, report, now=_NOW)
        with pytest.raises(ValueError, match="total_mismatch"):
            await withdrawals.validate_withdrawals(conn, _study(ref, 91), now=_NOW)
        await conn.execute(manual, _SCOPE["tenant_id"], _NOW)
        with pytest.raises(ValueError, match="incomplete_meter_coverage"):
            await withdrawals.validate_withdrawals(conn, report, now=_NOW)
        await conn.execute("DELETE FROM pg_temp.irrigation_manual_executions")
        await conn.execute(
            """INSERT INTO pg_temp.as_applied_irrigation_runs (id,tenant_id,field_id,season_id)
                              VALUES ($1,$2,'f1','s1')""",
            uuid4(),
            _SCOPE["tenant_id"],
        )
        with pytest.raises(ValueError, match="bundle_mismatch"):
            await withdrawals.validate_withdrawals(conn, report, now=_NOW)
    finally:
        await conn.close()


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("DOK_LIVE_MIGRATED") != "1", reason="isolated migrated PostgreSQL required"
)
async def test_migrated_meter_evidence_under_tenant_role():
    """Exercise the production relations, their column types and RLS (roll back even on success)."""
    import asyncpg
    from api.irrigation_closed_loop_runtime import _insert_truth

    tenant = str(uuid4())
    suffix = uuid4().hex[:12]
    role, farm, field, season = (
        prefix + suffix for prefix in ("meter_", "farm", "field", "season")
    )
    run = str(uuid4())
    scope = dict(tenant_id=tenant, field_id=field, season_id=season)
    period = _study(run).current.model_copy(update=scope)
    conn = await asyncpg.connect(os.environ["DOK_TEST_DSN"])
    tx = conn.transaction()
    try:
        await tx.start()
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await conn.execute(f"CREATE ROLE {role} NOLOGIN NOSUPERUSER NOBYPASSRLS")
        await conn.execute(f"""GRANT SELECT ON fields,farms,seasons,as_applied_irrigation_runs,
            irrigation_manual_executions,irrigation_manual_execution_events,
            irrigation_manual_ledger_reconciliations,irrigation_water_ledger_reconciliations,
            canonical_as_applied_irrigation_truths,as_applied_irrigation_receipts,
            as_applied_irrigation_observations TO {role}""")
        await conn.execute(
            "INSERT INTO farms(farm_id,name,tenant_id,timezone) VALUES($1,'synthetic',$2,'Asia/Aden')",
            farm,
            tenant,
        )
        await conn.execute(
            """INSERT INTO fields(tenant_id,field_id,farm_id,name,area_ha,soil_type,crop)
                    VALUES($1,$2,$3,$2,2,'loam','wheat')""",
            tenant,
            field,
            farm,
        )
        await conn.execute(
            """INSERT INTO seasons(tenant_id,field_id,season_id,status,irrigation_type,crops,sowing_date,season_end)
                   VALUES($1,$2,$3,'active','drip','["wheat"]',$4::date-10,$4::date+10)""",
            tenant,
            field,
            season,
            _NOW.date(),
        )
        await conn.execute(f"SET LOCAL ROLE {role}")
        with pytest.raises(ValueError, match="distinct_meter_runs_required"):
            await withdrawals.validate_periods(conn, [period], now=_NOW)
        await conn.execute("RESET ROLE")
        plan, receipts, readings, truth = meter_evidence(**scope, now=_NOW)
        await conn.execute(
            """INSERT INTO as_applied_irrigation_runs SELECT * FROM
                    jsonb_populate_record(NULL::as_applied_irrigation_runs,$1::jsonb)""",
            json.dumps(
                dict(asdict(plan), id=run, actuator_device_id="valve", created_at=_NOW.isoformat())
            ),
        )

        def sources(records):
            return json.dumps(
                [
                    dict(asdict(record), id=str(uuid4()), run_id=run, created_at=_NOW.isoformat())
                    for record in records
                ]
            )

        await conn.execute(
            """INSERT INTO as_applied_irrigation_receipts SELECT * FROM
                    jsonb_populate_recordset(NULL::as_applied_irrigation_receipts,$1::jsonb)""",
            sources(receipts),
        )
        await conn.execute(
            """INSERT INTO as_applied_irrigation_observations SELECT * FROM
                    jsonb_populate_recordset(NULL::as_applied_irrigation_observations,$1::jsonb)""",
            sources(readings),
        )
        await _insert_truth(conn, run, truth)
        await conn.execute(
            """INSERT INTO irrigation_water_ledger_reconciliations(
                tenant_id,run_id,field_id,season_id,execution_plan_id,as_applied_digest,
                ledger_event_digest,ledger_date,applied_depth_mm,applied_volume_m3,status,payload)
            VALUES($1,$2,$3,$4,'ep',$5,repeat('b',64),$6,4.6,92.0,'reconciled','{}')""",
            tenant,
            run,
            field,
            season,
            truth.as_applied_digest,
            _NOW.date(),
        )
        await conn.execute(f"SET LOCAL ROLE {role}")
        await withdrawals.validate_periods(conn, [period], now=_NOW)
        with pytest.raises(ValueError, match="meter_bundle_mismatch"):
            await withdrawals.validate_periods(
                conn, [period.model_copy(update={"meter_ref": str(uuid4())})], now=_NOW
            )
        await conn.execute("RESET ROLE")
        manual = await _settle_manual_pair(conn, scope)
        await conn.execute(f"SET LOCAL ROLE {role}")
        with pytest.raises(ValueError, match="meter_bundle_mismatch"):
            await withdrawals.validate_periods(conn, [period], now=_NOW)
        mixed = period.model_copy(
            update={
                "meter_ref": withdrawals.meter_bundle_ref([manual, run]),
                "metered_m3": 112,
            }
        )
        await withdrawals.validate_periods(conn, [mixed], now=_NOW)
        # A valid execution digest cannot authorize a contradictory ledger amount.
        settled = await conn.fetchrow(
            withdrawals._MANUAL_METER_SQL, tenant, field, season, manual, _NOW
        )
        assert withdrawals._manual_meter(settled)["metered_m3"] == 20
        with pytest.raises(ValueError, match="inconsistent_manual_meter_evidence"):
            withdrawals._manual_meter(dict(settled, applied_volume_m3=21))
        earlier = mixed.model_copy(update={"observed_at": _NOW - timedelta(seconds=1)})
        with pytest.raises(ValueError, match="incomplete_meter_coverage"):
            await withdrawals.validate_periods(conn, [earlier], now=_NOW)
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(uuid4()))
        with pytest.raises(ValueError, match="distinct_meter_runs_required"):
            await withdrawals.validate_periods(conn, [period], now=_NOW)
    finally:
        await tx.rollback()
        await conn.close()


async def _settle_manual_pair(conn, scope):
    """Continue a stopped execution through the owner's review and ledger bridge."""
    from types import SimpleNamespace

    from api.irrigation_manual_execution import (
        ManualExecutionConfirmation,
        derive_manual_as_applied,
        recommendation_from_execution,
        store_manual_confirmation,
        store_manual_verification,
    )
    from api.irrigation_manual_ledger_bridge import (
        ManualVerificationInput,
        build_manual_water_ledger_event,
        verify_manual_as_applied,
    )

    tenant = scope["tenant_id"]
    run = str(uuid4())
    await conn.execute(
        """INSERT INTO irrigation_manual_execution_sources
            (tenant_id,execution_plan_id,decision_id,review_id,candidate_lineage_id,field_id,season_id,
             system_id,target_depth_mm,target_volume_m3,valid_from,valid_until,water_truth_digest,
             plan_digest,source_payload,created_by)
        VALUES ($1,'manual','dec','review','lineage',$2,$3,'sys',1,20,
                $4::timestamptz-interval '4 hours',$4,repeat('a',64),repeat('b',64),'{}','creator')""",
        tenant,
        scope["field_id"],
        scope["season_id"],
        _NOW,
    )
    row = await conn.fetchrow(
        """INSERT INTO irrigation_manual_executions
            (execution_id,tenant_id,execution_plan_id,decision_id,field_id,season_id,system_id,
             target_depth_mm,target_volume_m3,valid_from,valid_until,water_truth_digest,plan_digest,
             created_by,recommendation_id,recommendation_digest,execution_mode,state,idempotency_key,
             approved_at,started_at,stopped_at)
        SELECT $1,tenant_id,execution_plan_id,decision_id,field_id,season_id,system_id,target_depth_mm,
               target_volume_m3,valid_from,valid_until,water_truth_digest,plan_digest,created_by,
               'rec',plan_digest,'manual_measured','stopped','key',valid_from,
               valid_until-interval '3 hours',valid_until-interval '2 hours'
          FROM irrigation_manual_execution_sources WHERE tenant_id=$2 AND execution_plan_id='manual'
        RETURNING *""",
        run,
        tenant,
    )
    reading = ManualExecutionConfirmation(
        started_at=row["started_at"],
        stopped_at=row["stopped_at"],
        completion_ratio=1,
        meter_start_m3=81,
        meter_end_m3=101,
        evidence_digests=["c" * 64],
    )
    applied = derive_manual_as_applied(recommendation_from_execution(row), reading)
    operator = SimpleNamespace(tenant_id=tenant, user_id="operator")
    await store_manual_confirmation(conn, operator, run, reading, applied, {}, None)
    request = ManualVerificationInput(
        as_applied_digest=applied.as_applied_digest,
        reviewer_id="reviewer",
        reviewed_at=_NOW - timedelta(minutes=90),
        evidence_digests=reading.evidence_digests,
        volume_verified=True,
        timing_verified=True,
        field_verified=True,
    )
    verification = verify_manual_as_applied(
        execution_id=run,
        stored_as_applied=applied.model_dump(),
        stored_as_applied_digest=applied.as_applied_digest,
        execution_mode=row["execution_mode"],
        confirmation=reading.model_dump(),
        request=request,
    )
    reviewer = SimpleNamespace(tenant_id=tenant, user_id=request.reviewer_id)
    await store_manual_verification(conn, reviewer, run, request, verification)
    event = build_manual_water_ledger_event(
        execution={
            **row,
            "state": "verified",
            "ledger_eligible": True,
            "as_applied": applied.model_dump(),
            "as_applied_digest": applied.as_applied_digest,
            "confirmation": reading.model_dump(),
        },
        verification_digest=verification.verification_digest,
    )
    await conn.execute(
        """INSERT INTO irrigation_manual_ledger_reconciliations
             (tenant_id,execution_id,field_id,season_id,ledger_date,applied_depth_mm,applied_volume_m3,
              as_applied_digest,verification_digest,ledger_event_digest,payload,reconciled_by,reconciled_at)
           SELECT tenant_id,execution_id,field_id,season_id,$2,1,20,as_applied_digest,
                  verification_digest,$3,'{"ledger_booked":true}','accountant',$4
             FROM irrigation_manual_executions WHERE execution_id=$1""",
        run,
        _NOW.date(),
        event.ledger_event_digest,
        _NOW,
    )
    await conn.execute(
        """UPDATE irrigation_manual_executions SET state='reconciled', reconciled_at=$2,
             ledger_event_digest=$3 WHERE execution_id=$1""",
        run,
        _NOW,
        event.ledger_event_digest,
    )
    return run
