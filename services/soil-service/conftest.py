"""Live PostgreSQL fixtures for the soil owner's integration tests."""

import os
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
import pytest_asyncio


class SoilDatabase:
    def __init__(self, pool):
        self.pool = pool
        self.tenant = str(uuid4())
        self.other_tenant = str(uuid4())

    @asynccontextmanager
    async def scope(self, tenant=None):
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "SELECT set_config('app.current_tenant', $1, true), "
                "set_config('app.current_tenant_id', $1, true)",
                tenant or self.tenant,
            )
            yield conn


@pytest_asyncio.fixture
async def soil_db():
    dsn = os.getenv("TEST_DATABASE_URL", "")
    if not dsn:
        if os.getenv("SOIL_OWNER_CERTIFICATION_REQUIRED", "0") == "1":
            pytest.fail("soil owner certification requires TEST_DATABASE_URL")
        pytest.skip("set TEST_DATABASE_URL to a migrated restricted-role PostgreSQL DSN")

    import asyncpg

    async with asyncpg.create_pool(dsn, min_size=1, max_size=4, timeout=5) as pool:
        role = await pool.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        assert not role["rolsuper"] and not role["rolbypassrls"]
        db = SoilDatabase(pool)
        try:
            yield db
        finally:
            for tenant in (db.tenant, db.other_tenant):
                async with db.scope(tenant) as conn:
                    for table in (
                        "soil_learning_attributions",
                        "soil_outcome_records",
                        "soil_verification_records",
                        "soil_execution_records",
                        "irrigation_water_profiles",
                        "irrigation_water_samples",
                        "soil_profile_projection_jobs",
                        "soil_profile_current",
                        "soil_profile_snapshots",
                        "soil_observations",
                        "soil_spatial_products",
                    ):
                        await conn.execute(f"DELETE FROM {table} WHERE tenant_id::text=$1", tenant)
