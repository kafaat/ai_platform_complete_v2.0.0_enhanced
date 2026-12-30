"""Dedicated history role permissions after grant_actuator_expiry on an isolated PG lab."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.security,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv("SAHOOL_DISPOSABLE_FIELD_LAB") != "1",
        reason="requires opt-in to the disposable v8field cluster",
    ),
]


async def test_history_role_can_expire_but_not_record_or_acknowledge():
    import asyncpg

    socket = os.getenv("PGHOST", "")
    if not socket.startswith("/tmp/") or "," in socket or os.getenv("PGDATABASE") != "v8field":
        pytest.fail("dedicated Unix socket and disposable v8field required")
    conn = await asyncpg.connect(user="sahool_actuator_api", timeout=5, command_timeout=10)
    try:
        assert await conn.fetchval(
            """SELECT current_user = 'sahool_actuator_api' AND session_user=current_user
              AND current_database()='v8field' AND inet_server_addr() IS NULL
              AND NOT (rolbypassrls OR rolsuper)
              FROM pg_roles WHERE rolname=current_user"""
        )
        writable = await conn.fetch(
            """SELECT c.relname, a.attname FROM pg_class c
                JOIN pg_attribute a ON c.oid=a.attrelid
               WHERE c.relnamespace='public'::regnamespace AND c.relkind IN ('r','p')
                 AND a.attnum > 0 AND NOT a.attisdropped
                 AND has_column_privilege(current_user,c.oid,a.attnum,'UPDATE')"""
        )
        assert {(r["relname"], r["attname"]) for r in writable} == {
            ("device_commands_log", column)
            for column in ("delivery_state", "delivery_reason", "expired_at")
        }
        assert not await conn.fetchval(
            """SELECT has_any_column_privilege('public.device_commands_log','INSERT')
                   OR has_table_privilege('public.device_commands_log','DELETE,TRUNCATE,UPDATE')"""
        )
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(uuid4()))
            # Empty statements still require the exact column grants. No hardware history is changed.
            tag = await conn.execute("""UPDATE public.device_commands_log
               SET delivery_state='expired',expired_at=now(),delivery_reason='publication_unconfirmed'
               WHERE false""")
            assert tag == "UPDATE 0"
            for query in (
                "UPDATE public.device_commands_log SET device_acked_at=now() WHERE false",
                "UPDATE public.device_commands_log SET status='queued' WHERE false",
                "UPDATE public.device_commands_log SET tenant_id=tenant_id WHERE false",
                "INSERT INTO public.device_commands_log(command) SELECT 'noop' WHERE false",
                "DELETE FROM public.device_commands_log WHERE false",
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    async with conn.transaction():
                        await conn.execute(query)
        finally:
            await tx.rollback()
    finally:
        await conn.close()
