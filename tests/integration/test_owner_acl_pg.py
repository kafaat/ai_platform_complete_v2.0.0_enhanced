"""Only for the disposable Unix-socket cluster in tests/integration/run_owner_lab.py."""

import json
import os
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from scripts.staging import writer_cutover as cut
from scripts.staging.verify_writer_boundaries import assess
from shared.owner_calls import _call

asyncpg = pytest.importorskip("asyncpg")
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("SAHOOL_LOCAL_CUTOVER_TESTS") != "1", reason="private PG lab only"
    ),
]


@asynccontextmanager
async def isolated(runtime=None):
    assert os.environ["PGHOST"].startswith("/") and os.environ["PGUSER"] == "s7admin"
    assert os.environ["SAHOOL_OWNER_CALLS"] == "required" and os.environ["PGDATABASE"] == "postgres"
    user = cut.LOGINS[runtime] if runtime else "s7admin"
    conn = await asyncpg.connect(user=user)
    try:
        assert await conn.fetchval(
            "SELECT session_user=$1 AND current_user=$1 AND inet_server_addr() IS NULL", user
        )
        tx = conn.transaction()
        await tx.start()
        try:
            yield conn
        finally:
            await tx.rollback()
    finally:
        await conn.close()


async def switch(conn, runtime):
    await conn.execute("SET LOCAL SESSION AUTHORIZATION " + cut.LOGINS[runtime])
    assert await conn.fetchval(
        "SELECT current_user=session_user AND current_user=$1", cut.LOGINS[runtime]
    )


async def test_private_role_matrix(tmp_path):
    """Try every approved binding and every disallowed function through an actual login."""
    ops = cut.records()
    rows = {}
    async with isolated() as admin:
        for runtime, login in cut.LOGINS.items():
            async with isolated(runtime) as db:
                report = await cut.check(db, runtime)
                assert report["status"] == "PASS", report
                if runtime != "platform-lease":
                    full = await assess(db, runtime, login)
                    assert full["status"] == "PASS", full
                    report["verified_tables_including_previously_delegated"] = len(full["tables"])
                stats = Counter()
                for t in report["tables"]:
                    # Empty predicates prevent fixture changes even if a privilege regresses.
                    for statement in (
                        f"DELETE FROM public.{t} WHERE false",
                        # A generated column is refused before the privilege is checked.
                        f"INSERT INTO public.{t} OVERRIDING SYSTEM VALUE "
                        f"SELECT * FROM public.{t} WHERE false",
                    ):
                        with pytest.raises(asyncpg.InsufficientPrivilegeError):
                            async with db.transaction():
                                await db.execute(statement)
                        stats["direct_denials"] += 1
                for op in ops.values():
                    args = [None] * len(op["arguments"])
                    query = _call(op.get("binding", op["sql"]), len(args))
                    if not cut.allowed(op, runtime):
                        with pytest.raises(asyncpg.InsufficientPrivilegeError):
                            async with db.transaction():
                                await db.fetch(query, *args)
                        stats["other_scope_denials"] += 1
                        continue
                    # Plan the actual body as its NOLOGIN definer to catch missing read/lock rights.
                    async with admin.transaction():
                        await admin.execute("SET LOCAL ROLE " + op["definer"])
                        await admin.fetch("EXPLAIN " + op["sql"], *args)
                        await admin.execute("RESET ROLE")
                    stats["body_plans"] += 1
                    try:
                        async with db.transaction():
                            await db.fetch(query, *args)
                    except asyncpg.PostgresError as exc:
                        # Null arguments deliberately exercise the constraint paths. Table,
                        # sequence, schema and function permission errors are never accepted.
                        if exc.sqlstate not in (
                            "23502",
                            "23503",
                            "23514",
                            "P0001",
                            "22004",
                        ) and not (
                            exc.sqlstate == "42501" and "violates row-level security" in str(exc)
                        ):
                            raise
                        stats["null_input_rejected"] += 1
                    else:
                        stats["null_input_executed"] += 1
                assert stats["body_plans"] == report["executable"]
                assert stats["body_plans"] + stats["other_scope_denials"] == len(ops)
                rows[runtime] = {**report, "probes": dict(stats)}
    proof = {
        "environment": "disposable PostgreSQL 17 isolated Unix socket",
        "production": False,
        "unique_tables": len({r["table"] for r in ops.values()}),
        "unique_routines": len(ops),
        "reports": rows,
    }
    path = Path(os.environ.get("WRITER_PROBE_PROOF_DIR", tmp_path))
    (path / "sahool-writer-runtime-v7.json").write_text(
        json.dumps(proof, indent=2) + "\n", encoding="utf-8"
    )


async def test_regrant_or_changed_owner_cannot_pass():
    async with isolated() as db:
        async with db.transaction():
            await db.execute("GRANT UPDATE(name) ON fields TO sahool_platform")
            result = await cut.check(db, "sahool-platform", provisioning=True)
            assert "direct_write_fields" in result["blockers"]
        await cut.install(db)
        assert (await cut.check(db, "sahool-platform", provisioning=True))["status"] == "PASS"
        op = next(o for o in cut.records().values() if o["table"] == "fields")
        await db.execute("ALTER ROLE " + op["definer"] + " LOGIN")
        with pytest.raises(RuntimeError, match="unsafe_function_owner"):
            await cut.install(db)


async def test_alias_and_plugin_leases_are_separate_from_the_producer():
    from api import phase_runtime_store as store
    from api import phase_runtime_workers as workers

    async with isolated() as db:
        tenant = uuid4()
        await db.execute(
            """INSERT INTO marketplace_plugin_execution_runs
            (tenant_id,app_id,installation_id,execution_id,action,decision,required_permission,idempotency_key,payload_digest,sandbox_policy)
            VALUES ($1,'a','i','exec','run','allow','p','exec','digest','{}'::jsonb)""",
            tenant,
        )
        await switch(db, "sahool-platform")
        await store._set_rls_tenant(db, tenant)
        m = store.model_commands
        model = {"model_id": str(uuid4()), "name": str(uuid4()), "task": "yield", "version": "1"}
        await m.register(db, model)
        await m.register(db, model)
        await m.request_promotion(
            db,
            tenant,
            dict(
                promotion_id="p",
                alias="sample",
                decision="promote",
                target_model_id=model["model_id"],
            ),
        )
        await m.plan_rollback(
            db,
            tenant,
            dict(
                rollback_id="r",
                alias="sample",
                to_model_id="previous",
                from_model_id=model["model_id"],
                reason="quality",
            ),
        )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with db.transaction():
                await m.Promotions.claim_batch(db, "forbidden", 60, 1)
        await db.execute("RESET SESSION AUTHORIZATION")
        await switch(db, "platform-lease")
        await db.execute(
            "SELECT set_config('app.current_tenant','',true),set_config('app.tenant_id','',true)"
        )
        for queue in (m.Promotions, m.Rollbacks):
            (item,) = await queue.claim_batch(db, "worker", 60, 1)
            assert str(item["tenant_id"]) == str(tenant)
            reason = ("test",) if queue is m.Promotions else ()
            assert await queue.finalize_claim(db, item, "blocked", *reason)
            assert not await queue.finalize_claim(db, item, "blocked", *reason)
        (item,) = await workers.plugins.claim_batch(db, "one", 60, 1, [])
        assert await workers.plugins.finalize_claim(db, item, "queued")
        assert not await workers.plugins.finalize_claim(db, item, "queued")


async def test_spatial_write_cas_and_rollback_on_second_statement():
    from api.field_aggregate_ports import boundaries, fields, projection

    async with isolated() as db:
        tenant, field = str(uuid4()), "fld_" + uuid4().hex[:12]
        for fid, left, right in [(field, 44.1, 44.11), (field + "b", 44.11, 44.12)]:
            await db.execute(
                """INSERT INTO field_boundaries (tenant_id,field_id,field_name,geom)
                VALUES ($1::uuid,$2,'test',ST_MakeEnvelope($3,15.2,$4,15.21,4326))""",
                tenant,
                fid,
                left,
                right,
            )
        await switch(db, "sahool-platform")
        await db.execute(
            "SELECT set_config('app.current_tenant',$1,true),set_config('app.tenant_id',$1,true)",
            tenant,
        )
        polygon = {
            "type": "Polygon",
            "coordinates": [
                [[44.1, 15.2], [44.11, 15.2], [44.11, 15.21], [44.1, 15.21], [44.1, 15.2]]
            ],
        }
        await fields.create_field(
            db,
            field_id=field,
            tenant_id=tenant,
            name="initial",
            geometry=polygon,
            area_ha=119,
            lat=15.205,
            lon=44.105,
        )
        assert await boundaries.review(db, field, "approved") == field
        assert await boundaries.rebuild_graph_for_tenant(db, tenant) == 2
        assert (
            await boundaries.append_revision(
                db,
                tenant_id=tenant,
                field_id=field,
                geometry=polygon,
                changed_by=None,
                reason="test",
                source="web",
            )
            > 0
        )
        version = await db.fetchval("SELECT row_version FROM fields WHERE field_id=$1", field)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with db.transaction():
                assert (
                    await fields.patch(db, field, "name = $1", ["rolled back"], version)
                    == "UPDATE 1"
                )
                await db.execute("UPDATE fields SET name='forbidden' WHERE field_id=$1", field)
        assert await db.fetchval("SELECT name FROM fields WHERE field_id=$1", field) == "initial"
        assert await fields.patch(db, field, "name = $1", ["accepted"], version) == "UPDATE 1"
        assert await fields.patch(db, field, "name = $1", ["stale"], version) == "UPDATE 0"
        assert (
            await fields.patch(
                db, field, "geometry = $1::jsonb", [json.dumps(polygon)], version + 1
            )
            == "UPDATE 1"
        )
        kwargs = dict(
            field_id=field,
            tenant_id=tenant,
            state=dict(validity="valid", execution_mode="live", remote_sensing={"ndvi_date": None}),
            inputs={},
            ndvi=None,
        )
        assert await projection.persist(db, expected_version=None, **kwargs) == "INSERT 0 1"
        assert await projection.persist(db, expected_version=-1, **kwargs) == "INSERT 0 0"
        await db.execute(
            "SELECT set_config('app.current_tenant',$1,true),set_config('app.tenant_id',$1,true)",
            str(uuid4()),
        )
        assert await fields.patch(db, field, "name = $1", ["other tenant"], None) == "UPDATE 0"
