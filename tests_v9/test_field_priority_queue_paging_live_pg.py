"""B02: a second page must never be appended to an outdated first page."""

import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))


@pytest.mark.integration
def test_field_priority_pages_detect_concurrent_reordering(monkeypatch):
    dsn = os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("isolated PostgreSQL DSN required")
    asyncpg = pytest.importorskip("asyncpg")
    from api import platform_runtime
    from api.routers import field_priority_queue as queue
    from core.canonical_schemas import UserRole, UserSchema

    user = UserSchema(user_id="7", tenant_id=str(uuid.uuid4()), role=UserRole.OWNER, name_ar="u")

    async def run():
        writer = await asyncpg.connect(dsn)
        schema = "b02_" + uuid.uuid4().hex
        pool = None
        try:
            await writer.execute(f'CREATE SCHEMA "{schema}"')
            await writer.execute(f'SET search_path TO "{schema}"')
            await writer.execute("""
                CREATE TABLE fields (field_id text PRIMARY KEY);
                INSERT INTO fields VALUES ('f');
                CREATE TABLE alerts (alert_id text PRIMARY KEY, field_id text, severity text,
                    title_ar text, message_ar text, created_at timestamptz, status text);
                CREATE TABLE field_tasks (task_id text PRIMARY KEY, field_id text, task_type text,
                    priority smallint, status text, recommended_date date, created_at timestamptz);
                INSERT INTO alerts VALUES
                    ('critical', 'f', 'critical', 'A', NULL, now(), 'active'),
                    ('warning', 'f', 'warning', 'B', NULL, now(), 'active'),
                    ('ignored', 'other', 'critical', 'C', NULL, now(), 'active');
                INSERT INTO field_tasks SELECT lpad(i::text, 4, '0'), 'f', 'irrigation', 3,
                    'pending', current_date, now() FROM generate_series(1, 1001) i;
            """)
            pool = await asyncpg.create_pool(
                dsn, min_size=1, max_size=2, server_settings={"search_path": schema}
            )
            monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
            original = queue._field_page
            changed = False

            async def reorder_during_fetch(conn, sources, field_id, limit, offset):
                nonlocal changed
                if offset == 20 and not changed:
                    changed = True
                    await writer.execute("UPDATE field_tasks SET priority=1 WHERE task_id='1001'")
                return await original(conn, sources, field_id, limit, offset)

            monkeypatch.setattr(queue, "_field_page", reorder_during_fetch)
            first = await queue.field_priority_queue("f", 20, user)
            assert not first["degraded"] and first["next_offset"] == 20
            second = await queue.field_priority_queue("f", 20, user, offset=20)
            assert changed and first["snapshot"] == second["snapshot"]
            assert second["items"][0]["id"] == "0019"
            third = await queue.field_priority_queue("f", 20, user, offset=40)
            assert third["snapshot"] != first["snapshot"]

            seen, offset = [], 0
            while offset is not None:
                page = await queue.field_priority_queue("f", 100, user, offset=offset)
                assert page["snapshot"] == third["snapshot"]
                seen.extend(i["id"] for i in page["items"])
                offset = page["next_offset"]
            assert seen == ["critical", "1001", "warning", *(f"{i:04}" for i in range(1, 1001))]

            await writer.execute("ALTER TABLE alerts RENAME TO unavailable")
            partial = await queue.field_priority_queue("f", 20, user)
            assert partial["degraded"] and partial["items"][0]["id"] == "1001"
            assert partial["snapshot"] != third["snapshot"]
        finally:
            if pool:
                await pool.close()
            await writer.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await writer.close()

    asyncio.run(run())
