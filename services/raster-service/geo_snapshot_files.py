"""Optional persistent snapshots on an operator-provisioned, private local volume."""

import asyncio
import os
import secrets
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import UUID

from geo_prepared import MAX_BYTES


class SnapshotDurabilityUncertain(RuntimeError):
    """The new snapshot is in place; whether it outlives a power cut was not confirmed."""


def _name(tenant):
    if str(UUID(tenant)) != tenant:
        raise ValueError("noncanonical tenant")
    return tenant + ".ndvi"


def _read(path, maximum, *, dir_fd=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum or info.st_mode & 0o077:
            raise ValueError("invalid private file")
        data = stream.read(maximum + 1)
        if len(data) != info.st_size:
            raise ValueError("unstable file")
        return data


class Files:
    def __init__(self, directory, secret_file):
        self.root = Path(directory)
        info = self.root.lstat()
        if not self.root.is_absolute() or not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("private absolute directory required")
        self._identity = info.st_dev, info.st_ino
        named = Path(secret_file)
        # Secret mounts present the key as a link; neither the link nor its target may lie inside.
        found = named.resolve()
        if not named.is_absolute() or self.root.resolve() in (
            *found.parents,
            *(named.parent.resolve() / named.name).parents,
        ):
            raise ValueError("use a separate key outside snapshot storage")
        self.key = _read(found, 32)
        if len(self.key) != 32:
            raise ValueError("requires a 32-byte key")
        # One thread of its own: behind uploads and catalogue searches in the loop's shared ones,
        # a healthy read missed its time, and a hanging volume would have taken those as well.
        self._reader = ThreadPoolExecutor(1, "ndvi-snapshot")

    @contextmanager
    def _directory(self):
        """The directory checked at start, not whatever its path leads to now.

        Another volume mounted there meanwhile is refused until the service starts again.
        """
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != self._identity or info.st_mode & 0o077:
                raise ValueError("snapshot directory identity or mode changed")
            yield fd
        finally:
            os.close(fd)

    def _fetch(self, tenant):
        with self._directory() as fd:
            try:
                return _read(_name(tenant), MAX_BYTES, dir_fd=fd)
            except FileNotFoundError:
                return None

    async def fetch(self, tenant):
        return await asyncio.get_running_loop().run_in_executor(self._reader, self._fetch, tenant)

    def close(self):
        self._reader.shutdown(wait=False, cancel_futures=True)

    def _publish(self, tenant, payload):
        target, name = _name(tenant), ".ndvi-" + secrets.token_hex(16)
        with self._directory() as fd:
            new = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            handle = os.open(name, new, 0o600, dir_fd=fd)
            try:
                with os.fdopen(handle, "wb") as tmp:
                    tmp.write(payload)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(name, target, src_dir_fd=fd, dst_dir_fd=fd)
                try:
                    os.fsync(fd)
                except OSError as exc:
                    # Readers see the new one already: "failed" would promise the previous one.
                    raise SnapshotDurabilityUncertain("replaced; not confirmed on disk") from exc
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=fd)

    async def prepare(self, tenant, field_ids):
        """Trusted job in tenant context. Resolve ownership again for every refresh."""
        import ndvi_batch
        from raster_field_runtime import run_raster_io
        from raster_security_context import REQ_TENANT

        _name(tenant)
        if REQ_TENANT.get() != tenant:
            raise ValueError("tenant mismatch")
        ids = ndvi_batch.CurrentFields(field_ids=field_ids).field_ids
        rows = await ndvi_batch.select_candidates(ids, tenant)
        layers = [
            {**rows[fid][0], "_report_cog_io_failure": True}
            for fid in ids
            if rows[fid] and rows[fid][0].get("field_id") == fid
        ]
        if len(layers) != len(ids):
            raise ValueError("incomplete partition")
        payload = await run_raster_io(ndvi_batch.export_snapshot, tenant, self.key, layers)
        await asyncio.to_thread(self._publish, tenant, payload)
        return len(layers)


@contextmanager
def configured_files():
    directory = os.getenv("RASTER_NDVI_SNAPSHOT_DIR")
    secret = os.getenv("RASTER_NDVI_SNAPSHOT_KEY_FILE")
    if not directory and not secret:
        yield None
        return
    if not directory or not secret:
        raise ValueError("incomplete NDVI snapshot configuration")
    from geo_summary_store import serve_snapshots

    store = Files(directory, secret)
    try:
        with serve_snapshots(store.key, store.fetch):
            yield store
    finally:
        store.close()
