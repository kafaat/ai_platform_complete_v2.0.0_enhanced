"""Exercise typed field owner commands and the v347 lifecycle on a restricted connection."""

from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/sahool-platform"))
from api.field_aggregate_ports import boundaries, editing, fields  # noqa: E402
from api.field_lifecycle import FieldLifecycleEngine, LifecycleError, LifecycleStage  # noqa: E402

asyncpg = pytest.importorskip("asyncpg")
pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@asynccontextmanager
async def workspace():
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("requires TEST_DATABASE_URL with v347")

    async def cleanup():
        pass

    conn = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
    if not await conn.fetchval("SELECT row_security_active('field_lifecycle')"):
        from tests_v9.platform_test_login import create_platform_test_login

        await conn.close()
        dsn, cleanup = await create_platform_test_login(os.environ["TEST_DATABASE_URL"])
        conn = await asyncpg.connect(dsn)
    tx = conn.transaction()
    await tx.start()
    try:
        tenant, field, season, farm = (
            str(uuid4()),
            "fld_" + uuid4().hex[:12],
            "ssn_" + uuid4().hex[:12],
            "frm_" + uuid4().hex[:12],
        )
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
        assert await conn.fetchval("SELECT row_security_active('field_lifecycle')")
        await fields.create_farm(conn, farm_id=farm, tenant_id=tenant, name="test")
        polygon = {
            "type": "Polygon",
            "coordinates": [
                [[44.1, 15.2], [44.11, 15.2], [44.11, 15.21], [44.1, 15.21], [44.1, 15.2]]
            ],
        }
        await fields.create_field(
            conn,
            field_id=field,
            tenant_id=tenant,
            name="test",
            geometry=polygon,
            area_ha=119,
            lat=15.205,
            lon=44.105,
            farm_id=farm,
        )
        await conn.execute(
            """
            INSERT INTO seasons(season_id,tenant_id,field_id,crops,sowing_date,status)
            VALUES($1,$2::uuid,$3,'["wheat"]',CURRENT_DATE-8,'active')
            """,
            season,
            tenant,
            field,
        )
        yield conn, tenant, field, season
    finally:
        try:
            await tx.rollback()
        finally:
            await conn.close()
            await cleanup()


async def test_real_season_event_replay_and_durable_temporal_rejection():
    async with workspace() as (db, tenant, field, season):
        pool = SimpleNamespace(acquire=lambda: nullcontext(db))
        engine = FieldLifecycleEngine(pool, tenant_id=tenant)
        # Bind the tenant in the engine only. A successful call should not
        # need an ambient tenant on a pool connection.
        await db.execute("SELECT set_config('app.current_tenant','',true)")
        row = await engine.get_or_create(field, tenant, season)
        assert row.season_id == season
        assert row == await engine.get_or_create(field, tenant, season)
        pre_season = await engine.get_or_create(field, tenant)
        assert pre_season == await engine.get_or_create(field, tenant)
        assert pre_season.lifecycle_id != row.lifecycle_id
        command_id = str(uuid4())
        await db.execute(
            """INSERT INTO commands(command_id,command_type,actor_id,tenant_id,payload,source)
                            VALUES ($1,'stage','operator',$2,'{}','web')""",
            command_id,
            tenant,
        )
        observed = datetime.now(UTC) - timedelta(hours=2)
        args = (
            row.lifecycle_id,
            LifecycleStage.PREPARED,
            "operator",
            command_id,
            "prepared",
            observed,
        )
        first = await engine.transition(*args)
        assert first == await engine.transition(*args)
        with pytest.raises(LifecycleError, match="replay conflict"):
            await engine.transition(*args[:4], reason="different")
        assert (await engine.get_state(field, season)).current_stage == LifecycleStage.PREPARED
        assert await engine.get_history(row.lifecycle_id) == [first]
        assert (
            await db.fetchval(
                "SELECT payload->>'season_id' FROM events WHERE command_id=$1 AND event_type='lifecycle.transitioned'",
                command_id,
            )
            == season
        )
        with pytest.raises(LifecycleError, match="Temporal regression"):
            await engine.transition(
                row.lifecycle_id,
                LifecycleStage.PLANTED,
                "operator",
                occurred_at=observed - timedelta(hours=1),
            )
        assert (
            await db.fetchval(
                "SELECT count(*) FROM lifecycle_temporal_rejections WHERE lifecycle_id=$1",
                row.lifecycle_id,
            )
            == 1
        )
        assert await engine.get_history(row.lifecycle_id) == [first]


async def test_no_unbound_or_cross_scope_lifecycle():
    async with workspace() as (db, tenant, field, season):
        pool = SimpleNamespace(acquire=lambda: nullcontext(db))
        engine = FieldLifecycleEngine(pool)
        row = await engine.get_or_create(field, tenant, season)
        with pytest.raises(LifecycleError, match="tenant required"):
            await engine.get_history(row.lifecycle_id)
        with pytest.raises(LifecycleError, match="tenant mismatch"):
            await engine.get_or_create(field, str(uuid4()), season)
        with pytest.raises(LifecycleError, match="not found"):
            await engine.get_or_create(field, tenant, "missing-season")
        await db.execute("SELECT set_config('app.current_tenant','',true)")
        other = FieldLifecycleEngine(pool, tenant_id=str(uuid4()))
        assert await other.get_history(row.lifecycle_id) == []
        assert await other.get_state(field, season) is None
        with pytest.raises(LifecycleError, match="not found"):
            await other.transition(row.lifecycle_id, LifecycleStage.PREPARED, "outside")


async def test_edit_roundtrip_json_and_exclusive_lock():
    async with workspace() as (db, tenant, field, _):
        actor = {"field_id": field, "tenant_id": tenant, "user_id": str(uuid4())}
        another = {**actor, "user_id": str(uuid4())}
        assert await editing.lock(db, **actor, ttl_seconds=180, reason=None)
        assert not await editing.lock(db, **another, ttl_seconds=180, reason=None)
        assert not await editing.unlock(db, **another)
        assert await editing.unlock(db, **actor)
        assert await editing.lock(db, **another, ttl_seconds=180, reason=None)
        first = await editing.apply_action(db, **actor, action="push", event={"point": 1})
        assert first["undo_stack"][0]["point"] == 1
        for action in ["push", "undo", "redo"]:
            result = await editing.apply_action(
                db, **actor, action=action, event={"point": 2} if action == "push" else None
            )
        assert [p["point"] for p in result["undo_stack"]] == [1, 2] and result["redo_stack"] == []
        assert (await editing.apply_action(db, **another, action="undo", event=None))[
            "undo_stack"
        ] == []
        saved = await editing.save(
            db,
            **actor,
            viewport={"zoom": 7},
            enabled_layers=["soil"],
            active_tool=None,
            undo_stack=[],
            redo_stack=[],
        )
        assert saved["viewport"] == {"zoom": 7} and saved["enabled_layers"] == ["soil"]


async def test_graph_discards_only_obsolete_edges():
    async with workspace() as (db, tenant, field, _):
        neighbor = "fld_" + uuid4().hex[:12]
        for fid, left, right in [(field, 44.1, 44.11), (neighbor, 44.11, 44.12)]:
            await db.execute(
                """INSERT INTO field_boundaries (tenant_id,field_id,field_name,geom)
                VALUES ($1::uuid,$2,'test',ST_MakeEnvelope($3,15.2,$4,15.21,4326))""",
                tenant,
                fid,
                left,
                right,
            )
        assert await boundaries.review(db, field, "approved") == field
        assert await boundaries.score(db, neighbor, 0.8, None, None) == neighbor
        assert (await boundaries.clean(db, field, 0.0))["is_valid_after"]
        assert await boundaries.rebuild_graph_for_tenant(db, tenant) == 2
        await db.execute(
            """INSERT INTO field_boundary_graph(tenant_id,field_id,neighbor_field_id,relation_type)
                VALUES($1::uuid,$2,$3,'shares_canal')""",
            tenant,
            field,
            neighbor,
        )
        await db.execute("UPDATE field_boundaries SET active=false WHERE field_id=$1", neighbor)
        assert await boundaries.rebuild_graph_for_tenant(db, tenant) == 0
        assert await db.fetchval(
            "SELECT array_agg(relation_type) FROM field_boundary_graph WHERE tenant_id=$1::uuid",
            tenant,
        ) == ["shares_canal"]


async def test_only_known_versioned_assignments():
    async with workspace() as (db, tenant, field, _):
        for unsafe in [
            "tenant_id = $1",
            "name = lower($1)",
            "name = $2",
            "lat = $1",
            "name = $1, name = $2",
        ]:
            with pytest.raises(ValueError):
                await fields.patch(db, field, unsafe, [tenant], None)
        clause, values = fields.patch_values(
            {"tenant_id": "ignored", "name": "updated", "geometry": {}}, allow_geometry=False
        )
        assert await fields.patch(db, field, clause, values, 1) == "UPDATE 1"
        assert await fields.patch(db, field, clause, values, 1) == "UPDATE 0"
        assert await db.fetchval("SELECT name FROM fields WHERE field_id=$1", field) == "updated"


async def test_denied_editor_cannot_plant_or_release_a_lock_or_change_stage():
    async with workspace() as (db, tenant, field, season):
        pool = SimpleNamespace(acquire=lambda: nullcontext(db))
        engine = FieldLifecycleEngine(pool, tenant_id=tenant)
        row = await engine.get_or_create(field, tenant, season)
        actor = {"field_id": field, "tenant_id": tenant, "user_id": str(uuid4())}
        with pytest.raises(editing.UnavailableField):
            await editing.lock(
                db, **{**actor, "field_id": "missing-field"}, ttl_seconds=60, reason=None
            )
        await editing.lock(db, **actor, ttl_seconds=60, reason=None)
        await db.execute(
            """SELECT set_config('app.enforce_farm_scope','on',true),
            set_config('app.current_user_id',$1,true),set_config('app.current_role','manager',true)""",
            actor["user_id"],
        )
        assert not await editing.unlock(db, **actor)
        with pytest.raises(editing.UnavailableField):
            await editing.apply_action(db, **actor, action="undo", event=None)
        with pytest.raises(LifecycleError, match="not found"):
            await engine.get_or_create(field, tenant, season)
        with pytest.raises(LifecycleError, match="not found"):
            await engine.transition(row.lifecycle_id, LifecycleStage.PREPARED, "actor")


async def test_v347_down_refuses_to_discard_text_seasons():
    if not os.getenv("TEST_DATABASE_ADMIN_URL"):
        pytest.skip("requires TEST_DATABASE_ADMIN_URL")
    down = (ROOT / "migrations/v347_field_lifecycle_season_identity.down.sql").read_text(
        encoding="utf-8"
    )
    db = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"])
    tx = db.transaction()
    await tx.start()
    try:
        await db.execute(
            """INSERT INTO field_lifecycle(field_id,tenant_id,season_id)
                    VALUES($1,$2,'ssn_example')""",
            "fld_" + uuid4().hex[:12],
            uuid4(),
        )
        with pytest.raises(
            asyncpg.RaiseError, match="cannot roll back a text lifecycle season identity"
        ):
            async with db.transaction():
                await db.execute(down.split("BEGIN;", 1)[1].rsplit("COMMIT;", 1)[0])
    finally:
        await tx.rollback()
        await db.close()
