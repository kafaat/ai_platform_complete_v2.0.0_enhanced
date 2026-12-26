"""Keeps the NDVI snapshots of the named tenants prepared, so nobody's first request reads images.

A pass runs at start and then every ``RASTER_NDVI_SNAPSHOT_INTERVAL_SECONDS`` (0: no job), over the
tenants of ``RASTER_NDVI_SNAPSHOT_TENANTS``: a list the operator writes, as for this service's other
workers, because row security shows no process the tenants there are. One tenant at a time, one
image at a time, on a thread and a database connection of its own; requests share neither. Only
images the last snapshot does not know are opened.

Limits: 256 fields of a tenant (the first ones by identifier; the log says when there are more) and
the newest three days of a field. Images are files of this disk up to 1 MiB, or objects this
service itself stored in its bucket. A new image is read by the requests until the next pass. Requests
read the snapshots of all tenants on one thread, so a disk that hangs costs every tenant its
prepared figures, never an answer: the images are read as before.
"""

import asyncio
import logging
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from contextvars import copy_context
from datetime import UTC, datetime, timedelta
from itertools import islice
from uuid import UUID

import db_persist
import field_series
import ndvi_batch
from geo_prepared import Snapshot, check
from raster_security_context import REQ_TENANT

_log = logging.getLogger("raster-service.prepared")
_FIELDS_MOST = _ENTRIES_MOST = 256
_DAYS = 3
_SECONDS = 60  # of reading images for one tenant; what is left waits for the next pass

_FIELDS = """
SELECT fid FROM (
    SELECT DISTINCT field_id AS fid FROM raster_assets
    WHERE tenant_id = $1::uuid AND index_name = 'ndvi' AND asset_status = 'ready'
      AND acquisition_date BETWEEN $2::date AND $3::date
) AS seen
WHERE sahool_field_owner_tenant(fid) = ($1::uuid)::text
ORDER BY fid LIMIT $4
"""


def _settings(store):
    every = float(os.getenv("RASTER_NDVI_SNAPSHOT_INTERVAL_SECONDS") or 0)
    if every == 0:
        return 0, ()
    named = os.getenv("RASTER_NDVI_SNAPSHOT_TENANTS", "").split(",")
    tenants = sorted({str(UUID(t.strip())) for t in named if t.strip()})
    if store is None or not tenants or not db_persist.DATABASE_URL or not 30 <= every <= 86400:
        raise ValueError(
            "NDVI snapshot job: needs the snapshot directory and key, a database, tenants, "
            "and an interval of 30 to 86400 seconds"
        )
    return every, tenants


@asynccontextmanager
async def _claimed(tenant):
    """The tenant's candidate rows; None while another process prepares the same tenant."""
    conn = await db_persist._connect()
    if conn is None:
        raise ConnectionError("database unavailable")
    try:
        key = f"sahool:ndvi-snapshot:{tenant}"
        if not await conn.fetchval("SELECT pg_try_advisory_lock(hashtextextended($1, 0))", key):
            yield None
            return
        today = datetime.now(UTC).date()
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            found = await conn.fetch(
                _FIELDS, tenant, today - timedelta(days=45), today, _FIELDS_MOST + 1
            )
        ids = [r["fid"] for r in found[:_FIELDS_MOST]]
        rows = {}
        for start in range(0, len(ids), 100):
            rows |= await ndvi_batch.candidates(conn, ids[start : start + 100], tenant)
        yield rows, len(found) > _FIELDS_MOST
    finally:
        await conn.close()  # the claim ends with its session


def _previous(store, tenant):
    payload = store._fetch(tenant)
    try:
        return payload, Snapshot(store.key).restore(tenant, payload) if payload else {}
    except ValueError:
        return payload, {}  # damaged, or signed with another key: prepared again


def _field(rows, fid, known, blank):
    """The figures one request for this field would need, newest day first, as it chooses."""
    entries, seen = {}, Counter(fields=1)
    try:
        for layer in rows[:_DAYS]:
            layer = {**layer, "_report_cog_io_failure": True}
            key, stats, opened = ndvi_batch.prepared_entry(layer, known, blank)
            seen["opened"] += opened
            if stats is None:
                blank.add(key)
                continue
            check(stats)  # one entry that no snapshot may hold would refuse the whole snapshot
            entries[key] = stats
            day = layer["acquisition_date"]
            measured = ndvi_batch.measured(layer, "ndvi", day, stats)
            if field_series.validated_ndvi_point(measured, fid, day):
                break
    except Exception as exc:  # noqa: BLE001 — one image never stops the other fields
        seen["unprepared"] += 1
        seen[type(exc).__name__] += 1
        _log.warning("NDVI snapshots: field %s is left out: %s", fid, type(exc).__name__)
    return entries, seen


async def _refresh(store, tenant, run, blank):
    async with _claimed(tenant) as claim:
        if claim is None:
            return Counter(busy=1)
        rows, more = claim
        payload, known = await run(_previous, store, tenant)
        entries, seen = {}, Counter(left_out=more)
        until = time.monotonic() + _SECONDS
        for fid in rows:
            if time.monotonic() > until:
                # What was prepared for the others stays; what no longer fits is never matched.
                entries = {**entries, **known}
                seen["unfinished"] = 1
                break
            found, count = await run(_field, rows[fid], fid, known, blank)
            entries |= found
            seen += count
        entries = dict(islice(entries.items(), _ENTRIES_MOST))
        if entries:
            ready = Snapshot(store.key).build(tenant, entries)
            if ready != payload:
                await run(store._publish, tenant, ready)
        return seen


async def _pass(store, tenants, run, blank):
    """One pass over every tenant, and one line about it. A tenant that fails stops no other."""
    total, began = Counter(), time.monotonic()
    for tenant in tenants:
        token = REQ_TENANT.set(tenant)
        try:
            async with asyncio.timeout(2 * _SECONDS):
                total += await _refresh(store, tenant, run, blank.setdefault(tenant, set()))
        except Exception as exc:  # noqa: BLE001
            total["tenants_failed"] += 1
            total[type(exc).__name__] += 1
        finally:
            REQ_TENANT.reset(token)
    trouble = total["tenants_failed"] or total["unprepared"] or total["unfinished"]
    _log.log(
        logging.WARNING if trouble else logging.INFO,
        "NDVI snapshots: tenants=%d %s seconds=%.1f",
        len(tenants),
        " ".join(f"{name}={n}" for name, n in sorted(total.items())),
        time.monotonic() - began,
    )
    return total


@asynccontextmanager
async def running(store):
    """The job, for the life of one application. A wrong setting stops the service at start."""
    every, tenants = _settings(store)
    if not every:
        yield
        return
    pool, blank = ThreadPoolExecutor(1, "ndvi-prepare"), {}

    def run(work, *args):
        call = copy_context().run
        return asyncio.get_running_loop().run_in_executor(pool, call, work, *args)

    async def serve():
        while True:
            await _pass(store, tenants, run, blank)
            await asyncio.sleep(every)

    task = asyncio.create_task(serve())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        pool.shutdown(wait=False, cancel_futures=True)
