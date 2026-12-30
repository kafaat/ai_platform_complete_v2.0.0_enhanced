"""Route reviewed asyncpg statements through fixed PostgreSQL routines on the same session.

The server accepts typed values only. The digest selects a routine, never a SQL argument.
The operator installs the matching routines before enabling the strict profile. Revoked
sessions cannot regain table rights by disabling the profile. No catch-and-retry as DML.
"""

from __future__ import annotations

import hashlib
import os
from contextlib import asynccontextmanager
from functools import lru_cache


def required() -> bool:
    mode = os.getenv("SAHOOL_OWNER_CALLS", "legacy")
    if mode not in ("legacy", "required"):
        raise RuntimeError("unknown_owner_call_profile")
    return mode == "required"


@lru_cache(maxsize=256)
def routine(query: str) -> str:
    return "op_" + hashlib.sha256(query.encode("utf-8")).hexdigest()[:48]


@lru_cache(maxsize=256)
def _call(query: str, count: int) -> str:
    params = ", ".join(f"${i + 1}" for i in range(count))
    return f"SELECT * FROM sahool_owner_calls.{routine(query)}({params})"


class OwnerCalls:
    """No pool acquisition, transaction/role switching or retries inside the adapter."""

    def __init__(self, conn):
        self._conn = conn

    async def execute(self, query, *args):
        # The routine returns the original command tag so optimistic CAS still works.
        return await self._conn.fetchval(_call(query, len(args)), *args)

    async def fetchrow(self, query, *args):
        return await self._conn.fetchrow(_call(query, len(args)), *args)

    async def fetchval(self, query, *args):
        return await self._conn.fetchval(_call(query, len(args)), *args)

    async def fetch(self, query, *args):
        return await self._conn.fetch(_call(query, len(args)), *args)


def owner_db(conn):
    return OwnerCalls(conn) if required() else conn


@asynccontextmanager
async def platform_caller(conn, tenant):
    """Keep the caller role inside a savepoint so a failed call restores it too."""
    async with conn.transaction():
        previous, bound = await conn.fetchrow(
            "SELECT current_setting('role'), current_setting('app.current_tenant',true)"
        )
        if not tenant or bound != str(tenant):
            raise PermissionError("owner_call_tenant_mismatch")
        await conn.execute("SET LOCAL ROLE sahool_r27_call_platform")
        yield
        await conn.execute("SELECT set_config('role',$1::text,true)", previous)
