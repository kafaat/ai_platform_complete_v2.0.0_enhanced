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
    _readers[loop] = (secret, fetch)
    try:
        yield
    finally:
        del _readers[loop]


async def warm_tenant(tenant):
    """Cache misses and unavailable snapshots fall back to normal resolved file reads."""
    reader = _readers.get(asyncio.get_running_loop())
    if not reader or not tenant or tenant != REQ_TENANT.get():
        return 0
    secret, fetch = reader
    try:
        async with asyncio.timeout(0.75):
            payload = await fetch(tenant)
        if payload is None:
            return 0
        return ndvi_batch.install_snapshot(tenant, secret, payload)
    except Exception as exc:
        _log.warning("NDVI snapshot unavailable (%s)", type(exc).__name__)
        return 0
