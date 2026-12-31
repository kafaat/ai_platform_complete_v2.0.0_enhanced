"""Shared battery authority: exact receipt math and actual v352 PostgreSQL lane."""

import asyncio
import copy
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from api import irrigation_authoritative_reservation as authority
from api import persisted_canonical_repositories as repo
from api.canonical_energy_microgrid_capability import (
    build_canonical_energy_microgrid_capability,
    reproduce_shared_battery_recommendation,
)
from test_irrigation_bms_owner_contract import _owner_row, _scope, _signed


@pytest.fixture
def expired_hold():
    now = datetime.now(UTC)
    scope = {
        "tenant_id": "tenant",
        "project_id": "project",
        "field_id": "field",
        "season_id": "season",
        "energy_system_id": "system",
        "battery_id": "battery",
        "physical_identity_digest": "a" * 64,
    }
    receipt = dict(
        **scope,
        status="held",
        execution_allowed=False,
        recommendation_only=True,
        idempotency_key="once",
        reserved_micro_kwh=1_000_001,
        reserved_kwh=1.000001,
        minimum_off_minutes=60,
        valid_until=now.isoformat(),
        actions=[
            {
                "field_id": "field",
                "season_id": "season",
                "request_id": "request",
                "runtime_minutes": 1,
                "hour": (now - timedelta(hours=1)).isoformat(),
                "required_load_ids": ["pump"],
                "battery_energy_kwh": 1.000001,
            }
        ],
    )
    receipt["reservation_digest"] = authority._energy_hold_digest(receipt)
    return scope, receipt


@pytest.mark.unit
def test_exact_receipt_accounting_includes_expired_charges_and_rejects_mutation(expired_hold):
    scope, receipt = expired_hold
    assert authority._energy_hold_validate_ledger({"once": receipt}, scope) == 1_000_001
    with pytest.raises(authority.SharedBatteryReservationUnavailable):
        authority._energy_hold_validate_ledger({"once": {**receipt, "reserved_kwh": 0}}, scope)
    with pytest.raises(authority.SharedBatteryReservationUnavailable):
        authority._energy_hold_validate_ledger({"once": receipt}, {**scope, "field_id": "other"})
    with pytest.raises(authority.SharedBatteryReservationUnavailable):
        authority._energy_hold_units(0.0000009)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_shared_battery_does_not_access_db_without_fixed_owner_routines(monkeypatch):
    monkeypatch.setenv("SAHOOL_OWNER_CALLS", "required")
    row = _owner_row(datetime.now(UTC))
    scope = {
        **_scope(row),
        "battery_id": row["battery_id"],
        "field_id": "field",
        "season_id": "season",
        "energy_capability_digest": "a" * 64,
        "battery_observation_digest": "b" * 64,
    }
    with pytest.raises(
        authority.SharedBatteryReservationUnavailable,
        match="energy_hold_fixed_owner_routines_required",
    ):
        await authority.reserve_shared_battery_energy(
            None,
            **scope,
            idempotency_key="hold-1",
            plan_digest="c" * 64,
            requested_kwh=1,
            valid_until=datetime.now(UTC),
            plan={},
            owner_requests=[],
        )
    assert await authority.read_shared_battery_reservation(None, **scope) is None


_DSN = os.getenv("IRRIGATION_CAPABILITY_DISPOSABLE_PG_DSN")
_REQUIRED = os.getenv("IRRIGATION_SHARED_BATTERY_CERTIFICATION_REQUIRED") == "1"


@pytest.mark.integration
@pytest.mark.security
@pytest.mark.skipif(not _DSN and not _REQUIRED, reason="requires disposable PostgreSQL")
@pytest.mark.asyncio
async def test_live_v352_atomic_hold_scope_refresh_and_rollback():
    if not _DSN:
        pytest.fail(
            "IRRIGATION_CAPABILITY_DISPOSABLE_PG_DSN required for shared battery certification"
        )
    import asyncpg

    schema = "battery_hold_" + uuid4().hex
    role = schema + "_app"
    db = await asyncpg.connect(_DSN)
    peer = None
    root = Path(__file__).resolve().parents[1] / "migrations"
    try:
        await db.execute(
            f"CREATE SCHEMA {schema}; CREATE ROLE {role} NOSUPERUSER NOBYPASSRLS NOINHERIT"
        )
        await db.execute(f"SET search_path TO {schema}, public")
        await db.execute("""
          CREATE TABLE fields (field_id text PRIMARY KEY, tenant_id uuid, farm_id text);
          CREATE TABLE seasons (season_id text PRIMARY KEY, tenant_id uuid, field_id text, status text)
        """)
        for version in (168, 174):
            await db.execute(next(root.glob(f"v{version}_*.sql")).read_text(encoding="utf-8"))
        await db.execute(f"GRANT USAGE ON SCHEMA {schema} TO {role}")
        await db.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema} TO {role}"
        )
        now = await db.fetchval("SELECT clock_timestamp()")
        first = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        row = _owner_row(now)
        obs = row["evidence"]["bms_observation"]
        obs.update(
            valid_until=(first + timedelta(hours=3)).isoformat(),
            maximum_age_seconds=15000,
            available_discharge_energy_kwh=100.0,
        )
        _signed(row)
        tenant, project, system, battery = (
            row[k] for k in ("tenant_id", "project_id", "energy_system_id", "battery_id")
        )
        other_tenant, other_project, other_system = (uuid4() for _ in range(3))
        for t, p, e, field, season in (
            (tenant, project, system, "field", "season"),
            (other_tenant, other_project, other_system, "other-field", "other-season"),
        ):
            await db.execute("INSERT INTO fields VALUES ($1,$2,'farm')", field, t)
            await db.execute("INSERT INTO seasons VALUES ($1,$2,$3,'active')", season, t, field)
            await db.execute(
                "INSERT INTO irrigation_projects(id,tenant_id,field_id,season_id,name) VALUES ($1,$2,$3,$4,'project')",
                p,
                t,
                field,
                season,
            )
            await db.execute(
                "INSERT INTO irrigation_energy_systems(id,tenant_id,project_id,name,system_type) "
                "VALUES ($1,$2,$3,'energy','solar_grid_hybrid')",
                e,
                t,
                p,
            )
        insert = """
          INSERT INTO irrigation_battery_systems(id,tenant_id,energy_system_id,chemistry,
            nominal_energy_kwh,usable_energy_kwh,continuous_power_kw,peak_power_kw,maximum_charge_kw,
            maximum_discharge_kw,minimum_soc_percent,emergency_reserve_percent,live_soc_percent,
            state_of_health_percent,temperature_c,bms_status,measured_at,certification_status,evidence_digest,evidence)
          VALUES ($1,$2,$3,'lifepo4',400,160,80,100,60,70,20,10,70,95,28,'ready',$4,'certified',$5,$6::jsonb)
        """
        await db.execute(
            insert,
            battery,
            tenant,
            system,
            row["measured_at"],
            row["evidence_digest"],
            json.dumps(row["evidence"]),
        )
        load = uuid4()
        await db.execute(
            """
          INSERT INTO irrigation_energy_loads(id,tenant_id,energy_system_id,load_type,rated_kw,
            starting_kva,priority,minimum_runtime_minutes,minimum_off_minutes,certification_status,evidence_digest)
          VALUES ($1,$2,$3,'main_pump',50,60,1,30,30,'certified',$4)
        """,
            load,
            tenant,
            system,
            "b" * 64,
        )

        async def set_scope(conn, t=tenant):
            await conn.execute(f"SET LOCAL ROLE {role}")
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(t))

        async with db.transaction():
            await set_scope(db)
            # Missing v352 returns no receipt, without aborting caller transaction.
            assert (
                await authority.read_shared_battery_reservation(
                    db,
                    **_scope(row),
                    battery_id=battery,
                    field_id="field",
                    season_id="season",
                    energy_capability_digest="a" * 64,
                    battery_observation_digest="b" * 64,
                )
                is None
            )
            assert await db.fetchval("SELECT 1") == 1
        await db.execute(
            (root / "v352_shared_battery_reservation_ledger.sql").read_text(encoding="utf-8")
        )
        # Unique physical identity applies globally, including a different RLS tenant.
        duplicate = copy.deepcopy(row)
        duplicate["evidence"]["bms_observation"].update(
            tenant_id=str(other_tenant),
            project_id=str(other_project),
            exclusive_project_id=str(other_project),
            energy_system_id=str(other_system),
            battery_id=str(uuid4()),
        )
        _signed(duplicate)
        with pytest.raises(asyncpg.UniqueViolationError):
            await db.execute(
                insert,
                uuid4(),
                other_tenant,
                other_system,
                row["measured_at"],
                duplicate["evidence_digest"],
                json.dumps(duplicate["evidence"]),
            )

        async def produce(conn):
            source = await repo.load_certified_battery_observation(conn, **_scope(row))
            loads = await repo.load_certified_energy_loads(conn, **_scope(row))
            product = build_canonical_energy_microgrid_capability(
                tenant_id=str(tenant),
                project_id=str(project),
                system={
                    **source["system_binding"],
                    "certification_status": "certified",
                    "quality": "field_validated",
                    "pv_capacity_kwp": 0,
                    "inverter_continuous_kw": 80,
                    "inverter_peak_kva": 120,
                    "evidence_digest": "c" * 64,
                },
                battery=source["battery"],
                generator=None,
                grid=None,
                loads=loads,
                weather_hours=[
                    {
                        "hour": (first + timedelta(hours=i)).isoformat(),
                        "solar_radiation_w_m2": 0,
                        "temperature_c": 25,
                        "quality": "forecast",
                        "snapshot_digest": f"{i + 1:064x}",
                    }
                    for i in range(2)
                ],
            )
            assert product.operational_eligible
            data = product.to_dict()
            await conn.execute(
                """
              INSERT INTO canonical_energy_capabilities(capability_id,tenant_id,project_id,energy_system_id,
                status,operational_eligible,capability_digest,payload) VALUES ($1,$2,$3,$4,'verified',true,$5,$6::jsonb)
            """,
                str(uuid4()),
                tenant,
                project,
                system,
                data["capability_digest"],
                json.dumps(data),
            )
            return source, data

        async with db.transaction():
            await set_scope(db)
            source, payload = await produce(db)
        requests = [
            {
                "request_id": "pivot-a",
                "tenant_id": str(tenant),
                "project_id": str(project),
                "energy_system_id": str(system),
                "runtime_minutes": 30,
                "priority": 1,
                "eligible_hours": [first.isoformat()],
                "required_load_ids": [str(load)],
            },
            {
                "request_id": "pivot-b",
                "tenant_id": str(tenant),
                "project_id": str(project),
                "energy_system_id": str(system),
                "runtime_minutes": 30,
                "priority": 1,
                "eligible_hours": [(first + timedelta(hours=1)).isoformat()],
                "required_load_ids": [str(load)],
            },
        ]
        plan = reproduce_shared_battery_recommendation(payload, requests, now=now)
        assert plan["status"] == "available" and plan["battery_energy_kwh"] == 50
        read_args = dict(
            **_scope(row),
            battery_id=battery,
            field_id="field",
            season_id="season",
            energy_capability_digest=payload["capability_digest"],
            battery_observation_digest=source["battery_observation_digest"],
        )
        args = dict(
            **read_args,
            plan_digest=plan["plan_digest"],
            requested_kwh=50,
            valid_until=first + timedelta(hours=2),
            plan=plan,
            owner_requests=requests,
        )

        # Defense in depth: direct owner-table append with individually valid
        # 60kWh windows but total 120kWh over a 100kWh observation is refused.
        oversized = {
            **{k: str(v) for k, v in read_args.items()},
            "idempotency_key": "oversized",
            "status": "held",
            "execution_allowed": False,
            "recommendation_only": True,
            "physical_identity_digest": source["physical_identity_digest"],
            "battery_evidence_digest": source["source_observation_digest"],
            "plan_digest": "a" * 64,
            "request_set_digest": "b" * 64,
            "reserved_micro_kwh": 120_000_000,
            "reserved_kwh": 120,
            "minimum_off_minutes": 30,
            "created_at": now.isoformat(),
            "valid_until": (first + timedelta(hours=3)).isoformat(),
            "actions": [
                {
                    "field_id": "field",
                    "season_id": "season",
                    "request_id": f"direct-{i}",
                    "hour": (first + timedelta(hours=i)).isoformat(),
                    "runtime_minutes": 60,
                    "expected_total_power_kw": 60,
                    "battery_energy_kwh": 60,
                    "required_load_ids": [str(load)],
                }
                for i in (0, 2)
            ],
        }
        oversized["reservation_digest"] = authority._energy_hold_digest(oversized)
        with pytest.raises(asyncpg.PostgresError, match="BATTERY_RESERVATION_BUDGET_EXCEEDED"):
            async with db.transaction():
                await set_scope(db)
                await db.execute(
                    "UPDATE irrigation_battery_systems SET shared_energy_reservation_ledger=$1::jsonb WHERE id=$2",
                    json.dumps({"oversized": oversized}),
                    battery,
                )

        async def reserve(conn, key):
            async with conn.transaction():
                await set_scope(conn)
                return await authority.reserve_shared_battery_energy(
                    conn, idempotency_key=key, **args
                )

        peer = await asyncpg.connect(_DSN, server_settings={"search_path": f"{schema}, public"})
        wins = await asyncio.gather(
            reserve(db, "one"), reserve(peer, "two"), return_exceptions=True
        )
        receipts = [v for v in wins if isinstance(v, dict)]
        assert len(receipts) == 1
        loser = next(v for v in wins if not isinstance(v, dict))
        assert isinstance(loser, authority.SharedBatteryReservationUnavailable)
        receipt = receipts[0]
        assert receipt["reserved_micro_kwh"] == 50_000_000 and receipt["execution_allowed"] is False
        assert await reserve(db, receipt["idempotency_key"]) == receipt
        async with db.transaction():
            await set_scope(db)
            assert await authority.read_shared_battery_reservation(db, **read_args) == receipt
            assert (
                await authority.read_shared_battery_reservation(
                    db, **{**read_args, "field_id": "wrong"}
                )
                is None
            )
            assert (
                await authority.read_shared_battery_reservation(
                    db, **read_args, idempotency_key="wrong-key"
                )
                is None
            )
            assert (
                await authority.read_shared_battery_reservation(
                    db, **read_args, now=first + timedelta(hours=2, seconds=1)
                )
                is None
            )
            with pytest.raises(authority.SharedBatteryReservationUnavailable):
                await authority.reserve_shared_battery_energy(
                    db,
                    idempotency_key=receipt["idempotency_key"],
                    **{**args, "requested_kwh": 49},
                )
        async with db.transaction():
            await set_scope(db, other_tenant)
            assert await authority.read_shared_battery_reservation(db, **read_args) is None
        # A refreshed owner observation revokes the old receipt but cannot erase its charge.
        refresh = await db.fetchval("SELECT clock_timestamp()")
        row["measured_at"] = refresh
        obs.update(observed_at=refresh.isoformat(), source_digest="d" * 64)
        _signed(row)
        await db.execute(
            "UPDATE irrigation_battery_systems SET measured_at=$1,evidence_digest=$2,evidence=$3::jsonb WHERE id=$4",
            refresh,
            row["evidence_digest"],
            json.dumps(row["evidence"]),
            battery,
        )
        async with db.transaction():
            await set_scope(db)
            assert await authority.read_shared_battery_reservation(db, **read_args) is None
            with pytest.raises(authority.SharedBatteryReservationUnavailable):
                await authority.reserve_shared_battery_energy(
                    db, idempotency_key="retry-after-refresh", **args
                )
        with pytest.raises(asyncpg.PostgresError, match="BATTERY_RESERVATION_LEDGER_APPEND_ONLY"):
            await db.execute(
                "UPDATE irrigation_battery_systems SET shared_energy_reservation_ledger='{}'::jsonb WHERE id=$1",
                battery,
            )
        with pytest.raises(
            asyncpg.PostgresError, match="BATTERY_PHYSICAL_IDENTITY_OR_HOLD_IMMUTABLE"
        ):
            await db.execute("DELETE FROM irrigation_battery_systems WHERE id=$1", battery)
        assert json.loads(
            await db.fetchval(
                "SELECT shared_energy_reservation_ledger FROM irrigation_battery_systems WHERE id=$1",
                battery,
            )
        ) == {
            receipt["idempotency_key"]: receipt,
        }
        with pytest.raises(asyncpg.PostgresError, match="BATTERY_RESERVATION_LEDGER_NOT_EMPTY"):
            await db.execute(
                (root / "v352_shared_battery_reservation_ledger.down.sql").read_text(
                    encoding="utf-8"
                )
            )
        await db.execute("ROLLBACK")
    finally:
        if peer is not None:
            await peer.close()
        await db.execute("ROLLBACK")
        try:
            await db.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE; DROP ROLE IF EXISTS {role}")
        finally:
            await db.close()


@pytest.mark.unit
def test_historical_cooldown_applies_to_its_own_receipt_only():
    start = datetime(2026, 7, 13, 12, tzinfo=UTC)
    actions = [{"hour": start, "required_load_ids": ["pump"]}]
    profiles = {"pump": {"minimum_off_minutes": 30}}
    ledger = {
        "old": {
            "minimum_off_minutes": 180,
            "actions": [{"hour": start - timedelta(days=1), "runtime_minutes": 60}],
        },
        "recent": {
            "minimum_off_minutes": 60,
            "actions": [{"hour": start - timedelta(minutes=90), "runtime_minutes": 30}],
        },
    }
    assert authority._energy_hold_cooldown(actions, profiles, ledger) == 30
    actions[0]["hour"] -= timedelta(seconds=1)
    with pytest.raises(authority.SharedBatteryReservationUnavailable, match="rest_conflict"):
        authority._energy_hold_cooldown(actions, profiles, ledger)


@pytest.mark.unit
@pytest.mark.parametrize(
    "change,reason",
    [
        ({"minimum_off_minutes": -1}, "invalid_charge"),
        ({"actions": []}, "invalid_actions"),
        ({"valid_until": "2026-07-13T22:00:00"}, "timezone_required"),
        ({"reserved_kwh": True}, "invalid_amount"),
    ],
)
def test_reconstructed_receipt_still_requires_valid_units_and_bounds(expired_hold, change, reason):
    scope, receipt = expired_hold
    receipt.update(change)
    del receipt["reservation_digest"]
    receipt["reservation_digest"] = authority._energy_hold_digest(receipt)
    with pytest.raises(authority.SharedBatteryReservationUnavailable, match=reason):
        authority._energy_hold_validate_ledger({"once": receipt}, scope)


@pytest.mark.unit
@pytest.mark.parametrize(
    "change,reason",
    [
        ({"runtime_minutes": True}, "invalid_action"),
        ({"battery_energy_kwh": 0}, "invalid_action_energy"),
        ({"battery_energy_kwh": 1}, "amount_mismatch"),
    ],
)
def test_ledger_reconciles_action_energy_to_the_micro_kwh(expired_hold, change, reason):
    scope, receipt = expired_hold
    receipt["actions"][0].update(change)
    del receipt["reservation_digest"]
    receipt["reservation_digest"] = authority._energy_hold_digest(receipt)
    with pytest.raises(authority.SharedBatteryReservationUnavailable, match=reason):
        authority._energy_hold_validate_ledger({"once": receipt}, scope)


@pytest.mark.unit
def test_ledger_size_bound_is_checked_before_receipts():
    ledger = {str(i): {} for i in range(authority._SHARED_BATTERY_LIMIT + 1)}
    with pytest.raises(
        authority.SharedBatteryReservationUnavailable, match="energy_hold_ledger_limit"
    ):
        authority._energy_hold_validate_ledger(ledger, {})
