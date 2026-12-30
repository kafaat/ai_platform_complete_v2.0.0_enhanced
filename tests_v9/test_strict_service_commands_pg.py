"""Rollback-only acceptance for the ten non-platform writers under mandatory routines.

This test requires the dedicated disposable local cutover cluster. Direct writes
to an inventory table are never used by an application login. The UPDATE-only
actuator fixture is seeded and discarded in a single transaction.
"""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from importlib import import_module
from pathlib import Path
from uuid import uuid4

import pytest

from scripts.staging.writer_cutover import LOGINS
from shared.owner_calls import required

pytestmark = [
    pytest.mark.integration,
    pytest.mark.security,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv("SAHOOL_LOCAL_CUTOVER_TESTS") != "1",
        reason="requires opt-in on the disposable local cutover cluster",
    ),
]


@asynccontextmanager
async def transaction(service, tenant, *, seed_rule=None):
    import asyncpg

    if (
        not required()
        or not Path(os.environ.get("PGHOST", "")).is_absolute()
        or os.getenv("PGUSER") != "s7admin"
        or os.getenv("PGDATABASE") != "postgres"
    ):
        pytest.fail("mandatory local cutover test profile required")
    login = LOGINS[service]
    if seed_rule is not None:
        assert service == "actuator-service" and login == "sahool_actuator_api"
    user = login if seed_rule is None else "s7admin"
    conn = await asyncpg.connect(user=user, timeout=5, command_timeout=12)
    try:
        assert await conn.fetchval(
            "SELECT inet_server_addr() IS NULL AND current_user=$1::text AND session_user=current_user",
            user,
        )
        tx = conn.transaction()
        await tx.start()
        try:
            if seed_rule is not None:
                # There is deliberately no INSERT routine for a worker that only reports execution.
                await conn.execute(
                    """
                    INSERT INTO automation_rules
                       (rule_id,tenant_id,enabled,trigger_sensor,trigger_operator,
                        trigger_threshold,action_device,action_command)
                    VALUES ($1,$2,false,'sample','>',10,'offline','no-op')
                """,
                    seed_rule,
                    tenant,
                )
                # The single-use fixture cannot be seen by another connection until
                # committed. Drop both identities inside this already-open transaction.
                await conn.execute("SET LOCAL SESSION AUTHORIZATION sahool_actuator_api")
                assert not await conn.fetchval(
                    "SELECT has_table_privilege('automation_rules','UPDATE')"
                )
            assert await conn.fetchval(
                """
                SELECT current_user=$1::text AND session_user=current_user
                       AND NOT (rolsuper OR rolbypassrls)
                  FROM pg_roles WHERE rolname=current_user
            """,
                login,
            )
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(tenant))
            yield conn
            assert await conn.fetchval(
                "SELECT current_user=$1::text AND session_user=current_user", login
            )
        finally:
            await tx.rollback()
    finally:
        await conn.close()


async def test_strict_identity_invitation_audit_and_single_use_recovery():
    identity = import_module("services.sahool-platform.owner_commands.identity")
    tenant = uuid4()
    email = f"{uuid4().hex}@example.invalid"
    async with transaction("auth", tenant) as db:
        # This service uses the application admin context for MFA lookup. The
        # PostgreSQL login itself has no elevated attributes or table DML.
        await db.execute("SELECT set_config('app.current_role','admin',true)")
        person = await identity.create_invited_user(
            db, email, "fixture-only", "Local sample", "worker", tenant
        )
        assert person["email"] == email and person["tenant_id"] == tenant
        uid = person["id"]
        now = datetime.now(UTC)
        invitation = await identity.invite(
            db, uuid4().hex, f"invite-{email}", tenant, "worker", uid, now + timedelta(days=1)
        )
        assert invitation["tenant_id"] == tenant
        assert await identity.accept_invitation(db, now, invitation["id"]) == invitation["id"]
        assert await identity.accept_invitation(db, now, invitation["id"]) is None
        assert (
            await identity.append_audit(
                db, uid, uid, tenant, "recovery_test", "ok", None, str(uuid4())
            )
            == "INSERT 0 1"
        )
        assert (
            await db.fetchval(
                "SELECT count(*) FROM mfa_audit_events WHERE user_id=$1 AND tenant_id=$2",
                uid,
                tenant,
            )
            == 1
        )
        code = uuid4().hex
        await identity.rotate_codes(db, uid, tenant, [code])
        assert await identity.consume_recovery_code(db, uid, code) is not None
        assert await identity.consume_recovery_code(db, uid, code) is None
        assert await identity.deactivate(db, uid, uuid4()) == "UPDATE 0"


async def test_strict_raster_geometry_and_backfill_deduplication():
    import asyncpg

    imagery = import_module("services.sahool-platform.owner_commands.imagery")
    versions = import_module("services.field-management-service.owner_commands.geometry_versions")
    tenant, field, scene = uuid4(), uuid4().hex, uuid4().hex
    polygon = json.dumps(
        {"type": "Polygon", "coordinates": [[[44, 15], [44.1, 15], [44.1, 15.1], [44, 15]]]}
    )
    async with transaction("raster-service", tenant) as db:
        version = await versions.append_version(db, field, tenant, polygon, None, "test")
        assert version
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with db.transaction():
                await versions.append_version(db, field, uuid4(), polygon, None, "outside tenant")
        assert (
            await db.fetchval(
                "SELECT count(*) FROM field_geometry_versions WHERE field_id=$1", field
            )
            == 1
        )
        args = (
            db,
            tenant,
            scene,
            "sentinel-2",
            "2024-01-10T00:00:00Z",
            "[44,15,44.1,15.1]",
            0,
            80,
            "{}",
            "{}",
        )
        assert await imagery.record_scene(*args) == "INSERT 0 1"
        assert await imagery.record_scene(*args) == "INSERT 0 1"
        assert (
            await db.fetchval("SELECT count(*) FROM stac_item_registry WHERE scene_id=$1", scene)
            == 1
        )
        run = await imagery.plan_backfill(
            db,
            tenant,
            field,
            None,
            "2024-01-01",
            "2024-01-31",
            1,
            '["ndvi"]',
            40,
            1,
            polygon,
            True,
            1,
            "sentinel-2",
            "backfill",
            None,
        )
        assert run is not None and await imagery.start_search(db, run) == "UPDATE 1"
        assert await imagery.finish_search(db, run, 1, 1) == "UPDATE 1"
        item = (db, run, tenant, field, scene, "ndvi", "2024-01-10", uuid4().hex, "queued", "cdse")
        assert await imagery.enqueue_item(*item) is not None
        assert await imagery.enqueue_item(*item) is None
        await db.execute("SELECT set_config('app.current_tenant',$1,true)", str(uuid4()))
        assert await imagery.start_processing(db, run) == "UPDATE 0"
        assert not await db.fetchval(
            "SELECT EXISTS(SELECT 1 FROM backfill_run_items WHERE run_id=$1)", run
        )


async def test_strict_actuator_monotonic_day_under_worker_identity():
    automation = import_module("services.sahool-platform.owner_commands.automation")
    tenant, rule = uuid4(), uuid4()
    today = date(2026, 4, 13)
    async with transaction("actuator-service", tenant, seed_rule=rule) as db:
        assert await automation.record_trigger(db, rule, tenant, today) == "UPDATE 1"
        assert (
            await automation.record_trigger(db, rule, tenant, today - timedelta(days=1))
            == "UPDATE 1"
        )
        assert await automation.record_trigger(db, rule, uuid4(), today) == "UPDATE 0"
        row = await db.fetchrow(
            "SELECT today_run_count,last_reset_date FROM automation_rules WHERE rule_id=$1", rule
        )
        assert tuple(row) == (2, today)
        assert (
            await automation.record_trigger(db, rule, tenant, today + timedelta(days=1))
            == "UPDATE 1"
        )
        assert (
            await db.fetchval("SELECT today_run_count FROM automation_rules WHERE rule_id=$1", rule)
            == 1
        )


async def test_strict_weather_role_split_and_atomic_replacement():
    import asyncpg

    engine = import_module("services.weather-signal-engine.src.main")
    tenant, field = str(uuid4()), uuid4().hex
    async with transaction("weather-signal-engine", tenant) as writer:
        # The auxiliary login can read weather_signals and has no weather routines.
        async with transaction("raster-service", tenant) as reader:
            await engine.verify_role_split(reader, writer)
            with pytest.raises(RuntimeError, match="separation failed"):
                await engine.verify_role_split(writer, writer)
        first = dict(
            tenant_id=tenant,
            field_id=field,
            signal_type="heat",
            confidence_score=0.7,
            payload={"revision": 1},
        )

        async def replace(*rows):
            return await engine.weather_owner.replace(
                writer, tenant, field, list(rows), 2, issuance=None, evidence=None
            )

        assert await replace(first) == 1
        newer = {**first, "payload": {"revision": 2}}
        # An invalid second member rolls back the preceding DELETE and first INSERT.
        with pytest.raises(asyncpg.CheckViolationError):
            await replace(newer, {**newer, "signal_type": "frost", "confidence_score": 2.0})
        sql = "SELECT (payload->>'revision')::integer FROM weather_signals WHERE field_id=$1"
        assert await writer.fetchval(sql, field) == 1
        assert await replace(newer) == 1
        assert [r[0] for r in await writer.fetch(sql, field)] == [2]
