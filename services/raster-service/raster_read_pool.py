"""Opt-in, bounded ASGI read connections. Workers, writes and other loops stay direct."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

logger = logging.getLogger("raster-service.read-pool")
_active = {}


@asynccontextmanager
async def serve(dsn):
    """Register a pool only on the loop serving this application, until its shutdown."""
    size = int(os.getenv("RASTER_READ_POOL_SIZE", "0"))
    if not 0 <= size <= 16:
        raise ValueError("RASTER_READ_POOL_SIZE must be 0 through 16 per ASGI process")
    if not size or not dsn:
        yield
        return
    import asyncpg

    loop = asyncio.get_running_loop()
    if loop in _active:
        raise RuntimeError("raster read pool already active on this loop")
    pool = await asyncpg.create_pool(dsn, min_size=0, max_size=size, statement_cache_size=0)
    _active[loop] = (dsn, pool)
    try:
        yield
    finally:
        del _active[loop]
        try:
            await asyncio.wait_for(pool.close(), 5)
        except TimeoutError:
            pool.terminate()


class _ReadLease:
    """Lease for ownership, asset and date lookups; close returns it to asyncpg."""

    def __init__(self, pool, connection):
        self._pool = pool
        self._connection = connection
        self.fetchval = connection.fetchval
        self.fetchrow = connection.fetchrow
        self.execute = connection.execute

    async def fetch(self, query, *args):
        return await self._connection.fetch(query, *args)

    async def close(self):
        # asyncpg releases under shield and resets session GUCs; on reset failure
        # asyncpg discards the connection instead of handing it to another tenant.
        try:
            await self._pool.release(self._connection, timeout=5)
        except Exception as exc:
            # asyncpg terminates a backend on reset failure. Preserve an active
            # request error/cancellation (and never turn a correct read into 500).
            # CancelledError inherits BaseException and is deliberately not caught.
            logger.warning("raster read pool release failed: %s", type(exc).__name__)


async def connect(dsn, direct):
    entry = _active.get(asyncio.get_running_loop())
    if entry is None or entry[0] != dsn:
        return await direct()
    pool = entry[1]
    try:
        connection = await pool.acquire(timeout=5)
    except Exception as exc:
        # Match existing "unavailable" behavior without falling through to an
        # unbounded direct connection on a busy or unavailable database.
        logger.warning("raster read pool acquire failed: %s", type(exc).__name__)
        return None
    return _ReadLease(pool, connection)
