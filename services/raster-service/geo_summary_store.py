"""Opt-in tenant snapshot reader registered for one ASGI application lifespan."""

import asyncio
import logging
from contextlib import contextmanager

import ndvi_batch
from raster_security_context import REQ_TENANT

_readers = {}
_log = logging.getLogger("raster-service.prepared")


@contextmanager
def serve_snapshots(secret, fetch):
    """Trusted bootstrap only. fetch(tenant) returns bounded, signed bytes or None."""
    loop = asyncio.get_running_loop()
    if loop in _readers or not callable(fetch) or type(secret) is not bytes or len(secret) < 32:
        raise ValueError("invalid snapshot reader")
    _readers[loop] = (secret, fetch, {}, set())
    try:
        yield
    finally:
        for task in _readers.pop(loop)[2].values():
            task.cancel()
        ndvi_batch.forget_snapshots()


async def warm_tenant(tenant):
    """Cache misses and unavailable snapshots fall back to normal resolved file reads."""
    reader = _readers.get(asyncio.get_running_loop())
    if not reader or not tenant or tenant != REQ_TENANT.get():
        return 0
    secret, fetch, reading, late = reader
    # While a read that somebody has already waited for in vain is still out, the volume hangs:
    # nobody waits again. Once it is back, its bytes are used and the volume with it.
    if any(not task.done() for task in late):
        return 0
    late.clear()
    task = reading.get(tenant)
    if task is None:
        task = reading[tenant] = asyncio.ensure_future(fetch(tenant))
    try:
        await asyncio.wait({task}, timeout=0.75)
        if not task.done():
            late.add(task)
            raise TimeoutError
        if reading.get(tenant) is task:
            del reading[tenant]
        payload = task.result()
        if payload is None:
            ndvi_batch.forget_snapshots(tenant)
            return 0
        return ndvi_batch.install_snapshot(tenant, secret, payload)
    except Exception as exc:
        _log.warning("NDVI snapshot unavailable (%s)", type(exc).__name__)
        return 0
