"""The job that keeps the snapshots prepared: its settings, its loop and what it does with images.

Claiming a tenant and choosing its rows are PostgreSQL's part: test_ndvi_batch_pg.py.
"""

import asyncio
import logging
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import copy_context
from types import SimpleNamespace
from uuid import uuid4

import db_persist
import geo_snapshot_job as job
import ndvi_batch
import numpy as np
import pytest
import raster_field_runtime as runtime
import rasterio
from geo_prepared import Snapshot
from raster_security_context import REQ_TENANT
from test_geo_cold import _image, _row, _store

pytestmark = pytest.mark.unit


@pytest.fixture
def images(tmp_path):
    (tmp_path / "images").mkdir()
    return tmp_path / "images"


@pytest.fixture
def opened(monkeypatch):
    seen, real = [], rasterio.open
    monkeypatch.setattr(
        rasterio, "open", lambda p, *a, **k: seen.append(str(p)) or real(p, *a, **k)
    )
    return seen


def _rows(monkeypatch, tenants, more=False):
    """What the database would hand out: {tenant: {field: [rows]}}, an exception, or None."""

    @asynccontextmanager
    async def claimed(tenant):
        rows = tenants[tenant]
        if isinstance(rows, Exception):
            raise rows
        yield None if rows is None else (rows, more)

    monkeypatch.setattr(job, "_claimed", claimed)


def _passes(store, tenants, times=1):
    pool, blank = ThreadPoolExecutor(1), {}

    async def go():
        def run(work, *args):
            call = copy_context().run
            return asyncio.get_running_loop().run_in_executor(pool, call, work, *args)

        return [await job._pass(store, tenants, run, blank) for _ in range(times)]

    try:
        return asyncio.run(go())
    finally:
        pool.shutdown()


def _held(store, tenant):
    payload = store._fetch(tenant)
    return sorted(s["mean"] for s in Snapshot(store.key).restore(tenant, payload).values())


def _field(images, tenant, name, value, day="2026-10-02", **changes):
    path = images / f"{name}-{day}.tif"
    _image(path, value)
    return _row(path, name, day) | {"tenant_id": tenant} | changes


def test_a_pass_prepares_and_the_next_one_opens_only_what_is_new(
    tmp_path, images, opened, monkeypatch, caplog
):
    tenant, store = str(uuid4()), _store(tmp_path)
    rows = {f"f{i}": [_field(images, tenant, f"f{i}", 0.1 + i / 10)] for i in range(3)}
    _rows(monkeypatch, {tenant: rows})
    caplog.set_level(logging.INFO, "raster-service.prepared")
    opened.clear()
    first, again = _passes(store, [tenant], 2)
    assert first == Counter(fields=3, opened=3) and again == Counter(fields=3)
    assert _held(store, tenant) == [0.1, 0.2, 0.3] and len(opened) == 3
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2 and "tenants=1 fields=3 opened=3 seconds=" in lines[0]
    assert tenant not in caplog.text and store.key.hex() not in caplog.text
    # A process started later knows them too; a new image and a new boundary are read, no other.
    rows["f0"].insert(0, _field(images, tenant, "f0", 0.9, "2026-10-07"))
    rows["f1"][0]["geometry_revision"] = 2
    assert _passes(store, [tenant]) == [Counter(fields=3, opened=2)]
    assert _held(store, tenant) == [0.2, 0.3, 0.9]


def test_the_job_leaves_the_figures_requests_have_read(tmp_path, images, monkeypatch):
    """256 fields of one tenant would otherwise push out what the live requests just read."""
    tenant, store = str(uuid4()), _store(tmp_path)
    _rows(monkeypatch, {tenant: {"f": [_field(images, tenant, "f", 0.5)]}})
    ndvi_batch._summaries.clear()
    _passes(store, [tenant])
    assert not ndvi_batch._summaries and tenant not in ndvi_batch._prepared


def test_a_field_or_tenant_that_fails_stops_no_other(tmp_path, images, monkeypatch, caplog):
    down, busy, tenant, last = (str(uuid4()) for _ in range(4))
    store = _store(tmp_path)
    rows = {n: [_field(images, tenant, n, 0.5)] for n in ("broken", "gone", "good")}
    (images / "broken-2026-10-02.tif").write_bytes(b"not an image")
    (images / "gone-2026-10-02.tif").unlink()
    everyone = {
        down: ConnectionError("password=canary"),
        busy: None,
        tenant: rows,
        last: {"f": [_field(images, last, "f", 0.7)]},
    }
    _rows(monkeypatch, everyone)
    (total,) = _passes(store, list(everyone))
    assert _held(store, tenant) == [0.5] and _held(store, last) == [0.7]
    assert store._fetch(down) is None and store._fetch(busy) is None
    assert (total["tenants_failed"], total["busy"], total["unprepared"]) == (1, 1, 2)
    (line,) = caplog.records
    assert line.levelname == "WARNING" and "ConnectionError=1" in line.getMessage()
    assert "canary" not in caplog.text and str(images) not in caplog.text


def test_the_days_a_request_would_pass_over_are_prepared_with_the_one_it_takes(
    tmp_path, images, opened, monkeypatch
):
    tenant, store = str(uuid4()), _store(tmp_path)
    refused = _field(images, tenant, "f", 0.8, "2026-10-09", valid_pixel_ratio=None)
    empty = _field(images, tenant, "f", np.nan, "2026-10-08")
    taken = _field(images, tenant, "f", 0.5, "2026-10-07")
    older = _field(images, tenant, "f", 0.2, "2026-10-06")
    _rows(monkeypatch, {tenant: {"f": [refused, empty, taken, older]}})
    opened.clear()
    first, again = _passes(store, [tenant], 2)
    assert _held(store, tenant) == [0.5, 0.8]
    assert (first["opened"], again["opened"]) == (3, 0), "an empty image is not opened every pass"


def test_what_does_not_fit_is_left_to_the_requests(tmp_path, images, monkeypatch):
    tenant, store = str(uuid4()), _store(tmp_path)
    rows = {f"f{i}": [_field(images, tenant, f"f{i}", i / 10)] for i in range(5)}
    _rows(monkeypatch, {tenant: rows}, more=True)
    monkeypatch.setattr(job, "_ENTRIES_MOST", 3)
    (total,) = _passes(store, [tenant])
    assert _held(store, tenant) == [0.0, 0.1, 0.2] and total["left_out"] == 1


def test_a_pass_out_of_time_keeps_what_was_prepared(tmp_path, images, monkeypatch):
    tenant, store = str(uuid4()), _store(tmp_path)
    rows = {n: [_field(images, tenant, n, v)] for n, v in (("a", 0.1), ("b", 0.2), ("c", 0.3))}
    _rows(monkeypatch, {tenant: rows})
    _passes(store, [tenant])
    rows["a"][0] = _field(images, tenant, "a", 0.9)
    clock = iter([0.0, 0.0, 0.0, job._SECONDS + 1.0] + [100.0] * 9)
    monkeypatch.setattr(job, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    (total,) = _passes(store, [tenant])
    assert total["unfinished"] == 1 and total["fields"] == 1
    assert {0.2, 0.3, 0.9} <= set(_held(store, tenant))


def test_a_damaged_snapshot_is_made_again_and_an_equal_one_is_not(tmp_path, images, monkeypatch):
    tenant, store = str(uuid4()), _store(tmp_path)
    _rows(monkeypatch, {tenant: {"f": [_field(images, tenant, "f", 0.5)]}})
    _passes(store, [tenant])
    path = store.root / f"{tenant}.ndvi"
    kept = path.stat().st_ino
    _passes(store, [tenant])
    assert path.stat().st_ino == kept
    path.write_bytes(b"x" * 100)
    _passes(store, [tenant])
    assert _held(store, tenant) == [0.5]
    # Nothing to prepare any more: requests match nothing in it, and an empty one is not written.
    _rows(monkeypatch, {tenant: {}})
    assert _passes(store, [tenant]) == [Counter()]


def _configured(monkeypatch, every="60", tenants=None):
    monkeypatch.setenv("RASTER_NDVI_SNAPSHOT_INTERVAL_SECONDS", every)
    monkeypatch.setenv("RASTER_NDVI_SNAPSHOT_TENANTS", tenants or str(uuid4()))
    monkeypatch.setattr(db_persist, "DATABASE_URL", "postgresql://nowhere")


def test_a_stop_in_the_middle_leaves_the_last_snapshot_and_does_not_wait(
    tmp_path, images, monkeypatch
):
    tenant, store = str(uuid4()), _store(tmp_path)
    rows = {"f": [_field(images, tenant, "f", 0.5)]}
    _rows(monkeypatch, {tenant: rows})
    _passes(store, [tenant])
    before = store._fetch(tenant)
    rows["f"] = [_field(images, tenant, "f", 0.9)]
    reading, go_on, real = threading.Event(), threading.Event(), ndvi_batch._measure

    def slow(uri):
        reading.set()
        go_on.wait(20)
        return real(uri)

    monkeypatch.setattr(ndvi_batch, "_measure", slow)
    _configured(monkeypatch, tenants=tenant)

    async def go():
        loop = asyncio.get_running_loop()
        async with job.running(store):
            await loop.run_in_executor(None, reading.wait, 10)
            began = loop.time()
        return loop.time() - began

    try:
        assert asyncio.run(go()) < 1
    finally:
        go_on.set()
    assert store._fetch(tenant) == before
    assert [p.name for p in store.root.iterdir()] == [f"{tenant}.ndvi"]


def test_the_job_runs_at_start_and_again(tmp_path, images, monkeypatch):
    first, second = str(uuid4()), str(uuid4())
    store, passes = _store(tmp_path), []
    _configured(monkeypatch, "30", f" {second},{first}, {first},")

    async def counted(where, tenants, run, blank):
        passes.append(tenants)

    monkeypatch.setattr(job, "_pass", counted)
    real = asyncio.sleep

    async def soon(seconds):
        assert seconds == 30
        await real(0)

    monkeypatch.setattr(job.asyncio, "sleep", soon)

    async def go():
        async with job.running(store):
            for _ in range(20):
                await real(0)

    asyncio.run(go())
    assert len(passes) > 1 and passes[0] == sorted((first, second))


def test_off_by_default_and_half_a_configuration_stops_the_service(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setattr(job, "_pass", lambda *a: pytest.fail("off"))

    async def start(where):
        async with job.running(where):
            await asyncio.sleep(0)

    monkeypatch.delenv("RASTER_NDVI_SNAPSHOT_INTERVAL_SECONDS", raising=False)
    asyncio.run(start(None))
    for every in ("", "0"):
        monkeypatch.setenv("RASTER_NDVI_SNAPSHOT_INTERVAL_SECONDS", every)
        asyncio.run(start(store))
    for every, tenants in (
        ("29", None),
        ("86401", None),
        ("-1", None),
        ("nan", None),
        ("soon", None),
        ("60", " , "),
        ("60", "not-a-tenant"),
    ):
        _configured(monkeypatch, every, tenants)
        with pytest.raises(ValueError):
            asyncio.run(start(store))
    _configured(monkeypatch)
    with pytest.raises(ValueError, match="directory"):
        asyncio.run(start(None))
    monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    with pytest.raises(ValueError, match="database"):
        asyncio.run(start(store))


def test_a_changed_definition_of_the_figures_needs_a_new_snapshot_version(images):
    """The job keeps the figures of an unchanged image from one release to the next.

    When this fails, raise the version in ``Snapshot._tag`` together with the numbers here.
    """
    path = images / "f.tif"
    _image(path, 0.0)
    with rasterio.open(path, "r+") as dst:
        dst.write((np.arange(16, dtype="float32").reshape(4, 4) ** 1.5 / 97), 1)
    assert ndvi_batch._measure(path.as_uri()) == ({"min": 0.0, "mean": 0.2436, "max": 0.5989}, True)
    assert Snapshot(b"k" * 32)._tag("t", b"").hex().startswith("16d00a712a8aff6e")


def test_requests_find_what_the_job_prepared(tmp_path, images, monkeypatch):
    from geo_summary_store import serve_snapshots, warm_tenant

    tenant, store = str(uuid4()), _store(tmp_path)
    rows = {"f": [_field(images, tenant, "f", 0.5)]}
    _rows(monkeypatch, {tenant: rows})
    _passes(store, [tenant])
    monkeypatch.setattr(rasterio, "open", lambda *a: pytest.fail("prepared, yet reopened"))

    async def ask():
        REQ_TENANT.set(tenant)
        with serve_snapshots(store.key, store.fetch):
            assert await warm_tenant(tenant) == 1
            return await ndvi_batch._first_local(rows, tenant, runtime.read_resolved_grid)

    assert asyncio.run(ask())["f"][1]["stats"]["mean"] == 0.5
