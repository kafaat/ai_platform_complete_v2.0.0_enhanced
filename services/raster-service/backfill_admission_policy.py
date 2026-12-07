"""Attest a recently polling CDSE scan worker for the same database and tenant, without admin grants."""

from __future__ import annotations

import os
from uuid import UUID

import asyncpg


def configured_tenants():
    raw = (
        os.getenv("RASTER_BACKFILL_TENANTS")
        or os.getenv("RASTER_CDSE_RECOVERY_TENANTS")
        or os.getenv("RASTER_FOLLOWUP_TENANTS")
        or ""
    )
    return tuple(sorted({str(UUID(t.strip())) for t in raw.split(",") if t.strip()}))


def enabled():
    return os.getenv("RASTER_ASYNC_BACKFILL_ENABLED", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


async def historical_selection():
    """Resolve once so the reviewed provider and gate generation survive the first claim."""
    import imagery_source_gate
    import raster_settings

    stamp = None
    if imagery_source_gate.enforce_enabled():
        decision = await imagery_source_gate.resolve_active_source()
        selected = decision.provider
        stamp = [decision.environment_id, decision.generation]
    else:
        selected = (
            raster_settings.HISTORICAL_SEARCH_PROVIDER
        )  # same input as raster_stac_runtime.configure_stac_search
    # Match the actual STAC dispatcher: only "element84" selects the non-CDSE branch.
    return ("element84" if selected == "element84" else "cdse"), stamp


def pending_catalog(provider, stamp):
    return {"pending_catalog": True, "provider": provider, "gate": stamp}


def static_reason(tenant):
    if not enabled():
        return "async_disabled"
    try:
        allowed = configured_tenants()
    except ValueError:
        return "invalid_partition_config"
    if not tenant or str(tenant) not in allowed:
        return "tenant_not_served"
    return None


def refusal(reason):
    return {"code": "cdse_backfill_unavailable", "reason": reason, "queued": False, "run_id": None}


# Identity includes a database-clock 90s bucket, so a wedged loop cannot present an old
# session as healthy forever. PostgreSQL drops all session locks when the worker dies.
_KEY = "hashtextextended('sahool/backfill-presence/1:' || t || ':' || b::text,0)"
_BUCKET = "floor(extract(epoch from clock_timestamp())/90)::bigint"


async def has_live_partition(conn, tenant):
    # Check only granted shared markers. A competing API reader cannot masquerade as
    # a worker (the reader never acquires the marker); include database OID and key shape.
    return await conn.fetchval(
        f"""WITH expected AS (SELECT {_KEY} AS k FROM (SELECT $1::text AS t) s,
            (SELECT {_BUCKET} AS n) clock, LATERAL generate_series(n-1,n) b)
        SELECT EXISTS(SELECT 1 FROM pg_locks JOIN expected ON
          classid::bigint=((k>>32)&4294967295) AND objid::bigint=(k&4294967295)
          WHERE locktype='advisory' AND mode='ShareLock' AND granted AND objsubid=1
          AND database=(SELECT oid FROM pg_database WHERE datname=current_database()))""",
        str(tenant),
    )


async def blocked(tenant, conn):
    if reason := static_reason(tenant):
        return refusal(reason)
    try:
        if conn is None or not await has_live_partition(conn, tenant):
            return refusal("worker_not_live" if conn is not None else "worker_status_unavailable")
    except (asyncpg.PostgresError, TimeoutError, OSError, asyncpg.InterfaceError):
        return refusal("worker_status_unavailable")
    return None


class WorkerPresence:
    """One dedicated connection outside the jobs pool; keep only the latest set of locks."""

    def __init__(self):
        self.conn = None
        self.keys = set()

    async def close(self):
        if self.conn is not None:
            conn, self.conn = self.conn, None
            self.keys = set()
            if not conn.is_closed():
                await conn.close(timeout=3)

    async def refresh(self):
        tenants = configured_tenants()
        if not tenants:
            await self.close()
            return
        if self.conn is None or self.conn.is_closed():
            await self.close()
            self.conn = await asyncpg.connect(
                os.getenv("JOBS_DATABASE_URL") or os.getenv("DATABASE_URL"),
                timeout=5,
                command_timeout=5,
                statement_cache_size=0,
            )
        rows = await self.conn.fetch(
            f"SELECT {_KEY} AS k FROM unnest($1::text[]) t,(SELECT {_BUCKET} AS b) clock",
            list(tenants),
        )
        current = {r["k"] for r in rows}
        if new := current - self.keys:
            await self.conn.fetch(
                "SELECT pg_advisory_lock_shared(k) FROM unnest($1::bigint[]) k", list(new)
            )
        if old := self.keys - current:
            await self.conn.fetch(
                "SELECT pg_advisory_unlock_shared(k) FROM unnest($1::bigint[]) k", list(old)
            )
        self.keys = current
