"""Opt-in connection for complete auth transactions using the R27 routines."""
import os
from contextlib import asynccontextmanager

import asyncpg


def enabled() -> bool:
    flag = os.getenv("SAHOOL_AUTH_OWNER_WRITES", "0")
    if flag not in ("0", "1"):
        raise ValueError("Invalid SAHOOL_AUTH_OWNER_WRITES")
    return flag == "1"


_IDENTITY = """
SELECT current_user = session_user AND session_user = 'sahool_r29_auth'
 AND pg_has_role(current_user, 'sahool_r27_call_auth', 'USAGE')
 AND (SELECT count(*) = 1 AND bool_and(roleid = 'sahool_r27_call_auth'::regrole AND NOT admin_option)
      FROM pg_auth_members WHERE member = session_user::regrole)
 AND (SELECT count(*) = 2 AND bool_and(NOT (rolsuper OR rolcreaterole OR rolcreatedb
          OR rolreplication OR rolbypassrls OR has_schema_privilege(oid,'public','CREATE')))
      FROM pg_roles WHERE pg_has_role(current_user,oid,'MEMBER'))
 AND (SELECT count(*) = 3 AND bool_and(relrowsecurity AND relforcerowsecurity
          AND NOT has_table_privilege(oid,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES')
          AND NOT has_any_column_privilege(oid,'SELECT,INSERT,UPDATE,REFERENCES'))
      FROM pg_class WHERE relnamespace='public'::regnamespace
        AND relname IN ('users','invitations','mfa_recovery_codes'))
"""


@asynccontextmanager
async def transaction(main, owner: bool):
    if not owner:
        async with main._acquire() as conn, conn.transaction():
            yield conn
        return
    url = os.environ.get("R29_DATABASE_URL", "")
    if not url.startswith(("postgresql://", "postgres://")):
        raise RuntimeError("R29_DATABASE_URL required for auth owner writes")
    conn = await asyncpg.connect(url, timeout=8, command_timeout=15)
    try:
        async with conn.transaction():
            await conn.execute("SET LOCAL search_path = pg_catalog, pg_temp")
            if not await conn.fetchval(_IDENTITY):
                raise RuntimeError("Unexpected auth database identity or grants")
            # Match the existing auth-service policy (v129) only inside this transaction.
            await conn.execute("SELECT set_config('app.current_role', 'admin', true)")
            yield conn
    finally:
        await conn.close(timeout=5)
