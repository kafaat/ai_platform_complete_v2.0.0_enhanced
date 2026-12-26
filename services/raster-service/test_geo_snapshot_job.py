"""The job that keeps the snapshots prepared: its settings, its loop and what it does with images.

Claiming a tenant and choosing its rows are PostgreSQL's part: test_ndvi_batch_pg.py.
"""

import asyncio
import logging
import os
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import copy_context
from types import SimpleNamespace
from uuid import uuid4

import db_persist
import field_series
import geo_snapshot_job as job
import ndvi_batch
import numpy as np
import object_store
import pytest
import raster_field_runtime as runtime
import rasterio
from geo_prepared import MAX_BYTES, Snapshot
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
    lines = [r.getMessage() for r in caplog.records if r.name == job._log.name]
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
    *left_out, line = [r for r in caplog.records if r.name == job._log.name]
    assert [r.getMessage() for r in left_out] == [
        "NDVI snapshots: field broken is left out: RasterioIOError",
        "NDVI snapshots: field gone is left out: ValueError",
    ]
    assert line.levelname == "WARNING" and "ConnectionError=1" in line.getMessage()
    assert "canary" not in caplog.text
    assert not any(str(images) in r.getMessage() for r in (*left_out, line))


@pytest.mark.parametrize("value", [1.2, -1.5])
@pytest.mark.parametrize("cells", [1, 16])
def test_an_image_with_impossible_values_costs_only_its_own_field(
    tmp_path, images, monkeypatch, caplog, value, cells
):
    tenant, store = str(uuid4()), _store(tmp_path)
    rows = {n: [_field(images, tenant, n, v)] for n, v in (("a", 0.1), ("bad", 0.2), ("c", 0.3))}
    path = images / "bad-2026-10-02.tif"
    with rasterio.open(path, "r+") as dst:
        figures = dst.read(1)
        figures.flat[:cells] = value
        dst.write(figures, 1)
    _rows(monkeypatch, {tenant: rows})
    for total in _passes(store, [tenant], 2):
        assert (total["fields"], total["unprepared"], total["tenants_failed"]) == (3, 1, 0)
        assert _held(store, tenant) == [0.1, 0.3]
    assert "field bad is left out: ValueError" in caplog.text


def test_one_tenant_has_a_limited_time_and_the_next_has_its_own(
    tmp_path, images, monkeypatch, caplog
):
    slow, tenant = str(uuid4()), str(uuid4())
    store = _store(tmp_path)
    _rows(monkeypatch, {slow: {}, tenant: {"f": [_field(images, tenant, "f", 0.5)]}})
    ready, limits = job._claimed, []

    @asynccontextmanager
    async def claimed(asked):
        if asked == slow:
            await asyncio.sleep(20)  # a database that does not answer
        async with ready(asked) as claim:
            yield claim

    def timeout(seconds):
        limits.append(seconds)
        return real(0.2 if len(limits) == 1 else seconds)  # Only the stalled claim expires.

    real = asyncio.timeout
    monkeypatch.setattr(job, "_claimed", claimed)
    monkeypatch.setattr(job.asyncio, "timeout", timeout)
    (total,) = _passes(store, [slow, tenant])
    assert limits == [120, 120]
    assert (total["tenants_failed"], total["TimeoutError"], total["fields"]) == (1, 1, 1)
    assert store._fetch(slow) is None and _held(store, tenant) == [0.5]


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


def test_an_image_of_more_than_one_mebibyte_is_left_to_the_requests(tmp_path, images, monkeypatch):
    import layer_lookup

    tenant, store = str(uuid4()), _store(tmp_path)
    rows = {n: [_field(images, tenant, n, v)] for n, v in (("fits", 0.1), ("large", 0.2))}
    for name, size in (("fits", 1024 * 1024), ("large", 1024 * 1024 + 1)):
        os.truncate(images / f"{name}-2026-10-02.tif", size)
        row = rows[name][0]
        key = layer_lookup._local_cache_key(row, "ndvi", row["acquisition_date"], 16, tenant)
        assert bool(key) is (name == "fits")
    _rows(monkeypatch, {tenant: rows})
    (total,) = _passes(store, [tenant])
    assert _held(store, tenant) == [0.1] and total["unprepared"] == 1


def test_a_snapshot_file_of_more_than_its_size_is_not_taken(tmp_path):
    tenant, store = str(uuid4()), _store(tmp_path)
    path = store.root / f"{tenant}.ndvi"
    path.touch(0o600)
    for size, taken in ((MAX_BYTES, True), (MAX_BYTES + 1, False), (MAX_BYTES + 9, False)):
        os.truncate(path, size)
        if taken:
            assert len(store._fetch(tenant)) == size
        else:
            with pytest.raises(ValueError, match="invalid private file"):
                store._fetch(tenant)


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


@pytest.fixture
def bucket(tmp_path, monkeypatch):
    """A store on loopback that GDAL reads as /vsis3/, and the requests it was sent."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    asked = []

    class Store(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            path = tmp_path / "bucket" / self.path.split("?")[0].removeprefix("/rasters/")
            if not path.is_file():
                return self.send_error(404)
            data, span = path.read_bytes(), self.headers.get("Range")
            first, last = 0, len(data) - 1
            if span:
                first, last = (int(n) for n in span.removeprefix("bytes=").split("-"))
                last = min(last, len(data) - 1)
            self.send_response(206 if span else 200)
            self.send_header("Content-Length", str(last - first + 1))
            if span:
                self.send_header("Content-Range", f"bytes {first}-{last}/{len(data)}")
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(data[first : last + 1])

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Store)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for name, value in (
        ("AWS_S3_ENDPOINT", f"127.0.0.1:{server.server_port}"),
        ("AWS_HTTPS", "NO"),
        ("AWS_VIRTUAL_HOSTING", "FALSE"),
        ("AWS_NO_SIGN_REQUEST", "YES"),
        ("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR"),
        ("NO_PROXY", "127.0.0.1"),
        ("no_proxy", "127.0.0.1"),
    ):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(object_store, "S3_BUCKET", "rasters")
    yield tmp_path / "bucket", asked
    server.shutdown()
    server.server_close()


def _stored(root, tenant, field, value, name="ndvi_0a1b2c3d.tif", **changes):
    (root / field).mkdir(parents=True, exist_ok=True)
    _image(root / field / name, value)
    row = _row(root / field / name, field) | {"tenant_id": tenant}
    return row | {"cog_url": f"s3://rasters/{field}/{name}"} | changes


def test_images_in_the_bucket_are_prepared_and_the_store_is_not_asked_again(
    tmp_path, bucket, opened, monkeypatch
):
    from geo_summary_store import serve_snapshots, warm_tenant

    root, asked = bucket
    tenant, store = str(uuid4()), _store(tmp_path)
    rows = {
        "plain": [_stored(root, tenant, "plain", 0.5)],
        "signed": [_stored(root, tenant, "signed", -0.25, signed_ndvi_verified=True)],
    }
    _rows(monkeypatch, {tenant: rows})
    first, again = _passes(store, [tenant], 2)
    assert first == Counter(fields=2, opened=2) and again == Counter(fields=2)
    assert asked and _held(store, tenant) == [-0.25, 0.5]

    async def lookup(ids, owner):
        return rows

    monkeypatch.setattr(ndvi_batch, "select_candidates", lookup)

    async def ask():
        REQ_TENANT.set(tenant)
        with serve_snapshots(store.key, store.fetch):
            await warm_tenant(tenant)
            answer = await ndvi_batch.observe(
                list(rows), tenant, runtime.read_resolved_grid, field_series.validated_ndvi_point
            )
        return [o["point"]["mean"] for o in answer["observations"]]

    asked.clear()
    opened.clear()
    assert asyncio.run(ask()) == [0.5, -0.25] and not asked and not opened
    # Another boundary, another scene, a corrected algorithm: the row no longer says the same image.
    for change in ({"geometry_revision": 2}, {"scene_id": "t"}, {"algorithm_version": "w"}):
        rows["plain"][0] |= change
        opened.clear()  # GDAL still holds the bytes, so the store itself may hear nothing
        assert asyncio.run(ask()) == [0.5, -0.25] and len(opened) == 1


@pytest.mark.parametrize(
    "uri",
    [
        "s3://rasters/another/ndvi_0a1b2c3d.tif",
        "s3://elsewhere/f/ndvi_0a1b2c3d.tif",
        "s3://rasters/f/ndvi_latest.tif",
        "s3://rasters/f/sub/ndvi_0a1b2c3d.tif",
        "s3://rasters/f/ndvi_0a1b2c3d.tif/../x.tif",
        "s3://rasters/f/ndre_0a1b2c3d.tif",
        "https://rasters/f/ndvi_0a1b2c3d.tif",
    ],
)
def test_a_name_that_may_be_written_twice_identifies_nothing(tmp_path, monkeypatch, uri):
    import layer_lookup

    monkeypatch.setattr(object_store, "S3_BUCKET", "rasters")
    row = _row(tmp_path / "f.tif", "f") | {"cog_url": "s3://rasters/f/ndvi_0a1b2c3d.tif"}
    args = ("ndvi", row["acquisition_date"], 16, "a")
    assert layer_lookup.stored_object_key(row, *args)
    assert layer_lookup.stored_object_key(row | {"cog_url": uri}, *args) is None
    assert layer_lookup.stored_object_key(row | {"tenant_id": "b"}, *args) is None
    assert layer_lookup.stored_object_key(row | {"asset_status": "stale"}, *args) is None
    assert layer_lookup._local_cache_key(row, *args) is None, "live reads cache no remote image"


def test_every_uploaded_image_gets_a_name_of_its_own():
    """What identifies a stored image without asking the store for it."""
    import inspect

    import raster_pixel_processing

    source = inspect.getsource(raster_pixel_processing)
    uploads = source.count("object_store.upload_cog(")
    assert uploads == source.count("cog_uid = uuid.uuid4().hex[:8]") == 4
    assert source.count("{req.field_id or 'nofield'}/{req.indicator.value}_{cog_uid}.tif") == 2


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
