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
            assert len(ndvi_batch._summaries) == 256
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
    from geo_summary_store import serve_snapshots

    payloads, installed = [b"bad", b"bad", b"one", b"one", b"two", b"two"], []

    async def fetch(_tenant):
        return payloads.pop(0)

    def install(_tenant, _secret, payload):
        installed.append(payload)
        if payload == b"bad":
            raise ValueError("not this process's snapshot yet")
        return 1

    monkeypatch.setattr(ndvi_batch, "install_snapshot", install)

    async def run():
        token = REQ_TENANT.set("a")
        try:
            with serve_snapshots(bytes(32), fetch):
                return [await warm_tenant("a") for _ in range(6)]
        finally:
            REQ_TENANT.reset(token)

    assert asyncio.run(run()) == [0, 0, 1, 0, 1, 0]
    # What failed to install is tried again.
    assert installed == [b"bad", b"bad", b"one", b"two"]
