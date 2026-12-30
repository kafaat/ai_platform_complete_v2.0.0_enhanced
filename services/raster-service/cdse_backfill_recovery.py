"""Retry state for the existing /imagery/backfill and /imagery/process-date worker."""

from __future__ import annotations

import json
import math
from contextlib import asynccontextmanager
from importlib import import_module

import httpx
import imagery_source_gate
from cdse_client import CdseCatalogError
from cdse_recovery_tasks import checkpoint
from fastapi import HTTPException

imagery = import_module("services.sahool-platform.api.raster_service_client")


# Six-hour provider maintenance fits within this fixed outage horizon. At most
# 128 claims retries; ordinary retries cap at five minutes; longer provider holds win.
MAX_AGE = 8 * 3600
MAX_ATTEMPTS = 128
ACTIVE = ("searching", "queued", "processing")


class NoCdseScenes(Exception):
    """The provider successfully answered but supplied no eligible scenes."""


class SourceChanged(Exception):
    """The original discovery decision is no longer authorized."""


class ProviderHold(Exception):
    def __init__(self, hint, reason, pending_plan=None):
        self.delay = hint
        self.reason = reason
        self.pending_plan = pending_plan
        super().__init__(reason)


def process_hold(exc):
    from cdse_retry_policy import retry_delay

    delay = retry_delay(exc)
    if delay is None:
        return None
    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    return ProviderHold(delay, "cdse_process_" + (str(status) if status else "transport"))


def catalog_hold(exc):
    from cdse_retry_policy import retry_delay

    if isinstance(exc, HTTPException) and isinstance(exc.detail, dict):
        if exc.detail.get("code") != "cdse_catalog_unavailable":
            return None
        cause = exc.__cause__
        policy = getattr(exc, "cdse_discovery_policy", None)
    elif isinstance(exc, CdseCatalogError):
        cause, policy = exc, None
    else:
        return None
    delay = retry_delay(cause)
    if delay is None:
        return None
    if isinstance(cause, CdseCatalogError):
        reason = str(cause.upstream_status or cause.reason)
    elif isinstance(cause, httpx.HTTPStatusError):
        reason = str(cause.response.status_code)
    else:
        reason = "transport"
    return ProviderHold(delay, "cdse_catalog_" + reason, {"pending_catalog": True, "gate": policy})


_partition_cursor = 0


def partition_order(tenants):
    global _partition_cursor
    n = _partition_cursor % len(tenants)
    _partition_cursor += 1
    return tenants[n:] + tenants[:n]


async def gate():
    if not imagery_source_gate.enforce_enabled():
        return None
    d = await imagery_source_gate.resolve_active_source()
    if d.degraded:
        # An unreachable authority does not prove revocation. Preserve the
        # admitted identity and wait without contacting either imagery provider.
        raise ProviderHold(0, "cdse_activation_lookup_unavailable")
    if not d.use_cdse:
        raise SourceChanged()
    return [d.environment_id, d.generation]


@asynccontextmanager
async def tenant_transaction(conn, tenant):
    """Keep SET LOCAL and its dependent queries on the same connection and transaction."""
    if not tenant:
        raise ValueError("a backfill operation requires a tenant")
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant))
        yield


async def save_plan(pool, run, scenes, months):
    if not scenes or not all(s.get("provider") == "cdse" for s in scenes):
        return
    selected = [
        {k: s.get(k) for k in ("item_id", "datetime", "bbox", "provider", "cloud_cover_pct")}
        for s in scenes
    ]
    policy = _policy(run)
    if policy is not None:
        if await authorize(run) != "cdse":
            raise SourceChanged()
        revision = policy["gate"]
    else:
        revision = await gate()
    plan = {"provider": "cdse", "scenes": selected, "months": months, "gate": revision}
    async with pool.acquire() as conn, tenant_transaction(conn, run["tenant_id"]):
        await imagery.save_plan(
            conn,
            run["id"],
            json.dumps(plan),
        )


def _policy(run):
    p = run.get("cdse_scene_plan")
    if isinstance(p, str):
        p = json.loads(p)
    return p


async def authorize(run):
    """Match the accepted CDSE generation. The safe Element84 path never gains CDSE."""
    p = _policy(run)
    if p is None:
        return None  # pre-v299 job: preserve the historical dispatcher's semantics
    provider = p.get("provider", "cdse")  # earlier saved CDSE plans omitted the provider
    if provider == "element84" and p.get("pending_catalog"):
        return provider
    if provider != "cdse":
        raise SourceChanged()
    current_gate = await gate()
    if current_gate is None:
        import stac_search

        if stac_search.HISTORICAL_SEARCH_PROVIDER == "element84":
            raise SourceChanged()
    if current_gate != p["gate"]:
        raise SourceChanged()
    return provider


async def saved_plan(run):
    p = _policy(run)
    if p is not None and not p.get("pending_catalog"):
        await authorize(run)
        return p
    return None


async def search(run, stac, bbox, start, end, cloud, *, limit, geometry=None):
    provider = await authorize(run)
    checkpoint()
    if provider == "cdse":
        # Gate approval above is for CDSE; never pass back through a dispatcher
        # that could re-resolve to Element84 in a different generation.
        return await stac.stac_search_cdse(bbox, start, end, cloud, limit, geometry)
    if provider == "element84":
        return await stac.stac_search_element84(bbox, start, end, cloud, limit)
    if geometry is None:
        return await stac.stac_search(bbox, start, end, cloud, limit=limit)
    return await stac.stac_search(bbox, start, end, cloud, limit=limit, geometry=geometry)


class BorrowedConnection:
    """The run's session advisory lock survives commits, never waits for a second pool slot."""

    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


async def fail(conn, run, reason):
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant',$1,true)", str(run["tenant_id"]))
        await imagery.fail_pending_items(
            conn,
            run["id"],
            reason,
        )
        await imagery.fail_run(
            conn,
            run["id"],
            reason,
        )


async def defer(conn, run, hold):
    count = run["cdse_retry_attempts"]
    delay = max(hold.delay, min(300, 5 * 2 ** min(count, 8)))
    if count < MAX_ATTEMPTS and math.isfinite(delay) and delay <= MAX_AGE:
        async with conn.transaction():
            await conn.execute(
                "SELECT set_config('app.current_tenant',$1,true)", str(run["tenant_id"])
            )
            scheduled = await imagery.defer_run(
                conn,
                run["id"],
                hold.reason,
                delay,
                float(MAX_AGE),
                json.dumps(hold.pending_plan) if hold.pending_plan is not None else None,
            )
            if scheduled:
                await imagery.reset_items(
                    conn,
                    run["id"],
                    hold.reason,
                )
                return
    await fail(conn, run, "cdse_retry_exhausted:" + hold.reason)
