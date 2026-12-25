"""Decision migration 040 on its own table and the platform's protected v127 table."""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security]
ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "services/decision-service/migrations"


@pytest.mark.parametrize("shared", [False, True], ids=["standalone", "platform"])
def test_decision_observations_require_tenant_and_preserve_shared_policy(shared):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs disposable PostgreSQL with TEMP privilege")
    driver = pytest.importorskip("asyncpg")
    asyncio.run(_check(driver, shared))


async def _check(driver, shared):
    db = await driver.connect(os.environ["TEST_DATABASE_URL"], timeout=5)
    tx = db.transaction()
    try:
        await tx.start()
        if await db.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ):
            role = f"observations_{uuid4().hex}"
            await db.execute(
                f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS; SET LOCAL ROLE "{role}"'
            )
        # The table owner is itself subject to FORCE. Use only temporary tables
        # and a local search path so existing platform tables cannot be modified.
        await db.execute("SET LOCAL search_path TO pg_temp")
        if shared:
            await db.execute("CREATE TEMP TABLE fields(field_id text)")
            source = (ROOT / "migrations/v49_zone_key_recommendation_outcomes.sql").read_text(
                encoding="utf-8"
            )
            await db.execute(source.replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMP TABLE"))
            await db.execute(
                (ROOT / "migrations/v127_evidence_context_hardening.sql").read_text(
                    encoding="utf-8"
                )
            )
        else:
            source = (
                (SERVICE / "001_decision_sor.sql")
                .read_text(encoding="utf-8")
                .split("CREATE EXTENSION IF NOT EXISTS pgcrypto;")[1]
            )
            await db.execute(source.replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMP TABLE"))
        await db.execute(
            (SERVICE / "032_recommendation_outcomes_cutover_compat.sql").read_text(encoding="utf-8")
        )
        policy_sql = """SELECT oid, polname, polpermissive, polcmd,
                       pg_get_expr(polqual,polrelid), pg_get_expr(polwithcheck,polrelid)
                FROM pg_policy WHERE polrelid='recommendation_outcomes'::regclass"""
        original = await db.fetch(policy_sql)
        sql = (SERVICE / "040_unlinked_outcome_observations.sql").read_text(encoding="utf-8")
        await db.execute(sql)
        current = await db.fetch(policy_sql)
        assert len(current) == 1
        if shared:
            assert current == original and current[0]["polname"] == "tenant_isolation"
        await db.execute(sql)
        assert await db.fetch(policy_sql) == current
        assert await db.fetchval(
            """SELECT relrowsecurity AND relforcerowsecurity FROM pg_class
               WHERE oid='recommendation_outcomes'::regclass"""
        )
        tenant, other = (str(uuid4()) for _ in range(2))
        bind = "SELECT set_config('app.current_tenant',$1,true)"
        await db.fetchval(bind, tenant)
        insert = """INSERT INTO recommendation_outcomes(tenant_id,recommendation_id,actual_yield_t_ha)
                    VALUES ($1::uuid, NULL, 4.2)"""
        await db.execute(insert, tenant)
        assert await db.fetchval("SELECT count(*) FROM recommendation_outcomes") == 1
        for scope in (other, ""):
            await db.fetchval(bind, scope)
            assert await db.fetchval("SELECT count(*) FROM recommendation_outcomes") == 0
            with pytest.raises(driver.InsufficientPrivilegeError):
                async with db.transaction():
                    await db.execute(insert, tenant)
        await db.fetchval(bind, tenant)
        assert await db.fetchval("SELECT count(*) FROM recommendation_outcomes") == 1
    finally:
        await tx.rollback()
        await db.close()
