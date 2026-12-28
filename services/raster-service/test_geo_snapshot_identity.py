"""Round-trip and durability checks for private NDVI snapshots."""

import asyncio
from uuid import uuid4

import pytest
from geo_snapshot_files import Files, SnapshotDurabilityUncertain


@pytest.mark.unit
def test_unchanged_private_volume_can_publish_and_read(tmp_path):
    root = tmp_path / "snapshots"
    root.mkdir(mode=0o700)
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    tenant = str(uuid4())
    store = Files(root, key)
    assert asyncio.run(store.fetch(tenant)) is None
    store._publish(tenant, b"first")
    store._publish(tenant, b"second")
    assert asyncio.run(store.fetch(tenant)) == b"second"
    target = root / f"{tenant}.ndvi"
    assert target.stat().st_mode & 0o077 == 0
    assert list(root.iterdir()) == [target]


@pytest.mark.unit
def test_failed_publish_preserves_previous_snapshot_and_cleans_temp(tmp_path, monkeypatch):
    import os

    root = tmp_path / "snapshots"
    root.mkdir(mode=0o700)
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    tenant = str(uuid4())
    store = Files(root, key)
    store._publish(tenant, b"previous")

    def fail(*args, **kwargs):
        raise OSError("injected replace failure")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        store._publish(tenant, b"new")
    assert asyncio.run(store.fetch(tenant)) == b"previous"
    assert list(root.iterdir()) == [root / f"{tenant}.ndvi"]


@pytest.mark.unit
@pytest.mark.parametrize("stage", ["file", "directory"])
def test_fsync_failure_distinguishes_uncommitted_from_uncertain_durability(
    tmp_path, monkeypatch, stage
):
    import os
    import stat

    root = tmp_path / "snapshots"
    root.mkdir(mode=0o700)
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    tenant = str(uuid4())
    store = Files(root, key)
    store._publish(tenant, b"previous")
    fsync = os.fsync
    calls = []

    def fail_selected(fd):
        kind = "directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        calls.append(kind)
        if kind == stage:
            raise OSError("injected sync failure")
        return fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_selected)
    with pytest.raises(Exception) as caught:
        store._publish(tenant, b"new")
    if stage == "file":
        assert type(caught.value) is OSError
        assert asyncio.run(store.fetch(tenant)) == b"previous"
        assert calls == ["file"]
    else:
        # Atomic rename occurred. Do not retry or pretend the previous bytes are restored.
        assert type(caught.value) is SnapshotDurabilityUncertain
        assert asyncio.run(store.fetch(tenant)) == b"new"
        assert calls == ["file", "directory"]
    assert list(root.iterdir()) == [root / f"{tenant}.ndvi"]
