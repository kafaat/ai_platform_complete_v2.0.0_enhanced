"""Private NDVI storage must retain its qualified directory identity."""

import asyncio
from uuid import uuid4

import pytest
from geo_snapshot_files import Files, SnapshotDurabilityUncertain


@pytest.mark.unit
@pytest.mark.parametrize("operation", ["fetch", "publish"])
@pytest.mark.parametrize("replacement", ["symlink", "directory", "public"])
def test_replaced_private_volume_fails_closed(tmp_path, replacement, operation):
    root = tmp_path / "snapshots"
    root.mkdir(mode=0o700)
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    store = Files(root, key)
    tenant = str(uuid4())
    if replacement == "symlink":
        root.rename(tmp_path / "original")
        actual = tmp_path / "alternate"
        actual.mkdir(mode=0o700)
        root.symlink_to(actual, target_is_directory=True)
    elif replacement == "directory":
        root.rename(tmp_path / "original")
        root.mkdir(mode=0o700)
        actual = root
    else:
        root.chmod(0o755)
        actual = root
    target = actual / f"{tenant}.ndvi"
    target.write_bytes(b"existing")
    target.chmod(0o600)
    with pytest.raises((ValueError, OSError)):
        if operation == "fetch":
            asyncio.run(store.fetch(tenant))
        else:
            store._publish(tenant, b"replacement")
    assert target.read_bytes() == b"existing"
    assert list(actual.iterdir()) == [target]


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
def test_publish_stays_on_verified_directory_descriptor_during_swap(tmp_path, monkeypatch):
    import os

    root = tmp_path / "snapshots"
    root.mkdir(mode=0o700)
    old = tmp_path / "old"
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    tenant = str(uuid4())
    store = Files(root, key)
    replace = os.replace

    def swap(source, target, **kw):
        root.rename(old)
        root.mkdir(mode=0o700)
        return replace(source, target, **kw)

    monkeypatch.setattr(os, "replace", swap)
    store._publish(tenant, b"good")
    assert (old / f"{tenant}.ndvi").read_bytes() == b"good"
    assert not list(root.iterdir())
    with pytest.raises(ValueError):
        asyncio.run(store.fetch(tenant))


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
    if stage == "directory":
        # After replace, the temporary name no longer belongs to this writer.
        def unexpected_unlink(*args, **kwargs):
            raise OSError("cleanup after rename")

        monkeypatch.setattr(os, "unlink", unexpected_unlink)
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


@pytest.mark.unit
def test_a_read_stays_in_the_checked_directory_when_the_path_is_swapped(tmp_path, monkeypatch):
    """The swap falls between the check and the opening of the file."""
    import geo_snapshot_files

    root, key, tenant = tmp_path / "snapshots", tmp_path / "key", str(uuid4())
    root.mkdir(mode=0o700)
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    store = Files(root, key)
    store._publish(tenant, b"checked")
    real = geo_snapshot_files._read

    def swapped(*args, **where):
        root.rename(tmp_path / "old")
        root.mkdir(mode=0o700)
        planted = root / f"{tenant}.ndvi"
        planted.write_bytes(b"planted")
        planted.chmod(0o600)
        return real(*args, **where)

    monkeypatch.setattr(geo_snapshot_files, "_read", swapped)
    assert asyncio.run(store.fetch(tenant)) == b"checked"
