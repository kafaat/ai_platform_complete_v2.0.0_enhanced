"""Share the v307 scoped PostgreSQL role switch with core ledger operations."""

from contextlib import asynccontextmanager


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
