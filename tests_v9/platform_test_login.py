"""Temporary, non-elevated runtime login for live platform tests using connection pools.

Seed and remove fixture rows through the original test DSN. Never grant platform
membership to the shared test role or to a deployed account.
"""

from __future__ import annotations

import os
import secrets
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from scripts.staging.verify_writer_boundaries import PRODUCERS


async def create_platform_test_login(dsn, *, soil_lookup=False):
    """Return a test-only platform DSN and an async cleanup callback."""
    import asyncpg

    async def unchanged():
        pass

    target = urlsplit(dsn)
    if target.scheme not in ("postgres", "postgresql") or not target.hostname:
        raise ValueError("expected a PostgreSQL URL")
    admin_dsn = os.getenv("TEST_DATABASE_ADMIN_URL") or dsn
    source = urlsplit(admin_dsn)
    if (source.hostname, source.port, source.path) != (target.hostname, target.port, target.path):
        raise ValueError("fixture and administrator must target the same test database")
    if source.query or target.query:
        # Do not carry query credential overrides into a new login.
        raise ValueError("expected test database URLs without query parameters")

    admin = await asyncpg.connect(admin_dsn, timeout=5)
    role = "fixture_platform_" + uuid4().hex
    pwd = secrets.token_hex(28)
    try:
        if not await admin.fetchval(
            "SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname=current_user"
        ):
            if admin_dsn == dsn and await admin.fetchval(
                "SELECT pg_has_role(current_user,'sahool_r27_call_platform','MEMBER')"
            ):
                return dsn, unchanged
            raise RuntimeError("platform fixture requires TEST_DATABASE_ADMIN_URL")
        async with admin.transaction():
            await admin.execute(f"""CREATE ROLE {role} LOGIN PASSWORD '{pwd}' NOSUPERUSER NOBYPASSRLS NOINHERIT;
                GRANT USAGE ON SCHEMA public TO {role};
                GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role};
                GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role};
                GRANT sahool_r27_call_platform TO {role};
            """)
            if soil_lookup:
                await admin.execute(
                    f"GRANT EXECUTE ON FUNCTION public.sahool_field_owner_tenant(text) TO {role}"
                )
            # Restrict the caller's paths before any connection uses the login.
            targets = {
                *PRODUCERS,
                "weather_automation_locations",
                "weather_automation_cache",
                "task_cost_history",
                "farm_access_grants",
            }
            tables = ",".join("public." + name for name in sorted(targets))
            await admin.execute(
                f"REVOKE INSERT,UPDATE,DELETE,TRUNCATE ON TABLE {tables} FROM {role}"
            )
    finally:
        await admin.close()

    async def cleanup():
        db = await asyncpg.connect(admin_dsn, timeout=5)
        try:
            async with db.transaction():
                await db.execute(f"DROP OWNED BY {role}; DROP ROLE {role}")
        finally:
            await db.close()

    endpoint = target.netloc.rsplit("@", 1)[-1]
    new_dsn = urlunsplit(target._replace(netloc=f"{role}:{pwd}@{endpoint}"))
    return new_dsn, cleanup
