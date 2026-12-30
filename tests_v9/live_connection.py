"""One real PostgreSQL connection offered as a pool.

The platform's own ``tenant_connection`` runs on it unchanged (its savepoint, tenant settings and
row security are real), inside an outer transaction that the test never commits."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from uuid import uuid4


class LiveConnection:
    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    @asynccontextmanager
    async def acquire(self):
        yield self._conn

    async def close(self):
        """The test closes the real connection after its rollback."""


@asynccontextmanager
async def rolled_back_connection(*, restrict_session=False):
    """A connection under a role that row security applies to; nothing it writes is kept."""
    import asyncpg

    conn = await asyncpg.connect(os.environ["TEST_DATABASE_URL"], timeout=5)
    outer = conn.transaction()
    await outer.start()
    try:
        if await conn.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ):
            role = f"live_{uuid4().hex}"
            await conn.execute(
                f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                f'GRANT USAGE ON SCHEMA public TO "{role}";'
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
            )
            if restrict_session:
                # The station service checks both session_user and current_user.
                await conn.execute(f'SET LOCAL SESSION AUTHORIZATION "{role}"')
            else:
                await conn.execute(f'SET LOCAL ROLE "{role}"')
        yield LiveConnection(conn)
    finally:
        await outer.rollback()
        await conn.close()
