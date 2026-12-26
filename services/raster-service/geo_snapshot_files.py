"""Optional persistent snapshots on an operator-provisioned, private local volume."""

import asyncio
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from geo_prepared import MAX_BYTES


def _name(tenant):
    if str(UUID(tenant)) != tenant:
        raise ValueError("noncanonical tenant")
    return tenant + ".ndvi"


def _read(path, maximum):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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
        if (
            not Path(secret_file).is_absolute()
            or self.root.resolve() in Path(secret_file).resolve().parents
        ):
            raise ValueError("use a separate key outside snapshot storage")
        self.key = _read(secret_file, 32)
        if len(self.key) != 32:
            raise ValueError("requires a 32-byte key")

    async def fetch(self, tenant):
        try:
            return await asyncio.to_thread(_read, self.root / _name(tenant), MAX_BYTES)
        except FileNotFoundError:
            return None

    def _publish(self, tenant, payload):
        target = self.root / _name(tenant)
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as tmp:
            try:
                tmp.write(payload)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, target)
                fd = os.open(self.root, os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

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
    with serve_snapshots(store.key, store.fetch):
        yield store
