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


def _signed(secret, tenant, mean=0.5):
    return Snapshot(secret).build(tenant, {bytes(32): {"min": 0, "mean": mean, "max": 1}})


def _shared(monkeypatch, work):
    """Run ``work(secret, warm)`` with nothing prepared; ``warm(tenant)`` is one request's task."""
    monkeypatch.setattr(ndvi_batch, "_prepared", OrderedDict())

    def warm(tenant):
        token = REQ_TENANT.set(tenant)
        try:
            return asyncio.ensure_future(warm_tenant(tenant))
        finally:
            REQ_TENANT.reset(token)

    asyncio.run(work(secrets.token_bytes(32), warm))


def test_requests_that_overlap_share_one_read_and_one_installation(monkeypatch):
    calls, installed, install = [], [], ndvi_batch.install_snapshot

    def counted(tenant, *args):
        installed.append(tenant)
        return install(tenant, *args)

    monkeypatch.setattr(ndvi_batch, "install_snapshot", counted)

    async def work(secret, warm):
        async def fetch(tenant):
            calls.append(tenant)
            await asyncio.sleep(0)
            return _signed(secret, tenant, len(calls) / 100)

        with serve_snapshots(secret, fetch):
            for _ in range(5):
                waves = [warm(tenant) for tenant in ("a", "b") for _ in range(16)]
                assert await asyncio.gather(*waves) == [1] * 32
        assert calls == installed == ["a", "b"] * 5

    _shared(monkeypatch, work)


def test_a_withdrawn_file_takes_only_its_tenants_figures(monkeypatch):
    files = {}

    async def work(secret, warm):
        async def fetch(tenant):
            return files.get(tenant)

        files.update({t: _signed(secret, t) for t in ("a", "b")})
        with serve_snapshots(secret, fetch):
            assert [await warm("a"), await warm("b")] == [1, 1]
            del files["a"]
            assert await warm("a") == 0 and list(ndvi_batch._prepared) == ["b"]

    _shared(monkeypatch, work)


def test_a_cancelled_request_takes_nobody_along_and_a_failure_is_read_again(monkeypatch):
    calls = []

    async def work(secret, warm):
        started, release = asyncio.Event(), asyncio.Event()

        async def fetch(tenant):
            calls.append(tenant)
            started.set()
            await release.wait()
            if len(calls) == 1:
                raise TimeoutError
            return _signed(secret, tenant)

        with serve_snapshots(secret, fetch):
            leader, follower = warm("a"), warm("a")
            await started.wait()
            leader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await leader
            release.set()
            assert await follower == 0 and calls == ["a"]
            assert await warm("a") == 1 and calls == ["a", "a"]

    _shared(monkeypatch, work)


def test_a_read_nobody_waited_for_does_not_answer_a_later_request(monkeypatch):
    """Its file may have been replaced or withdrawn since."""
    calls = []

    async def work(secret, warm):
        release = asyncio.Event()

        async def fetch(tenant):
            calls.append(tenant)
            await release.wait()
            return _signed(secret, tenant) if len(calls) == 1 else None

        with serve_snapshots(secret, fetch):
            left = warm("a")
            await asyncio.sleep(0.01)
            left.cancel()
            release.set()
            await asyncio.sleep(0.01)
            assert await warm("a") == 0
            assert calls == ["a", "a"] and not ndvi_batch._prepared

    _shared(monkeypatch, work)


@pytest.mark.parametrize("again", [False, True])
def test_an_answer_after_closing_installs_nothing_and_breaks_no_request(monkeypatch, again):
    async def work(secret, warm):
        release = asyncio.Event()

        async def fetch(tenant):
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass  # what a thread does: it cannot be stopped and answers all the same
            return _signed(secret, tenant)

        with serve_snapshots(secret, fetch):
            waiting = warm("a")
            await asyncio.sleep(0.01)
        if again:
            with serve_snapshots(secret, fetch):
                assert await waiting == 0 and not ndvi_batch._prepared
        else:
            assert await waiting == 0 and not ndvi_batch._prepared

    _shared(monkeypatch, work)


def test_closing_does_not_cancel_the_request_that_waits(monkeypatch):
    async def work(secret, warm):
        with serve_snapshots(secret, lambda tenant: asyncio.sleep(20)):
            waiting = warm("a")
            await asyncio.sleep(0.01)
        assert await waiting == 0

    _shared(monkeypatch, work)


@pytest.mark.parametrize("asked", [True, False])
def test_bytes_after_the_time_limit_are_not_used(monkeypatch, asked):
    """The file may have been replaced or withdrawn while the disk hung; the next request reads it."""
    calls = []

    async def work(secret, warm):
        async def fetch(tenant):
            calls.append(tenant)
            if len(calls) == 1:
                await asyncio.sleep(1)
            return _signed(secret, tenant, 0.25 * len(calls))

        with serve_snapshots(secret, fetch):
            request = warm("a")
            if asked:
                assert await request == 0
            else:
                await asyncio.sleep(0.01)
                request.cancel()
            await asyncio.sleep(1.1)
            assert not ndvi_batch._prepared
            assert await warm("a") == 1 and calls == ["a", "a"]
            assert ndvi_batch._prepared["a"][1][bytes(32)]["mean"] == 0.5

    _shared(monkeypatch, work)
