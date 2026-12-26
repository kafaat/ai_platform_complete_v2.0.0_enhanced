"""Opt-in tenant snapshot reader registered for one ASGI application lifespan."""

import asyncio
import logging
from contextlib import contextmanager

import ndvi_batch
from raster_security_context import REQ_TENANT

_readers = {}
_WAIT = 0.75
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
        for task in list(_readers.pop(loop)[2].values()):
            task.cancel()
        ndvi_batch.forget_snapshots()


async def _load(tenant, reader):
    """One read of the file and one installation, whoever still waits for it."""
    secret, fetch, _, late = reader
    loop = asyncio.get_running_loop()
    limit = loop.time() + _WAIT
    try:
        payload = await fetch(tenant)
        if _readers.get(loop) is not reader:
            return 0  # closed, or opened again, while the disk was answering
        if loop.time() > limit:
            # Its file may have been replaced or withdrawn meanwhile: the next request reads it.
            if asyncio.current_task() in late:
                return 0  # already reported
            raise TimeoutError
        if payload is None:
            ndvi_batch.forget_snapshots(tenant)
            return 0
        return ndvi_batch.install_snapshot(tenant, secret, payload)
    except Exception as exc:
        _log.warning("NDVI snapshot unavailable (%s)", type(exc).__name__)
        return 0


async def warm_tenant(tenant):
    """Cache misses and unavailable snapshots fall back to normal resolved file reads."""
    reader = _readers.get(asyncio.get_running_loop())
    if not reader or not tenant or tenant != REQ_TENANT.get():
        return 0
    _, _, reading, late = reader
    # While a read that somebody has already waited for in vain is still out, the volume hangs:
    # nobody waits again. Once it is back, the volume is used again.
    if late:
        return 0
    task = reading.get(tenant)
    if task is None:
        task = reading[tenant] = asyncio.ensure_future(_load(tenant, reader))

        def answered(_):
            reading.pop(tenant, None)
            late.discard(task)

        task.add_done_callback(answered)
    # Waiting this way, a request that is cancelled does not take the shared read along.
    await asyncio.wait({task}, timeout=_WAIT)
    if task.done():
        return 0 if task.cancelled() else task.result()
    if task not in late:
        late.add(task)
        _log.warning("NDVI snapshot unavailable (TimeoutError)")
    return 0
