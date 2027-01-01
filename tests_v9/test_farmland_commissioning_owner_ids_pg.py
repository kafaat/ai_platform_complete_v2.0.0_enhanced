"""Commissioning must accept the same identifiers as owner-created fields/seasons.

Run on disposable migrated PostgreSQL with TEST_DATABASE_URL (restricted app role).
FARMLAND_COMMISSIONING_ID_CERTIFICATION_REQUIRED=1 makes missing prerequisites fail.
The synthetic gate is BLOCKED; this test does not certify or dispatch irrigation.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

REQUIRED = os.getenv("FARMLAND_COMMISSIONING_ID_CERTIFICATION_REQUIRED") == "1"
COLUMNS = {
    ("irrigation_commissioning_evidence", "field_id"),
    ("irrigation_commissioning_certifications", "field_id"),
    ("irrigation_commissioning_certifications", "season_id"),
    ("irrigation_executability_gates", "field_id"),
    ("irrigation_executability_gates", "season_id"),
}


def _unavailable(reason):
    if REQUIRED:
        pytest.fail(reason)
    pytest.skip(reason)


@pytest.mark.asyncio
async def test_commissioning_owner_ids_and_gate_tenant_isolation():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        _unavailable("TEST_DATABASE_URL missing")
    try:
        import asyncpg
    except ImportError:
        _unavailable("asyncpg missing")
    from api.irrigation_runtime_orchestrator import _latest_executability_gate

    conn = await asyncpg.connect(dsn, statement_cache_size=0)
    try:
        role = await conn.fetchrow(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user"
        )
        assert role and not role["rolsuper"] and not role["rolbypassrls"]
        rows = await conn.fetch(
            """SELECT table_name, column_name, data_type, is_nullable
                 FROM information_schema.columns
                WHERE table_schema='public'
                  AND table_name IN ('irrigation_commissioning_evidence',
                      'irrigation_commissioning_certifications',
                      'irrigation_executability_gates')
                  AND column_name IN ('field_id','season_id')"""
        )
        actual = {
            (r["table_name"], r["column_name"]): (r["data_type"], r["is_nullable"]) for r in rows
        }
        assert actual == {k: ("text", "NO") for k in COLUMNS}

        # IDs follow the real owner creation format; no measurements are asserted.
        field_id, season_id = "fld_" + uuid4().hex[:12], "ssn_" + uuid4().hex[:12]
        capability_digest = uuid4().hex * 2
        tenants = [uuid4(), uuid4()]
        digests = [uuid4().hex * 2, uuid4().hex * 2]
        tx = conn.transaction()
        await tx.start()
        try:
            for tenant, digest in zip(tenants, digests, strict=True):
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
                project, machine = uuid4(), uuid4()
                await conn.execute(
                    """INSERT INTO irrigation_projects
                       (id,tenant_id,field_id,season_id,name)
                       VALUES ($1,$2,$3,$4,'synthetic commissioning test')""",
                    project,
                    tenant,
                    field_id,
                    season_id,
                )
                await conn.execute(
                    """INSERT INTO irrigation_machines
                       (id,tenant_id,project_id,field_id,name,machine_type)
                       VALUES ($1,$2,$3,$4,'synthetic pivot','center_pivot')""",
                    machine,
                    tenant,
                    project,
                    field_id,
                )
                await conn.execute(
                    """INSERT INTO irrigation_executability_gates
                       (tenant_id,project_id,field_id,season_id,machine_id,
                        irrigation_capability_digest,commissioning_certification_digest,
                        execution_allowed,blocking_reasons,executability_digest,snapshot)
                       VALUES ($1,$2,$3,$4,$5,$6,$7,FALSE,
                         '["SYNTHETIC_NOT_CERTIFIED"]'::jsonb,$8,'{}'::jsonb)""",
                    tenant,
                    project,
                    field_id,
                    season_id,
                    machine,
                    capability_digest,
                    uuid4().hex * 2,
                    digest,
                )
            for tenant, digest in zip(tenants, digests, strict=True):
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
                gate = await _latest_executability_gate(
                    conn,
                    field_id=field_id,
                    season_id=season_id,
                    capability_digest=capability_digest,
                )
                assert gate is not None
                assert gate["executability_digest"] == digest
                assert gate["status"] == "blocked" and gate["execution_allowed"] is False
                assert "SYNTHETIC_NOT_CERTIFIED" in gate["blocking_reasons"]
            # Two conflicting owner snapshots can share transaction-stable NOW().
            # A unique older gate must not be used as a fallback for an ambiguous latest pair.
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenants[0]))
            for digest, age in ((uuid4().hex * 2, "1 day"), (uuid4().hex * 2, "0 seconds")):
                await conn.execute(
                    """INSERT INTO irrigation_executability_gates
                       (tenant_id,project_id,field_id,season_id,machine_id,
                        irrigation_capability_digest,commissioning_certification_digest,
                        execution_allowed,blocking_reasons,executability_digest,snapshot,created_at)
                       SELECT tenant_id,project_id,field_id,season_id,machine_id,
                        irrigation_capability_digest,commissioning_certification_digest,
                        FALSE,blocking_reasons,$3,snapshot,created_at - $4::text::interval
                       FROM irrigation_executability_gates
                       WHERE tenant_id=$1 AND executability_digest=$2""",
                    tenants[0],
                    digests[0],
                    digest,
                    age,
                )
            assert (
                await _latest_executability_gate(
                    conn,
                    field_id=field_id,
                    season_id=season_id,
                    capability_digest=capability_digest,
                )
                is None
            )
            # Ambiguity in A must not invalidate B's unique owner snapshot.
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenants[1]))
            gate = await _latest_executability_gate(
                conn,
                field_id=field_id,
                season_id=season_id,
                capability_digest=capability_digest,
            )
            assert gate is not None and gate["executability_digest"] == digests[1]
            # A visible row and a positive snapshot claim cannot replace a
            # current owner certificate. Keep an ordinary gate as the RLS control.
            shared_graph = uuid4().hex * 2
            await conn.execute(
                """INSERT INTO irrigation_executability_gates
                   (tenant_id,project_id,field_id,season_id,machine_id,
                    irrigation_capability_digest,commissioning_certification_digest,
                    execution_allowed,blocking_reasons,executability_digest,snapshot,valid_until)
                   SELECT tenant_id,project_id,field_id,season_id,machine_id,
                          $3,commissioning_certification_digest,FALSE,blocking_reasons,$4,
                          '{"shared_battery_recommendation_eligible":true}'::jsonb,
                          now()+interval '1 hour'
                   FROM irrigation_executability_gates
                   WHERE tenant_id=$1 AND executability_digest=$2""",
                tenants[1],
                digests[1],
                shared_graph,
                uuid4().hex * 2,
            )
            assert (
                await conn.fetchval(
                    """SELECT count(*) FROM irrigation_executability_gates
                   WHERE tenant_id=$1 AND irrigation_capability_digest=$2""",
                    tenants[1],
                    shared_graph,
                )
                == 1
            )
            assert (
                await _latest_executability_gate(
                    conn, field_id=field_id, season_id=season_id, capability_digest=shared_graph
                )
                is None
            )
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(uuid4()))
            assert (
                await _latest_executability_gate(
                    conn,
                    field_id=field_id,
                    season_id=season_id,
                    capability_digest=capability_digest,
                )
                is None
            )
        finally:
            await tx.rollback()
    finally:
        await conn.close()
