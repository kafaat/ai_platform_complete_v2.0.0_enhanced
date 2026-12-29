"""v344 producer access against disposable PG. Never grants the application login."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import date, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests_v9.test_owner_commands_live_pg import _transaction

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
asyncpg = pytest.importorskip("asyncpg")

TABLES = (
    "farm_operation_ledger",
    "farm_water_records",
    "farm_energy_records",
    "farm_equipment_records",
    "farm_labor_records",
    "farm_input_records",
    "farm_revenue_records",
    "farm_season_budget_lines",
)


@asynccontextmanager
async def ledger_login():
    async with _transaction(admin=True) as db:
        role = "ledger_" + uuid4().hex
        tenant, farm, field, season = (str(uuid4()) for _ in range(4))
        await db.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        await db.execute(
            "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2::uuid,'lab')", farm, tenant
        )
        await db.execute(
            "INSERT INTO fields(field_id,tenant_id,farm_id,name,area_ha) VALUES($1,$2::uuid,$3,'lab',1)",
            field,
            tenant,
            farm,
        )
        await db.execute(
            """INSERT INTO seasons(season_id,tenant_id,field_id,crops,sowing_date,status)
                   VALUES($1,$2::uuid,$3,'["wheat"]',CURRENT_DATE-8,'active')""",
            season,
            tenant,
            field,
        )
        await db.execute(f"CREATE ROLE {role} NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS")
        await db.execute(f"GRANT USAGE ON SCHEMA public TO {role}")
        await db.execute(f"GRANT SELECT ON {','.join(TABLES)} TO {role}")
        await db.execute(f"GRANT sahool_r27_call_platform TO {role}")
        await db.execute(f"SET LOCAL SESSION AUTHORIZATION {role}")
        assert await db.fetchval("SELECT session_user") == role
        for table in TABLES:
            assert not await db.fetchval(
                "SELECT has_any_column_privilege($1::text,'INSERT,UPDATE')", table
            )
        yield db, tenant, farm, field, season, role


async def operation(db, tenant, farm, field, season, identifier):
    from core.farm_ledger_owner import record_farm

    return await record_farm(
        db,
        "operation",
        identifier,
        tenant,
        season,
        None,
        farm,
        field,
        "irrigation",
        date.today(),
        "self",
        None,
        "completed",
        None,
        400,
        "water",
        "YER",
        "control_only",
        "lab",
        None,
    )


async def test_scoped_login_can_submit_all_eight_tables_but_never_write_them():
    from core.farm_ledger_owner import record_farm
    from core.farm_operations_ledger import persist_operation_subrecords

    async with ledger_login() as (db, tenant, farm, field, season, role):
        op = uuid4().hex
        assert await operation(db, tenant, farm, field, season, op) == op
        counts = await persist_operation_subrecords(
            db,
            tenant_id=tenant,
            operation_id=op,
            record_date=date.today(),
            farm_id=farm,
            field_id=field,
            water=SimpleNamespace(
                well_id=None,
                pump_id=None,
                pivot_id=None,
                hours_operated=1,
                water_volume_m3=None,
                measurement_method=None,
                notes=None,
            ),
            energy=SimpleNamespace(
                energy_source="solar",
                kwh=5,
                diesel_liters=None,
                hours_operated=1,
                equipment_id=None,
                well_id=None,
                pivot_id=None,
                notes=None,
            ),
            equipment=[
                SimpleNamespace(
                    equipment_id="wheel",
                    operator_id=None,
                    hours_worked=1,
                    fuel_liters=None,
                    maintenance_cost=None,
                    notes=None,
                )
            ],
            labor=[
                SimpleNamespace(
                    worker_id=None, workers_count=2, hours=1, wage_amount=15, notes=None
                )
            ],
            inputs=[
                SimpleNamespace(
                    input_type="seed",
                    inventory_item_id=None,
                    quantity=0.3,
                    unit="kg",
                    estimated_cost=None,
                    notes=None,
                )
            ],
        )
        assert sum(counts.values()) == 5
        budget = uuid4().hex
        for planned in (100, 500):
            assert (
                await record_farm(
                    db,
                    "budget",
                    budget,
                    tenant,
                    season,
                    "initial",
                    "water",
                    1,
                    "m3",
                    planned,
                    planned,
                    "YER",
                    "manual",
                    True,
                    None,
                    "lab",
                )
                == budget
            )
        revenue = uuid4().hex
        assert (
            await record_farm(
                db,
                "revenue",
                revenue,
                tenant,
                season,
                None,
                field,
                date.today(),
                "wheat",
                4,
                "kg",
                5,
                20,
                "YER",
                "manual",
                None,
                "lab",
                None,
                None,
            )
            == revenue
        )
        for table in TABLES:
            assert (
                await db.fetchval(f"SELECT count(*) FROM {table} WHERE tenant_id=$1::uuid", tenant)
                == 1
            )
        assert await db.fetchval(
            "SELECT water_volume_m3 IS NULL FROM farm_water_records WHERE tenant_id=$1::uuid",
            tenant,
        )
        assert (
            await db.fetchval(
                "SELECT planned_cost FROM farm_season_budget_lines WHERE tenant_id=$1::uuid", tenant
            )
            == 500
        )
        assert await db.fetchval("SELECT current_user") == role
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with db.transaction():
                await db.execute(
                    "UPDATE farm_revenue_records SET amount=0 WHERE revenue_id=$1", revenue
                )


async def test_ledger_rejects_cross_tenant_references_and_rolls_back_late_refusal():
    from core.farm_ledger_owner import record_farm
    from core.platform_caller import platform_caller

    async with ledger_login() as (db, tenant, farm, field, season, role):
        op = uuid4().hex
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with platform_caller(db, tenant):
                await db.fetchval(
                    "SELECT public.field_record_farm_ledger($1::uuid,'water',$2::jsonb)",
                    tenant,
                    json.dumps({"tenant_id": str(uuid4())}),
                )
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await operation(db, tenant, farm, str(uuid4()), season, op)
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            async with db.transaction():
                await operation(db, tenant, farm, field, season, op)
                await record_farm(
                    db, "labor", tenant, op, date.today() - timedelta(days=1), None, 2, 1, 15, None
                )
        assert not await db.fetchval(
            "SELECT EXISTS(SELECT FROM farm_operation_ledger WHERE operation_id=$1)", op
        )
        assert await db.fetchval("SELECT current_user") == role
