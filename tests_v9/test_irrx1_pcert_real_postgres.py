"""IRR-PCERT database certification for IRR-X1.1 through IRR-X1.4.

Runs in the existing integration job after the migration manifest is applied.
The test is intentionally pure asyncpg: it certifies PostgreSQL/RLS/trigger
behaviour rather than mocking the application repository layer.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytestmark = pytest.mark.integration

DB_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test",
)


def _db_available() -> bool:
    try:
        import asyncpg

        async def ping() -> None:
            conn = await asyncpg.connect(DB_URL, statement_cache_size=0)
            await conn.close()

        asyncio.run(ping())
        return True
    except Exception:
        return False


def _digest(seed: str) -> str:
    return (seed.encode().hex() + "0" * 64)[:64]


# RLS read/write isolation is only observable under a NOBYPASSRLS role — the CI
# test superuser bypasses RLS even with FORCE. Mirror the soil-cert pattern.
IRRX1_TEST_ROLE = "sahool_irrx1_pcert_role"


async def _ensure_role_and_grants(conn) -> None:
    await conn.execute(
        f"""DO $$ BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{IRRX1_TEST_ROLE}') THEN
                CREATE ROLE {IRRX1_TEST_ROLE} NOSUPERUSER NOBYPASSRLS;
              END IF;
            END $$;"""
    )
    await conn.execute(f"GRANT USAGE ON SCHEMA public TO {IRRX1_TEST_ROLE}")
    await conn.execute(
        "GRANT SELECT, INSERT, UPDATE ON irrigation_manual_execution_sources, "
        f"irrigation_manual_executions, irrigation_manual_execution_events TO {IRRX1_TEST_ROLE}"
    )


@pytest.mark.integration
def test_irrx1_pcert_schema_rls_and_database_state_machine() -> None:
    if not _db_available():
        pytest.skip("TEST_DATABASE_URL unavailable — IRR-PCERT integration test")
    import asyncpg

    async def check() -> None:
        conn = await asyncpg.connect(DB_URL, statement_cache_size=0)
        await _ensure_role_and_grants(conn)
        tenant_a = uuid.uuid4()
        tenant_b = uuid.uuid4()
        execution_id = uuid.uuid4()
        now = datetime.now(UTC)
        try:
            tables = {
                row["tablename"]: (row["rowsecurity"], row["forcerowsecurity"])
                for row in await conn.fetch(
                    """SELECT c.relname AS tablename, c.relrowsecurity AS rowsecurity,
                              c.relforcerowsecurity AS forcerowsecurity
                         FROM pg_class c
                        WHERE c.relname = ANY($1::text[])""",
                    [
                        "irrigation_system_specifications",
                        "irrigation_engineering_calculations",
                        "irrigation_commissioning_tests_v2",
                        "irrigation_commissioning_certificates_v2",
                        "irrigation_execution_authorizations_v2",
                        "irrigation_manual_executions",
                        "irrigation_manual_execution_events",
                        "irrigation_manual_ledger_reconciliations",
                    ],
                )
            }
            assert len(tables) == 8
            assert all(enabled and forced for enabled, forced in tables.values())

            triggers = {
                row["tgname"]
                for row in await conn.fetch(
                    """SELECT tgname FROM pg_trigger
                        WHERE NOT tgisinternal AND tgrelid = ANY(
                            ARRAY[
                              'irrigation_manual_executions'::regclass,
                              'irrigation_manual_execution_events'::regclass,
                              'irrigation_manual_ledger_reconciliations'::regclass
                            ])"""
                )
            }
            assert "irrigation_manual_executions_legal_state_guard" in triggers
            assert "manual_execution_events_append_only" in triggers
            assert "manual_ledger_reconciliations_append_only" in triggers

            # Switch off the RLS-bypassing superuser so tenant isolation is observable.
            await conn.execute(f"SET ROLE {IRRX1_TEST_ROLE}")
            async with conn.transaction():
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true)", str(tenant_a)
                )
                # v190 authoritative-provenance lock: an execution may only be created
                # from a registered authoritative source with matching provenance.
                await conn.execute(
                    """INSERT INTO irrigation_manual_execution_sources (
                           tenant_id, execution_plan_id, decision_id, review_id,
                           candidate_lineage_id, field_id, season_id, system_id,
                           target_depth_mm, target_volume_m3, nominal_flow_m3_h,
                           valid_from, valid_until, water_truth_digest, plan_digest,
                           source_payload, created_by
                       ) VALUES ($1,'plan-a','dec-a','rev-a','lin-a',
                                 'field-a','season-a','system-a',10,1000,100,
                                 $2,$3,$4,$5,'{}'::jsonb,'pcert')""",
                    tenant_a,
                    now - timedelta(hours=1),
                    now + timedelta(hours=8),
                    _digest("water"),
                    _digest("plan"),
                )
                await conn.execute(
                    """INSERT INTO irrigation_manual_executions (
                           execution_id, tenant_id, field_id, season_id, system_id,
                           recommendation_id, recommendation_digest, execution_mode, state,
                           target_depth_mm, target_volume_m3, nominal_flow_m3_h,
                           valid_from, valid_until, idempotency_key, created_by,
                           decision_id, execution_plan_id, plan_digest, water_truth_digest
                       ) VALUES ($1,$2,'field-a','season-a','system-a','rec-a',$3,
                                 'manual_measured','recommended',10,1000,100,$4,$5,'pcert-key','pcert',
                                 'dec-a','plan-a',$6,$7)""",
                    execution_id,
                    tenant_a,
                    _digest("recommendation"),
                    now - timedelta(hours=1),
                    now + timedelta(hours=8),
                    _digest("plan"),
                    _digest("water"),
                )

                # RLS: another tenant cannot read or mutate tenant A's execution.
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true)", str(tenant_b)
                )
                assert (
                    await conn.fetchval(
                        "SELECT count(*) FROM irrigation_manual_executions WHERE execution_id=$1",
                        execution_id,
                    )
                    == 0
                )
                assert (
                    await conn.execute(
                        "UPDATE irrigation_manual_executions SET state='cancelled' WHERE execution_id=$1",
                        execution_id,
                    )
                    == "UPDATE 0"
                )

                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true)", str(tenant_a)
                )

                # Direct state skipping is rejected by PostgreSQL, not merely by FastAPI.
                with pytest.raises(asyncpg.PostgresError, match="IRRX1_INVALID_DB_TRANSITION"):
                    await conn.execute(
                        "UPDATE irrigation_manual_executions SET state='confirmed' WHERE execution_id=$1",
                        execution_id,
                    )

        finally:
            await conn.execute("RESET ROLE")
            await conn.close()

    asyncio.run(check())


@pytest.mark.integration
def test_irrx1_pcert_append_only_and_tenant_bound_children() -> None:
    if not _db_available():
        pytest.skip("TEST_DATABASE_URL unavailable — IRR-PCERT integration test")
    import asyncpg

    async def check() -> None:
        conn = await asyncpg.connect(DB_URL, statement_cache_size=0)
        tenant = uuid.uuid4()
        wrong_tenant = uuid.uuid4()
        execution_id = uuid.uuid4()
        now = datetime.now(UTC)
        try:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant))
                # v190 authoritative-provenance lock: seed the registered source first.
                await conn.execute(
                    """INSERT INTO irrigation_manual_execution_sources (
                           tenant_id, execution_plan_id, decision_id, review_id,
                           candidate_lineage_id, field_id, season_id, system_id,
                           target_depth_mm, target_volume_m3, nominal_flow_m3_h,
                           valid_from, valid_until, water_truth_digest, plan_digest,
                           source_payload, created_by
                       ) VALUES ($1,'plan-b','dec-b','rev-b','lin-b',
                                 'field-b','season-b','system-b',8,800,80,
                                 $2,$3,$4,$5,'{}'::jsonb,'pcert')""",
                    tenant,
                    now - timedelta(hours=1),
                    now + timedelta(hours=8),
                    _digest("water-2"),
                    _digest("plan-2"),
                )
                await conn.execute(
                    """INSERT INTO irrigation_manual_executions (
                           execution_id, tenant_id, field_id, season_id, system_id,
                           recommendation_id, recommendation_digest, execution_mode, state,
                           target_depth_mm, target_volume_m3, nominal_flow_m3_h,
                           valid_from, valid_until, idempotency_key, created_by,
                           decision_id, execution_plan_id, plan_digest, water_truth_digest
                       ) VALUES ($1,$2,'field-b','season-b','system-b','rec-b',$3,
                                 'manual_measured','recommended',8,800,80,$4,$5,'pcert-key-2','pcert',
                                 'dec-b','plan-b',$6,$7)""",
                    execution_id,
                    tenant,
                    _digest("recommendation-2"),
                    now - timedelta(hours=1),
                    now + timedelta(hours=8),
                    _digest("plan-2"),
                    _digest("water-2"),
                )
                await conn.execute(
                    """INSERT INTO irrigation_manual_execution_events
                       (tenant_id, execution_id, from_state, to_state, actor_id, payload, event_digest)
                       VALUES ($1,$2,NULL,'recommended','pcert','{}'::jsonb,$3)""",
                    tenant,
                    execution_id,
                    _digest("event"),
                )

                # Composite FK prevents a child row claiming another tenant's ownership.
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true)", str(wrong_tenant)
                )
                with pytest.raises(asyncpg.ForeignKeyViolationError):
                    async with (
                        conn.transaction()
                    ):  # savepoint; keep outer certification transaction usable
                        await conn.execute(
                            """INSERT INTO irrigation_manual_execution_events
                               (tenant_id, execution_id, from_state, to_state, actor_id, payload, event_digest)
                               VALUES ($1,$2,NULL,'recommended','pcert','{}'::jsonb,$3)""",
                            wrong_tenant,
                            execution_id,
                            _digest("wrong-tenant-event"),
                        )

                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant))
                with pytest.raises(asyncpg.PostgresError, match="append-only"):
                    async with conn.transaction():  # savepoint; expected trigger rejection
                        await conn.execute(
                            "UPDATE irrigation_manual_execution_events SET actor_id='tampered' WHERE execution_id=$1",
                            execution_id,
                        )
        finally:
            await conn.close()

    asyncio.run(check())


@pytest.mark.integration
def test_irrx1_manual_source_replay_reads_append_only_row_under_rls(monkeypatch):
    """Real v190 SQL/role, with only the decision-service wire response synthetic."""
    if not _db_available():
        pytest.skip("TEST_DATABASE_URL unavailable — manual source replay integration test")
    import runpy
    from pathlib import Path
    from types import SimpleNamespace

    import asyncpg
    from fastapi import HTTPException

    witness = runpy.run_path(
        str(Path(__file__).with_name("test_manual_irrigation_plan_readback.py"))
    )
    tenant, peer = uuid.uuid4(), uuid.uuid4()
    user = SimpleNamespace(tenant_id=str(tenant), user_id="planner-retry")
    monkeypatch.setitem(witness["_handler"].__globals__, "TENANT", str(tenant))

    async def check():
        conn = await asyncpg.connect(DB_URL, statement_cache_size=0)
        try:
            await _ensure_role_and_grants(conn)
            await conn.execute(f"SET ROLE {IRRX1_TEST_ROLE}")
            role = await conn.fetchrow(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
            assert role is not None and not role["rolsuper"] and not role["rolbypassrls"]
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
                req = witness["_request"]()
                proof = witness["_proof"](req)
                handler, _, _, remote = witness["_handler"](monkeypatch, proof, connection=conn)
                assert (await handler("dec-1", req, user))["execution_plan_id"] == "plan-a"
                assert (await handler("dec-1", req, user))["execution_plan_id"] == "plan-a"
                # Simulate a historical projection that differs from the current owner readback.
                changed = witness["_request"]()
                changed.constraints["target_volume_m3"] = 2501
                remote.return_value = witness["_proof"](changed)
                with pytest.raises(HTTPException) as exc:
                    await handler("dec-1", changed, user)
                assert exc.value.status_code == 409
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(peer))
                assert (
                    await conn.fetchval(
                        "SELECT count(*) FROM irrigation_manual_execution_sources "
                        "WHERE execution_plan_id='plan-a'"
                    )
                    == 0
                )
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
                rows = await conn.fetch(
                    "SELECT target_volume_m3, created_by FROM irrigation_manual_execution_sources "
                    "WHERE execution_plan_id='plan-a'"
                )
                assert len(rows) == 1 and rows[0]["target_volume_m3"] == 2500
                assert rows[0]["created_by"] == witness["ACTOR"]
                remote.return_value = proof
                assert (await handler("dec-1", req, user))["execution_plan_id"] == "plan-a"
            finally:
                await tx.rollback()
        finally:
            await conn.close()

    asyncio.run(check())
