"""Self-contained regression cases for the optional NDVI snapshot reader."""

import asyncio
import secrets
from collections import OrderedDict

import ndvi_batch
import pytest
from geo_prepared import Snapshot
from geo_summary_store import serve_snapshots, warm_tenant
from raster_security_context import REQ_TENANT


def test_tenant_lifespan_and_signed_summary(monkeypatch):
    cache = OrderedDict()
    monkeypatch.setattr(ndvi_batch, "_prepared", cache)
    secret = secrets.token_bytes(32)
    key = bytes(32)
    stats = {"min": -1, "mean": 0.125, "max": 1}
    payload = Snapshot(secret).build("a", {key: stats})
    calls = []

    async def fetch(tenant):
        calls.append(tenant)
        return payload

    async def check():
        token = REQ_TENANT.set("a")
        try:
            assert await warm_tenant("a") == 0
            with serve_snapshots(secret, fetch):
                assert await warm_tenant("b") == 0
                assert not calls
                assert await warm_tenant("a") == 1
                assert cache["a"][1] == {key: stats}
                cache.clear()
                REQ_TENANT.set("b")
                assert await warm_tenant("b") == 0
                assert not cache
            assert await warm_tenant("b") == 0
            assert calls == ["a", "b"]
        finally:
            REQ_TENANT.reset(token)

    asyncio.run(check())


def test_non_native_or_modified_stats_cannot_replace_cache(monkeypatch):
    cache = OrderedDict()
    monkeypatch.setattr(ndvi_batch, "_prepared", cache)
    secret = secrets.token_bytes(32)
    payload = Snapshot(secret).build("a", {bytes(32): {"min": 0, "mean": 0.12345, "max": 1}})
    token = REQ_TENANT.set("a")
    try:
        for bad in (payload, payload[:-1], payload + b"x"):
            with pytest.raises(ValueError):
                ndvi_batch.install_snapshot("a", secret, bad)
            assert not cache
    finally:
        REQ_TENANT.reset(token)
