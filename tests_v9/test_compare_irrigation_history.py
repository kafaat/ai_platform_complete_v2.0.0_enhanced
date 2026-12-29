"""Exercise the operator comparison on deliberately divergent snapshots."""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.mark.integration
def test_shadow_read_is_tenant_scoped_and_does_not_multiply_certificates():
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("requires PostgreSQL")
    query = (
        Path(__file__).resolve().parents[1] / "scripts/ops/compare_irrigation_history.sql"
    ).read_text(encoding="utf-8")

    async def case():
        import asyncpg

        db = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
        try:
            await db.execute("""
                CREATE TEMP TABLE canonical_irrigation_capability_graphs (
                    tenant_id uuid, field_id text, season_id text, machine_id uuid,
                    capability_id text, capability_digest char(64), payload jsonb);
                CREATE TEMP TABLE irrigation_capability_graph_nodes (tenant_id uuid, capability_id text);
                CREATE TEMP TABLE irrigation_capability_graph_edges (tenant_id uuid, capability_id text);
                CREATE TEMP TABLE irrigation_commissioning_certifications (
                    tenant_id uuid, field_id text, season_id text, machine_id uuid, irrigation_capability_digest char(64));
                CREATE TEMP TABLE irrigation_commissioning_certificates_v2 (
                    tenant_id uuid, field_id text, season_id text, machine_id text, capability_graph_digest char(64));
            """)
            tenant, machine = uuid4(), uuid4()
            for owner in (tenant, uuid4()):
                await db.execute(
                    """INSERT INTO canonical_irrigation_capability_graphs
                    VALUES($1,'f','s',$2,'a',repeat('a',64),'{}')""",
                    owner,
                    machine,
                )
                await db.execute(
                    "INSERT INTO irrigation_capability_graph_edges VALUES ($1,'a')", owner
                )
                await db.execute(
                    "INSERT INTO irrigation_capability_graph_nodes VALUES ($1,'a'), ($1,'a')", owner
                )
                await db.execute(
                    """INSERT INTO irrigation_commissioning_certifications
                    VALUES($1,'f','s',$2,repeat('a',64)), ($1,'f','old',$2,repeat('a',64))""",
                    owner,
                    machine,
                )
                await db.execute(
                    """INSERT INTO irrigation_commissioning_certificates_v2
                    VALUES($1,'f','s',$2,repeat('a',64)),($1,'f','s',$2,repeat('a',64))""",
                    owner,
                    str(machine),
                )
            async with db.transaction(readonly=True):
                await db.execute("SELECT set_config('app.current_tenant','',true)")
                assert await db.fetchrow(query) is None
                await db.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
                assert dict(await db.fetchrow(query)) == {
                    "graphs": 1,
                    "payload_mismatches": 1,
                    "graph_only": 0,
                    "incomplete_nodes": 1,
                    "nodes": 2,
                    "edges": 1,
                    "prior_certificates": 2,
                    "v2_certificates": 2,
                    "prior_without_matching_v2": 1,
                    "v2_without_matching_graph": 0,
                }
        finally:
            await db.close()

    asyncio.run(case())
