"""Regression cases for grouped I/O and persistent NDVI snapshots."""

import asyncio
import secrets
from collections import OrderedDict
from uuid import uuid4

import geo_snapshot_files as files
import ndvi_batch
import numpy as np
import pytest
import raster_field_runtime as runtime
import rasterio
from geo_summary_store import warm_tenant
from raster_security_context import REQ_TENANT
from rasterio.transform import from_origin

pytestmark = pytest.mark.unit


def test_preparation_survives_restart_and_file_change(tmp_path, monkeypatch):
    tenant = str(uuid4())
    path = tmp_path / "asset.tif"
    key = tmp_path / "signing"
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    root = tmp_path / "snapshots"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("RASTER_NDVI_SNAPSHOT_DIR", str(root))
    monkeypatch.setenv("RASTER_NDVI_SNAPSHOT_KEY_FILE", str(key))
    monkeypatch.setattr(ndvi_batch, "_summaries", OrderedDict())
    row = dict(
        tenant_id=tenant,
        field_id="f",
        scene_id="s",
        geometry_revision=1,
        acquisition_date="2026-10-01",
        algorithm_version="a",
        index="ndvi",
        asset_status="ready",
        cog_url=path.as_uri(),
    )

    def write(value):
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            width=4,
            height=4,
            count=1,
            dtype="float32",
            crs="EPSG:32638",
            transform=from_origin(417000, 1551000, 10, 10),
        ) as dst:
            dst.write(np.full(dst.shape, value, dtype=np.float32), 1)

    async def lookup(ids, owner):
        assert ids == ["f"] and owner == tenant
        return {"f": [row]}

    monkeypatch.setattr(ndvi_batch, "select_candidates", lookup)

    async def run():
        with files.configured_files() as store:
            with pytest.raises(ValueError):
                await store.prepare(tenant, ["f"])
            token = REQ_TENANT.set(tenant)
            try:
                assert await store.prepare(tenant, ["f"]) == 1
                assert await store.fetch(str(uuid4())) is None
            finally:
                REQ_TENANT.reset(token)
        ndvi_batch._summaries.clear()
        token = REQ_TENANT.set(tenant)
        try:
            with files.configured_files():
                assert await warm_tenant(tenant) == 1
                with monkeypatch.context() as mp:
                    mp.setattr(rasterio, "open", lambda *a: pytest.fail("unexpected reopen"))
                    result = await ndvi_batch._first_local(
                        {"f": [row]}, tenant, runtime.read_resolved_grid
                    )
                    assert result["f"][1]["stats"]["mean"] == 0.25
                write(0.75)
                result = await ndvi_batch._first_local(
                    {"f": [row]}, tenant, runtime.read_resolved_grid
                )
                assert result["f"][1]["stats"]["mean"] == 0.75
                target = root / (tenant + ".ndvi")
                target.write_bytes(b"corrupted")
                assert await warm_tenant(tenant) == 0
                target.unlink()
                target.symlink_to(key)
                assert await warm_tenant(tenant) == 0
        finally:
            REQ_TENANT.reset(token)

    write(0.25)
    asyncio.run(run())


def test_no_shortcut_for_signed_remote_or_foreign(monkeypatch):
    async def check():
        for change in (
            {"signed_ndvi_verified": True},
            {"tenant_id": "other"},
            {"cog_url": "s3://bucket/asset.tif"},
            {"field_id": "wrong"},
        ):
            row = {"tenant_id": "a", "field_id": "f", "cog_url": "file:///asset.tif", **change}
            assert (
                await ndvi_batch._first_local({"f": [row]}, "a", runtime.read_resolved_grid) == {}
            )
        assert await ndvi_batch._first_local({"f": [{}]}, "a", object()) == {}

    asyncio.run(check())


def test_bounded_chunks(monkeypatch):
    seen = []

    async def worker(fn, rows):
        seen.append(len(rows))
        return {fid: None for fid, row in rows}

    monkeypatch.setattr(runtime, "run_raster_io", worker)
    items = {
        str(i): [dict(tenant_id="a", field_id=str(i), cog_url="file:///a.tif")] for i in range(100)
    }
    assert len(asyncio.run(ndvi_batch._first_local(items, "a", runtime.read_resolved_grid))) == 100
    assert seen == [16] * 6 + [4]


def _image(path, value, count=1):
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=4,
        height=4,
        count=count,
        dtype="float32",
        crs="EPSG:32638",
        transform=from_origin(417000, 1551000, 10, 10),
    ) as dst:
        for band in range(1, count + 1):
            dst.write(np.full(dst.shape, value, dtype=np.float32), band)


def _row(path, field, day="2026-10-02", **changes):
    return dict(
        tenant_id="a",
        field_id=field,
        scene_id="s",
        geometry_revision=1,
        cog_url=path.as_uri(),
        acquisition_date=day,
        algorithm_version="v",
        index="ndvi",
        asset_status="ready",
        valid_pixel_ratio=1.0,
        field_coverage={"valid_pixel_ratio": 1.0},
        coverage_ratio=1.0,
        cloud_pct=1.0,
        qa_mask_version="sentinel2_scl/1",
        **changes,
    )


def _observe(monkeypatch, rows):
    import field_series

    async def lookup(ids, tenant):
        return rows

    monkeypatch.setattr(ndvi_batch, "select_candidates", lookup)
    monkeypatch.setattr(ndvi_batch, "_summaries", OrderedDict())
    token = REQ_TENANT.set("a")
    try:
        answer = asyncio.run(
            ndvi_batch.observe(
                list(rows), "a", runtime.read_resolved_grid, field_series.validated_ndvi_point
            )
        )
    finally:
        REQ_TENANT.reset(token)
    return {o["field_id"]: o for o in answer["observations"]}


def test_one_unreadable_image_costs_only_its_own_field_in_the_group(tmp_path, monkeypatch):
    """Neither an older day for it, nor a lost answer for the fields read beside it."""
    good, older, foreign = (tmp_path / n for n in ("good.tif", "older.tif", "foreign.tif"))
    _image(good, 0.5)
    _image(older, 0.25)
    _image(foreign, 0.75, count=2)
    broken = tmp_path / "broken.tif"
    broken.write_bytes(good.read_bytes()[:40])
    past = "2026-10-01"
    seen = _observe(
        monkeypatch,
        {
            "first": [_row(good, "first")],
            "broken": [_row(broken, "broken"), _row(older, "broken", past)],
            "bands": [_row(foreign, "bands"), _row(older, "bands", past)],
            "last": [_row(good, "last")],
            "none": [],
        },
    )
    assert seen["first"]["point"]["mean"] == seen["last"]["point"]["mean"] == 0.5
    for field in ("broken", "bands"):
        assert seen[field] == {
            "field_id": field,
            "point": None,
            "reason": "raster_image_unreadable",
        }
    assert seen["none"] == {"field_id": "none", "point": None}


def test_group_reads_an_image_once_and_only_the_newest_of_each_field(tmp_path, monkeypatch):
    new, older = tmp_path / "new.tif", tmp_path / "older.tif"
    _image(new, 0.5)
    _image(older, 0.25)
    opened, real = [], rasterio.open
    monkeypatch.setattr(
        rasterio, "open", lambda p, *a, **k: opened.append(str(p)) or real(p, *a, **k)
    )
    seen = _observe(monkeypatch, {"f": [_row(new, "f"), _row(older, "f", "2026-10-01")]})
    assert seen["f"]["point"]["mean"] == 0.5
    assert len(opened) == 1 and "new.tif" in opened[0]


@pytest.mark.parametrize("missing", ["RASTER_NDVI_SNAPSHOT_DIR", "RASTER_NDVI_SNAPSHOT_KEY_FILE"])
def test_half_a_configuration_stops_the_service_at_start(tmp_path, monkeypatch, missing):
    key, root = tmp_path / "signing", tmp_path / "snapshots"
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    root.mkdir(mode=0o700)
    monkeypatch.setenv("RASTER_NDVI_SNAPSHOT_DIR", str(root))
    monkeypatch.setenv("RASTER_NDVI_SNAPSHOT_KEY_FILE", str(key))

    async def start():
        with files.configured_files() as store:
            return store

    assert isinstance(asyncio.run(start()), files.Files)
    monkeypatch.setenv(missing, "")
    with pytest.raises(ValueError, match="incomplete"):
        asyncio.run(start())
    monkeypatch.delenv("RASTER_NDVI_SNAPSHOT_DIR")
    monkeypatch.delenv("RASTER_NDVI_SNAPSHOT_KEY_FILE")
    assert asyncio.run(start()) is None


def test_key_and_directory_must_be_private_and_apart(tmp_path):
    key, root = tmp_path / "signing", tmp_path / "snapshots"
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    root.mkdir(mode=0o700)
    assert files.Files(root, key).key == key.read_bytes()
    inside = root / "signing"
    inside.write_bytes(key.read_bytes())
    inside.chmod(0o600)
    with pytest.raises(ValueError):
        files.Files(root, inside)
    key.chmod(0o644)
    with pytest.raises(ValueError):
        files.Files(root, key)
    key.chmod(0o600)
    root.chmod(0o755)
    with pytest.raises(ValueError):
        files.Files(root, key)
    root.chmod(0o700)
    key.write_bytes(b"short")
    with pytest.raises(ValueError):
        files.Files(root, key)


def test_a_slow_or_failing_store_does_not_cost_the_answer(monkeypatch, caplog):
    from geo_summary_store import serve_snapshots

    async def slow(tenant):
        await asyncio.sleep(30)

    async def failing(tenant):
        raise OSError("disk")

    async def check():
        token = REQ_TENANT.set("a")
        try:
            for fetch in (slow, failing):
                with serve_snapshots(bytes(32), fetch):
                    assert await asyncio.wait_for(warm_tenant("a"), 5) == 0
        finally:
            REQ_TENANT.reset(token)

    asyncio.run(check())
    assert caplog.text.count("NDVI snapshot unavailable") == 2


def test_the_service_opens_the_snapshots_for_its_lifetime(tmp_path, monkeypatch):
    """Without this the settings would be accepted and nothing would ever read them."""
    import logging

    import geo_summary_store
    import raster_main_runtime

    key, root = tmp_path / "signing", tmp_path / "snapshots"
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    root.mkdir(mode=0o700)
    monkeypatch.setenv("RASTER_NDVI_SNAPSHOT_DIR", str(root))
    monkeypatch.setenv("RASTER_NDVI_SNAPSHOT_KEY_FILE", str(key))
    monkeypatch.setenv("RASTER_LAYER_EVICT_ENABLED", "false")
    monkeypatch.setenv("RASTER_OBSERVATION_SWEEP_ENABLED", "false")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    async def live():
        from fastapi import FastAPI

        lifespan = raster_main_runtime.make_raster_lifespan(logger=logging.getLogger("test"))
        async with lifespan(FastAPI()):
            open_readers = len(geo_summary_store._readers)
        return open_readers, len(geo_summary_store._readers)

    assert asyncio.run(live()) == (1, 0)


def test_an_empty_newest_image_leaves_the_older_day_its_own_reading(tmp_path, monkeypatch):
    blank, older = tmp_path / "blank.tif", tmp_path / "older.tif"
    _image(blank, np.nan)
    _image(older, 0.25)
    past = "2026-10-01"
    seen = _observe(monkeypatch, {"f": [_row(blank, "f"), _row(older, "f", past)]})
    assert (seen["f"]["point"]["mean"], seen["f"]["point"]["datetime"]) == (0.25, past)


def test_a_hundred_fields_take_seven_turns_on_the_io_workers(tmp_path, monkeypatch):
    path, turns, real = tmp_path / "good.tif", [], runtime.run_raster_io
    _image(path, 0.5)

    async def counted(fn, *args):
        turns.append(fn)
        return await real(fn, *args)

    monkeypatch.setattr(runtime, "run_raster_io", counted)
    seen = _observe(monkeypatch, {f"f{i}": [_row(path, f"f{i}")] for i in range(100)})
    assert all(o["point"]["mean"] == 0.5 for o in seen.values())
    assert len(turns) == 7


def test_what_is_prepared_and_what_is_read_back(tmp_path, monkeypatch):
    """All of the asked fields or nothing; never through a link; never beyond the cache's size."""
    from geo_prepared import Snapshot

    tenant, path = str(uuid4()), tmp_path / "good.tif"
    _image(path, 0.5)
    key, root = tmp_path / "signing", tmp_path / "snapshots"
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    root.mkdir(mode=0o700)
    store = files.Files(root, key)
    rows = {"f": [_row(path, "f") | {"tenant_id": tenant}], "bare": []}

    async def lookup(ids, owner):
        return {fid: rows[fid] for fid in ids}

    monkeypatch.setattr(ndvi_batch, "select_candidates", lookup)
    monkeypatch.setattr(ndvi_batch, "_summaries", OrderedDict())

    async def check():
        token = REQ_TENANT.set(tenant)
        try:
            with pytest.raises(ValueError, match="incomplete partition"):
                await store.prepare(tenant, ["f", "bare"])
            assert not list(root.iterdir())
            assert await store.prepare(tenant, ["f"]) == 1
            target = root / (tenant + ".ndvi")
            genuine = tmp_path / "elsewhere"
            target.rename(genuine)
            assert ndvi_batch.install_snapshot(tenant, store.key, genuine.read_bytes()) == 1
            target.symlink_to(genuine)
            with pytest.raises(OSError):
                await store.fetch(tenant)
            stats = {"min": 0.0, "mean": 0.5, "max": 1.0}
            for part in range(2):
                entries = {bytes([part, i]) + bytes(30): stats for i in range(200)}
                payload = Snapshot(store.key).build(tenant, entries)
                assert ndvi_batch.install_snapshot(tenant, store.key, payload) == 200
                # The new partition replaces the last one; no part of it stays behind.
                assert ndvi_batch._prepared[tenant][1] == entries
        finally:
            REQ_TENANT.reset(token)
        with pytest.raises(ValueError, match="tenant context mismatch"):
            ndvi_batch.install_snapshot(tenant, store.key, payload)

    asyncio.run(check())


def test_groups_of_images_are_read_side_by_side(tmp_path, monkeypatch):
    """One after another, a slow disk would be waited for once per image."""
    import threading

    together = threading.Barrier(2, timeout=5)

    def slow(layers):
        together.wait()
        return {fid: "read" for fid, _ in layers}

    monkeypatch.setattr(ndvi_batch, "_read_group", slow)
    rows = {
        f"f{i}": [{"field_id": f"f{i}", "tenant_id": "t", "cog_url": f"file:///x/{i}.tif"}]
        for i in range(32)
    }
    read = asyncio.run(ndvi_batch._first_local(rows, "t", runtime.read_resolved_grid))
    assert read == dict.fromkeys(rows, "read")


def test_the_same_summaries_are_installed_once(monkeypatch):
    """Installed on every request, stale ones would push other tenants' live summaries out."""
    from geo_prepared import Snapshot
    from geo_summary_store import serve_snapshots

    def signed(mean):
        return Snapshot(bytes(32)).build("a", {bytes(32): {"min": 0.0, "mean": mean, "max": 1.0}})

    one, two = signed(0.1), signed(0.2)
    payloads, installed = [b"bad", b"bad", one, one, two, two], []

    async def fetch(_tenant):
        return payloads.pop(0)

    restore = Snapshot.restore

    def counted(self, tenant, payload):
        installed.append(payload)
        return restore(self, tenant, payload)

    monkeypatch.setattr(Snapshot, "restore", counted)

    async def run():
        token = REQ_TENANT.set("a")
        try:
            with serve_snapshots(bytes(32), fetch):
                return [await warm_tenant("a") for _ in range(6)]
        finally:
            REQ_TENANT.reset(token)

    assert asyncio.run(run()) == [0, 0, 1, 0, 1, 0]
    # What failed to install is tried again.
    assert installed == [b"bad", b"bad", one, two]


def _store(tmp_path):
    key, root = tmp_path / "signing", tmp_path / "snapshots"
    key.write_bytes(secrets.token_bytes(32))
    key.chmod(0o600)
    root.mkdir(mode=0o700)
    return files.Files(root, key)


def _as_tenant(tenant, work):
    """Run one coroutine function in the tenant's context, as the route does."""

    async def run():
        token = REQ_TENANT.set(tenant)
        try:
            return await work()
        finally:
            REQ_TENANT.reset(token)

    return asyncio.run(run())


def _prepared_field(tmp_path, monkeypatch, tenant):
    """One field with one image in the shared image directory, and a snapshot of it on disk."""
    images = tmp_path / "images"
    images.mkdir()
    _image(images / "f.tif", 0.5)
    rows = {"f": [_row(images / "f.tif", "f") | {"tenant_id": tenant}]}

    async def lookup(ids, owner):
        return rows

    monkeypatch.setattr(ndvi_batch, "select_candidates", lookup)
    monkeypatch.setattr(ndvi_batch, "_summaries", OrderedDict())
    return images, rows, _store(tmp_path)


def test_prepared_figures_outlive_a_full_cache_of_live_ones(tmp_path, monkeypatch):
    """Evicted by other tenants' reads, they stayed away for the life of the process."""
    from geo_summary_store import serve_snapshots

    tenant = str(uuid4())
    _, rows, store = _prepared_field(tmp_path, monkeypatch, tenant)

    async def work():
        await store.prepare(tenant, ["f"])
        ndvi_batch._summaries.clear()
        with serve_snapshots(store.key, store.fetch):
            await warm_tenant(tenant)
            for i in range(256):
                ndvi_batch._summaries[i.to_bytes(32, "big")] = (("mean", 0.1),)
            while len(ndvi_batch._summaries) > 256:
                ndvi_batch._summaries.popitem(last=False)
            live = dict(ndvi_batch._summaries)
            await warm_tenant(tenant)
            monkeypatch.setattr(rasterio, "open", lambda *a: pytest.fail("prepared, yet reopened"))
            read = await ndvi_batch._first_local(rows, tenant, runtime.read_resolved_grid)
            assert read["f"][1]["stats"]["mean"] == 0.5
            assert dict(ndvi_batch._summaries) == live, "prepared figures pushed live ones out"

    _as_tenant(tenant, work)


def test_a_file_of_another_field_does_not_void_what_is_prepared(tmp_path, monkeypatch):
    """The images of all tenants lie in one directory, where a new one arrives at any moment."""
    from geo_summary_store import serve_snapshots

    tenant = str(uuid4())
    images, rows, store = _prepared_field(tmp_path, monkeypatch, tenant)

    async def work():
        await store.prepare(tenant, ["f"])
        ndvi_batch._summaries.clear()
        _image(images / "another.tif", 0.9)
        with serve_snapshots(store.key, store.fetch):
            await warm_tenant(tenant)
            with monkeypatch.context() as mp:
                mp.setattr(rasterio, "open", lambda *a: pytest.fail("prepared, yet reopened"))
                read = await ndvi_batch._first_local(rows, tenant, runtime.read_resolved_grid)
                assert read["f"][1]["stats"]["mean"] == 0.5
            # A mask, statistics or overviews beside the image itself change what it says.
            opened, real = [], rasterio.open
            monkeypatch.setattr(rasterio, "open", lambda p: opened.append(p) or real(p))
            for companion in (".msk", ".aux.xml", ".ovr", ".MSK", ".AUX.XML", ".OVR"):
                beside = images / f"f.tif{companion}"
                beside.write_bytes(b"")
                await ndvi_batch._first_local(rows, tenant, runtime.read_resolved_grid)
                assert opened, companion
                beside.unlink()
                opened.clear()

    _as_tenant(tenant, work)


def test_prepared_figures_are_only_the_tenants_own_and_leave_with_the_reader(tmp_path, monkeypatch):
    from geo_summary_store import serve_snapshots

    tenant, other = str(uuid4()), str(uuid4())
    _, rows, store = _prepared_field(tmp_path, monkeypatch, tenant)

    async def work():
        await store.prepare(tenant, ["f"])
        ndvi_batch._summaries.clear()
        payload = await store.fetch(tenant)
        with pytest.raises(ValueError, match="invalid binding"):
            token = REQ_TENANT.set(other)
            try:
                ndvi_batch.install_snapshot(other, store.key, payload)
            finally:
                REQ_TENANT.reset(token)
        with serve_snapshots(store.key, store.fetch):
            await warm_tenant(tenant)
            assert list(ndvi_batch._prepared) == [tenant]
            for _ in range(40):
                name = str(uuid4())
                token = REQ_TENANT.set(name)
                try:
                    stats = {bytes(32): {"min": 0.0, "mean": 0.5, "max": 1.0}}
                    signed = files_snapshot(store.key).build(name, stats)
                    ndvi_batch.install_snapshot(name, store.key, signed)
                finally:
                    REQ_TENANT.reset(token)
            assert len(ndvi_batch._prepared) == ndvi_batch._PREPARED_TENANTS
            # Forgotten for forty others, and taken from the file again when it is asked.
            assert tenant not in ndvi_batch._prepared
            assert await warm_tenant(tenant) == 1
            (store.root / (tenant + ".ndvi")).unlink()
            await warm_tenant(tenant)
            assert tenant not in ndvi_batch._prepared, "withdrawn by the operator, still served"
        assert not ndvi_batch._prepared

    from geo_prepared import Snapshot as files_snapshot

    _as_tenant(tenant, work)


def test_a_new_preparation_reads_the_images_and_not_the_last_preparation(tmp_path, monkeypatch):
    tenant = str(uuid4())
    _, _, store = _prepared_field(tmp_path, monkeypatch, tenant)
    from geo_prepared import Snapshot

    async def work():
        await store.prepare(tenant, ["f"])
        (key,) = Snapshot(store.key).restore(tenant, await store.fetch(tenant))
        wrong = Snapshot(store.key).build(tenant, {key: {"min": 0.1, "mean": 0.1, "max": 0.1}})
        ndvi_batch.install_snapshot(tenant, store.key, wrong)
        await store.prepare(tenant, ["f"])
        made = Snapshot(store.key).restore(tenant, await store.fetch(tenant))
        assert made[key]["mean"] == 0.5

    _as_tenant(tenant, work)


def test_a_hanging_volume_is_waited_for_once(tmp_path, monkeypatch):
    """Each request used to pay the whole wait, and each left one more thread behind."""
    import threading
    import time

    from geo_summary_store import serve_snapshots

    tenant, other = str(uuid4()), str(uuid4())
    _, _, store = _prepared_field(tmp_path, monkeypatch, tenant)
    back, started, real = threading.Event(), [], files._read

    def hanging(path, maximum, **where):
        started.append(path)
        back.wait(20)
        return real(path, maximum, **where)

    async def timed(name):
        token = REQ_TENANT.set(name)
        start = time.perf_counter()
        try:
            return await warm_tenant(name), time.perf_counter() - start
        finally:
            REQ_TENANT.reset(token)

    async def work():
        await store.prepare(tenant, ["f"])
        monkeypatch.setattr(files, "_read", hanging)
        try:
            with serve_snapshots(store.key, store.fetch):
                first = await timed(tenant)
                assert first[0] == 0 and 0.7 < first[1] < 2
                rest = await asyncio.gather(*(timed(n) for n in [tenant, other] * 10))
                assert max(spent for _, spent in rest) < 0.3
                assert len(started) == 1
                back.set()
                await asyncio.sleep(0.2)
                # The late bytes are not used; the volume is.
                assert tenant not in ndvi_batch._prepared
                assert (await timed(tenant))[0] == 1 and len(started) == 2
                # Requests that arrive together share one read of the file.
                started.clear()
                await asyncio.gather(*(timed(tenant) for _ in range(20)))
                assert len(started) == 1
        finally:
            back.set()

    _as_tenant(tenant, work)


def test_a_snapshot_does_not_queue_behind_the_services_other_threads(tmp_path, monkeypatch):
    """Uploads, catalogue searches and storage checks share the loop's own few threads."""
    import threading

    from geo_summary_store import serve_snapshots

    tenant = str(uuid4())
    _, _, store = _prepared_field(tmp_path, monkeypatch, tenant)
    done = threading.Event()

    async def work():
        await store.prepare(tenant, ["f"])
        busy = [asyncio.ensure_future(asyncio.to_thread(done.wait, 10)) for _ in range(64)]
        await asyncio.sleep(0.05)
        try:
            with serve_snapshots(store.key, store.fetch):
                assert await warm_tenant(tenant) == 1
        finally:
            done.set()
            await asyncio.gather(*busy)

    _as_tenant(tenant, work)


def test_a_key_behind_a_link_opens_and_still_must_lie_outside(tmp_path):
    """Secret mounts (Kubernetes, Docker) present the key as a link into a hidden directory."""
    store = _store(tmp_path)
    real = tmp_path / "signing"
    link = tmp_path / "mounted"
    link.symlink_to(real)
    assert files.Files(store.root, link).key == real.read_bytes()
    hidden = store.root / "hidden"
    hidden.write_bytes(real.read_bytes())
    hidden.chmod(0o600)
    outside, inside = tmp_path / "points_inside", store.root / "points_outside"
    outside.symlink_to(hidden)
    inside.symlink_to(real)
    for path in (outside, inside):
        with pytest.raises(ValueError, match="separate key"):
            files.Files(store.root, path)
    real.chmod(0o644)
    with pytest.raises(ValueError, match="invalid private file"):
        files.Files(store.root, link)


def test_what_a_preparation_job_refuses(tmp_path, monkeypatch):
    """Nothing is published unless every condition of the whole partition holds."""
    import indicator_grid

    tenant = str(uuid4())
    images, rows, store = _prepared_field(tmp_path, monkeypatch, tenant)
    layer = rows["f"][0]

    async def refused(match, change=None, ids=("f",), kind=ValueError):
        monkeypatch.setitem(rows, "f", [layer | (change or {})])
        with pytest.raises(kind, match=match):
            await store.prepare(tenant, list(ids))
        assert not list(store.root.iterdir())

    async def work():
        await refused("duplicate field", ids=("f", "f"))
        await refused("at most 100", ids=[f"f{i}" for i in range(101)])
        await refused("at least 1", ids=())
        await refused("incomplete partition", {"field_id": "another"})
        await refused("ineligible source", {"cog_url": "s3://bucket/f.tif"})
        await refused("ineligible source", {"tenant_id": str(uuid4())})
        await refused("ineligible source", {"algorithm_version": None})
        blank, double = images / "blank.tif", images / "double.tif"
        _image(blank, np.nan)
        _image(double, 0.5, count=2)
        await refused("unstable source", {"cog_url": blank.as_uri()})
        await refused("unexpected band", {"cog_url": double.as_uri()}, kind=OSError)
        await refused("ineligible source", {"cog_url": (images / "gone.tif").as_uri()})
        measure = indicator_grid.source_pixel_stats

        def replaced(src, **kw):
            seen = measure(src, **kw)
            _image(images / "f.tif", 0.7)
            return seen

        with monkeypatch.context() as mp:
            mp.setattr(indicator_grid, "source_pixel_stats", replaced)
            await refused("replaced while it was read", kind=OSError)
        for name in ("../x", tenant.upper(), "a"):
            with pytest.raises(ValueError):
                await store.prepare(name, ["f"])
        with pytest.raises(ValueError, match="tenant mismatch"):
            await store.prepare(str(uuid4()), ["f"])
        with pytest.raises(ValueError, match="invalid scope"):
            ndvi_batch.export_snapshot(tenant, store.key, [])

    _as_tenant(tenant, work)


def test_a_publication_that_fails_leaves_the_last_snapshot_whole(tmp_path, monkeypatch):
    import os

    tenant = str(uuid4())
    images, _, store = _prepared_field(tmp_path, monkeypatch, tenant)

    async def work():
        await store.prepare(tenant, ["f"])
        whole = await store.fetch(tenant)
        _image(images / "f.tif", 0.75)
        for step in ("fsync", "replace"):
            with monkeypatch.context() as mp:

                def full(*a, **k):
                    raise OSError(28, "no space left")

                mp.setattr(os, step, full)
                with pytest.raises(OSError, match="no space left"):
                    await store.prepare(tenant, ["f"])
            assert await store.fetch(tenant) == whole
            assert [p.name for p in store.root.iterdir()] == [tenant + ".ndvi"]
        # Prepared again without a change, the file is the same; with one, it is replaced.
        await store.prepare(tenant, ["f"])
        assert await store.fetch(tenant) != whole

    _as_tenant(tenant, work)


@pytest.mark.parametrize("damage", ["cut short", "block overwritten", "empty", "directory"])
def test_an_image_damaged_behind_a_sound_header_is_unreadable(tmp_path, monkeypatch, damage):
    """An interrupted download or a full disk leaves the header and loses the pixels."""
    path = tmp_path / "damaged.tif"
    values = np.random.default_rng(9).uniform(-0.2, 0.9, (256, 256)).astype(np.float32)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=256,
        height=256,
        count=1,
        dtype="float32",
        crs="EPSG:32638",
        transform=from_origin(417000, 1551000, 10, 10),
        tiled=True,
        blockxsize=64,
        blockysize=64,
        compress="deflate",
    ) as dst:
        dst.write(values, 1)
    whole = path.read_bytes()
    if damage == "cut short":
        path.write_bytes(whole[: int(len(whole) * 0.95)])
        with rasterio.open(path) as src:
            assert src.shape == (256, 256), "the header alone looks sound"
    elif damage == "block overwritten":
        middle = len(whole) // 2
        path.write_bytes(whole[:middle] + bytes(400) + whole[middle + 400 :])
    else:
        path.unlink()
        path.mkdir() if damage == "directory" else path.touch()
    older = tmp_path / "older.tif"
    _image(older, 0.25)
    seen = _observe(monkeypatch, {"f": [_row(path, "f"), _row(older, "f", "2026-10-01")]})
    assert (seen["f"]["point"], seen["f"]["reason"]) == (None, "raster_image_unreadable")
