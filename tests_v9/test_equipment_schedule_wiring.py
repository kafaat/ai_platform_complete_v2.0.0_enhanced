"""Exercise both equipment list shapes and the maintenance join on PostgreSQL."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration


async def test_equipment_schedule_wiring(monkeypatch):
    import asyncpg
    from api import main
    from api.routers.equipment import list_equipment
    from core.canonical_schemas import UserRole, UserSchema

    tenant, other_tenant = uuid4(), uuid4()
    user = UserSchema(
        user_id=str(uuid4()), tenant_id=str(tenant), role=UserRole.MANAGER, name_ar="مراجع"
    )
    # Use one real session so both calls see its temporary copies of the migrated
    # tables. The foreign maintenance row is visible to SQL: the join itself must
    # exclude it, independently of RLS on the production tables.
    async with asyncpg.create_pool(os.environ["TEST_DATABASE_URL"], min_size=1, max_size=1) as pool:
        monkeypatch.setattr(main, "_DB_POOL", pool)
        async with pool.acquire() as conn:
            if os.getenv("EQUIPMENT_SCHEDULE_CERTIFICATION_REQUIRED") == "1":
                privileged = await conn.fetchval(
                    "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
                )
                assert privileged is False, "equipment certification requires a restricted DB role"
            await conn.execute("""
                CREATE TEMP TABLE equipment (LIKE public.equipment INCLUDING DEFAULTS);
                CREATE TEMP TABLE equipment_maintenance
                    (LIKE public.equipment_maintenance INCLUDING DEFAULTS);
            """)
            await conn.execute(
                """
                INSERT INTO equipment (equipment_id, tenant_id, name, type, operating_hours)
                VALUES ('pump-a', $1, 'Pump A', 'pump', 300),
                       ('pump-b', $1, 'Pump B', 'pump', 100)
            """,
                tenant,
            )
            await conn.execute(
                """
                INSERT INTO equipment_maintenance
                    (maintenance_id, equipment_id, tenant_id, kind, status, scheduled_date, performed_date)
                VALUES ('later', 'pump-a', $1, 'scheduled', 'planned', DATE '2002-01-01', NULL),
                       ('first', 'pump-a', $1, 'scheduled', 'planned', DATE '2001-01-01', NULL),
                       ('foreign', 'pump-a', $2, 'scheduled', 'planned', DATE '2000-01-01', NULL),
                       ('done', 'pump-b', $1, 'scheduled', 'done', DATE '2000-01-01', DATE '2000-01-01'),
                       ('cancelled', 'pump-b', $1, 'scheduled', 'cancelled', DATE '2000-01-01', NULL),
                       ('repair', 'pump-b', $1, 'repair', 'planned', DATE '2000-01-01', NULL),
                       ('performed', 'pump-b', $1, 'scheduled', 'planned', DATE '2000-01-01', DATE '2000-01-01'),
                       ('undated', 'pump-b', $1, 'scheduled', 'planned', NULL, NULL)
            """,
                tenant,
                other_tenant,
            )

        legacy = await list_equipment(user=user, summary=False)
        summary = await list_equipment(user=user, summary=True)

    assert [asset["equipment_id"] for asset in legacy] == ["pump-a", "pump-b"]
    assert all(
        set(asset) == {"equipment_id", "name", "type", "status", "operating_hours", "purchase_date"}
        for asset in legacy
    )
    assert summary["assets"] == [dict(legacy[0], next_service_date="2001-01-01"), legacy[1]]
    assert summary["intelligence"]["due_asset_ids"] == ["pump-a"]
    assert summary["intelligence"]["not_evaluated_asset_ids"] == ["pump-b"]


async def test_cancelled_breakdown_preserves_asset_state(monkeypatch):
    """A cancelled record remains auditable without declaring a working pump broken."""
    import asyncpg
    from api import main
    from api.equipment_models import MaintenanceRequest
    from api.routers import equipment
    from core.canonical_schemas import UserRole, UserSchema

    tenant = uuid4()
    user = UserSchema(
        user_id=str(uuid4()), tenant_id=str(tenant), role=UserRole.MANAGER, name_ar="مراجع"
    )
    events = []

    async def record_event(conn, actor, name, aggregate_type, aggregate_id, payload):
        events.append((name, aggregate_id, payload))

    # Only event delivery is intercepted; the production handler and its SQL run
    # against PostgreSQL. The temporary tables isolate the synthetic equipment.
    monkeypatch.setattr(equipment, "_emit_domain_event", record_event)
    async with asyncpg.create_pool(os.environ["TEST_DATABASE_URL"], min_size=1, max_size=1) as pool:
        monkeypatch.setattr(main, "_DB_POOL", pool)
        async with pool.acquire() as conn:
            if os.getenv("EQUIPMENT_SCHEDULE_CERTIFICATION_REQUIRED") == "1":
                assert (
                    await conn.fetchval(
                        "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
                    )
                    is False
                )
            await conn.execute("""
                CREATE TEMP TABLE equipment (LIKE public.equipment INCLUDING DEFAULTS);
                CREATE TEMP TABLE equipment_maintenance
                    (LIKE public.equipment_maintenance INCLUDING DEFAULTS);
            """)
            await conn.execute(
                """
                INSERT INTO equipment (equipment_id, tenant_id, name, type, status)
                VALUES ('pump-a', $1, 'Pump A', 'pump', 'operational'),
                       ('pump-b', $1, 'Pump B', 'pump', 'broken')
                """,
                tenant,
            )

        for asset_id, status, expected in (
            ("pump-a", "cancelled", "operational"),
            ("pump-a", "done", "operational"),
            ("pump-b", "cancelled", "broken"),
            ("pump-a", "planned", "broken"),
        ):
            result = await equipment.log_maintenance(
                asset_id, MaintenanceRequest(kind="breakdown", status=status), idem=None, user=user
            )
            async with pool.acquire() as conn:
                assert (
                    await conn.fetchval(
                        "SELECT status FROM equipment WHERE equipment_id = $1", asset_id
                    )
                    == expected
                )
                row = await conn.fetchrow(
                    "SELECT tenant_id, equipment_id, status FROM equipment_maintenance "
                    "WHERE maintenance_id = $1",
                    result["maintenance_id"],
                )
            assert tuple(row) == (tenant, asset_id, status)
            assert events[-1] == (
                "MAINTENANCE_LOGGED",
                result["maintenance_id"],
                {"equipment_id": asset_id, "kind": "breakdown", "status": status},
            )
    assert len(events) == 4


async def test_equipment_sql_scope_is_independent_of_rls(monkeypatch):
    """Two tenants are deliberately visible in temporary tables: SQL must still scope."""
    import asyncpg
    from api import main
    from api.equipment_models import MaintenanceRequest
    from api.routers import equipment
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import HTTPException

    tenant, other = uuid4(), uuid4()
    user = UserSchema(
        user_id=str(uuid4()), tenant_id=str(tenant), role=UserRole.MANAGER, name_ar="مراجع"
    )
    events = []

    async def record_event(conn, actor, name, aggregate_type, aggregate_id, payload):
        events.append(aggregate_id)

    monkeypatch.setattr(equipment, "_emit_domain_event", record_event)
    async with asyncpg.create_pool(os.environ["TEST_DATABASE_URL"], min_size=1, max_size=1) as pool:
        monkeypatch.setattr(main, "_DB_POOL", pool)
        async with pool.acquire() as conn:
            if os.getenv("EQUIPMENT_SCHEDULE_CERTIFICATION_REQUIRED") == "1":
                assert (
                    await conn.fetchval(
                        "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
                    )
                    is False
                )
            await conn.execute("""
                CREATE TEMP TABLE equipment (LIKE public.equipment INCLUDING DEFAULTS);
                CREATE TEMP TABLE equipment_maintenance
                    (LIKE public.equipment_maintenance INCLUDING DEFAULTS);
            """)
            await conn.execute(
                """
                INSERT INTO equipment (equipment_id, tenant_id, name, type, status)
                VALUES ('own', $1, 'Own', 'pump', 'operational'),
                       ('foreign', $2, 'Foreign', 'pump', 'operational')
                """,
                tenant,
                other,
            )
            await conn.execute(
                """
                INSERT INTO equipment_maintenance
                    (maintenance_id, equipment_id, tenant_id, kind, status)
                VALUES ('own-history', 'own', $1, 'inspection', 'done'),
                       ('foreign-history', 'foreign', $2, 'inspection', 'done'),
                       ('foreign-same-id', 'own', $2, 'inspection', 'done')
                """,
                tenant,
                other,
            )
            assert await conn.fetchval("SELECT count(*) FROM equipment") == 2
        legacy = await equipment.list_equipment(user=user, summary=False)
        summary = await equipment.list_equipment(user=user, summary=True)
        assert [asset["equipment_id"] for asset in legacy] == ["own"]
        assert [asset["equipment_id"] for asset in summary["assets"]] == ["own"]
        history = await equipment.list_maintenance("own", user=user)
        assert [row["maintenance_id"] for row in history] == ["own-history"]
        assert await equipment.list_maintenance("foreign", user=user) == []
        with pytest.raises(HTTPException) as exc:
            await equipment.log_maintenance(
                "foreign", MaintenanceRequest(kind="breakdown"), idem=None, user=user
            )
        assert exc.value.status_code == 404
        assert not events
        result = await equipment.log_maintenance(
            "own", MaintenanceRequest(kind="breakdown"), idem=None, user=user
        )
        assert events == [result["maintenance_id"]]
        async with pool.acquire() as conn:
            foreign_status = await conn.fetchval(
                "SELECT status FROM equipment WHERE equipment_id = 'foreign'"
            )
            own_status = await conn.fetchval(
                "SELECT status FROM equipment WHERE equipment_id = 'own'"
            )
            assert foreign_status == "operational"
            assert own_status == "broken"
            assert await conn.fetchval("SELECT count(*) FROM equipment_maintenance") == 4


@pytest.mark.parametrize(
    ("initial", "performed", "newer_breakdown", "expected"),
    [
        ("broken", None, False, "broken"),
        ("broken", None, True, "broken"),
        ("broken", "2026-11-25", False, "operational"),
        ("broken", "2026-11-25", True, "broken"),
        ("retired", "2026-11-25", False, "retired"),
        ("maintenance", "2026-11-25", False, "maintenance"),
    ],
)
async def test_repair_requires_dated_evidence_to_restore_asset(
    monkeypatch, initial, performed, newer_breakdown, expected
):
    """Undated repair history is auditable but does not restore pump readiness."""
    import asyncpg
    from api import main
    from api.equipment_models import MaintenanceRequest
    from api.routers import equipment
    from core.canonical_schemas import UserRole, UserSchema

    tenant, peer = uuid4(), uuid4()
    user = UserSchema(
        user_id=str(uuid4()), tenant_id=str(tenant), role=UserRole.MANAGER, name_ar="مراجع"
    )
    events = []

    async def record_event(conn, actor, name, aggregate_type, aggregate_id, payload):
        events.append((name, aggregate_id))

    monkeypatch.setattr(equipment, "_emit_domain_event", record_event)
    async with asyncpg.create_pool(os.environ["TEST_DATABASE_URL"], min_size=1, max_size=1) as pool:
        monkeypatch.setattr(main, "_DB_POOL", pool)
        async with pool.acquire() as conn:
            if os.getenv("EQUIPMENT_SCHEDULE_CERTIFICATION_REQUIRED") == "1":
                assert (
                    await conn.fetchval(
                        "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
                    )
                    is False
                )
            await conn.execute("""
                CREATE TEMP TABLE equipment (LIKE public.equipment INCLUDING DEFAULTS);
                CREATE TEMP TABLE equipment_maintenance
                    (LIKE public.equipment_maintenance INCLUDING DEFAULTS);
            """)
            await conn.execute(
                """
                INSERT INTO equipment (equipment_id, tenant_id, name, type, status)
                VALUES ('pump-a', $1, 'Pivot A pump', 'pump', $3),
                       ('pump-a', $2, 'Peer pump', 'pump', 'broken')
                """,
                tenant,
                peer,
                initial,
            )
            for owner in ([peer, tenant] if newer_breakdown else [peer]):
                await conn.execute(
                    """
                    INSERT INTO equipment_maintenance
                        (maintenance_id, equipment_id, tenant_id, kind, status,
                         scheduled_date, created_at)
                    VALUES ($1, 'pump-a', $2, 'breakdown', 'planned',
                            DATE '2026-12-01', TIMESTAMPTZ '2026-12-01 12:00:00+00')
                    """,
                    str(uuid4()),
                    owner,
                )
        result = await equipment.log_maintenance(
            "pump-a",
            MaintenanceRequest(kind="repair", status="done", performed_date=performed),
            idem=None,
            user=user,
        )
        async with pool.acquire() as conn:
            for owner, state in ((tenant, expected), (peer, "broken")):
                assert (
                    await conn.fetchval(
                        "SELECT status FROM equipment WHERE equipment_id = 'pump-a' "
                        "AND tenant_id = $1",
                        owner,
                    )
                    == state
                )
            row = await conn.fetchrow(
                "SELECT tenant_id, status, performed_date FROM equipment_maintenance "
                "WHERE maintenance_id = $1",
                result["maintenance_id"],
            )
            assert row["tenant_id"] == tenant
            assert row["status"] == "done"
            actual = row["performed_date"]
            assert (actual.isoformat() if actual is not None else None) == performed
        assert events == [("MAINTENANCE_LOGGED", result["maintenance_id"])]
