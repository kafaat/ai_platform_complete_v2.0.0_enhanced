"""Existing backfill worker, restricted real PostgreSQL, actual Catalog/Process clients and local COGs."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import backfill_admission_policy as admission
import backfill_scan_worker as worker
import cdse_client as cdse
import db_persist as db
import httpx
import numpy as np
import pytest
import raster_settings
import rasterio
from rasterio.transform import from_bounds
from test_cdse_native_product import archive_bytes

DSN = os.getenv("RASTER_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="RASTER_TEST_DATABASE_URL required")
BOX = [44, 15, 44.0015, 15.0015]
POLY = {
    "type": "Polygon",
    "coordinates": [[[44, 15], [44.0015, 15], [44.0015, 15.0015], [44, 15.0015], [44, 15]]],
}
DAY = "2026-10-01"
D2 = "2026-10-02"


def archive(day):
    bands = np.ones((4, 16, 16), dtype="float32")
    bands[0] = 0.5
    bands[1] = 4
    with rasterio.MemoryFile() as f:
        with f.open(
            driver="GTiff",
            height=16,
            width=16,
            count=4,
            dtype="float32",
            crs="EPSG:4326",
            transform=from_bounds(*BOX, 16, 16),
        ) as ds:
            ds.write(bands)
        return archive_bytes(
            f.read(), tiles=[{"id": day.replace("-", ""), "date": day + "T07:30:00Z"}]
        )


@pytest.mark.parametrize(
    "kind,fault",
    [
        ("single_scene", "catalog429"),
        ("backfill", "catalog429"),
        ("single_scene", "process503"),
        ("backfill", "secondprocess503"),
        ("single_scene", "forbidden"),
        ("single_scene", "notfound"),
        ("backfill", "empty"),
        ("backfill", "deadline"),
        ("single_scene", "crash"),
        ("single_scene", "longhold"),
        ("single_scene", "sourcechanged"),
        ("backfill", "gatechanged"),
        ("single_scene", "token503"),
        ("single_scene", "token429"),
        ("single_scene", "admitted_cdse_revoked"),
        ("backfill", "admitted_cdse_revoked"),
        ("single_scene", "admitted_e84"),
        ("backfill", "admitted_e84"),
        ("single_scene", "admitted_cdse"),
        ("backfill", "admitted_cdse"),
        ("single_scene", "token403"),
    ],
)
def test_existing_worker_recovers_with_one_submission(monkeypatch, tmp_path, kind, fault):
    tenant = str(uuid.uuid4())
    field = "fld_" + uuid.uuid4().hex[:12]
    monkeypatch.setenv("RASTER_BACKFILL_TENANTS", tenant)
    monkeypatch.setenv("RASTER_ASYNC_BACKFILL_ENABLED", "true")
    monkeypatch.setenv("JOBS_DATABASE_URL", DSN)
    monkeypatch.setenv("CDSE_PROCESS_MAX_RETRIES", "0")
    monkeypatch.setenv("CDSE_PROCESS_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setattr(db, "DATABASE_URL", DSN)

    def select_static(provider):
        # Admission reads the source setting, while the initialized STAC worker
        # consumes its configured copy. Restore both after this case.
        monkeypatch.setattr(raster_settings, "HISTORICAL_SEARCH_PROVIDER", provider)
        monkeypatch.setattr(worker.stac_search_helpers, "HISTORICAL_SEARCH_PROVIDER", provider)

    selected = "element84" if fault == "admitted_e84" else "cdse"
    select_static(selected)
    monkeypatch.setattr(cdse, "is_configured", lambda: True)
    c = cdse.CdseClient(
        base_url="https://fixture.invalid", token_url="https://fixture.invalid/oauth"
    )
    if fault == "gatechanged":
        import imagery_source_gate

        gen = [1]
        monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: True)

        async def decision():
            return SimpleNamespace(
                use_cdse=True,
                degraded=False,
                provider="cdse",
                generation=gen[0],
                environment_id="lab",
                evidence=lambda: {},
            )

        monkeypatch.setattr(imagery_source_gate, "resolve_active_source", decision)
    c._token, c._token_exp = "synthetic", time.time() + 900
    if fault.startswith("token"):
        monkeypatch.setattr(cdse, "_cdse_credentials", lambda: ("fixture", "fixture"))
        c._token_exp = 0
    monkeypatch.setattr(cdse, "get_client", lambda: c)
    calls = []
    outages = [True]

    def provider(url, *, json=None, **kw):
        req = httpx.Request("POST", url)
        if url.endswith("/oauth"):
            calls.append("oauth")
            if outages[0]:
                return httpx.Response(int(fault[-3:]), request=req, headers={"Retry-After": "30"})
            return httpx.Response(
                200, request=req, json={"access_token": "synthetic", "expires_in": 900}
            )
        if url.endswith("/search"):
            calls.append("catalog")
            if outages[0] and fault in (
                "catalog429",
                "deadline",
                "longhold",
                "sourcechanged",
                "gatechanged",
            ):
                return httpx.Response(
                    429,
                    request=req,
                    headers={"Retry-After": "21600000" if fault != "longhold" else "32400000"},
                )
            if fault == "forbidden":
                return httpx.Response(403, request=req)
            ds = (
                []
                if fault in ("notfound", "empty")
                else ([DAY, D2] if fault == "secondprocess503" else [DAY])
            )
            return httpx.Response(
                200,
                request=req,
                json={
                    "features": [
                        {
                            "id": "scene-" + d,
                            "bbox": BOX,
                            "properties": {"datetime": d + "T07:30:00Z", "eo:cloud_cover": 0},
                        }
                        for d in ds
                    ]
                },
            )
        assert url.endswith("/process")
        d = json["input"]["data"][0]["dataFilter"]["timeRange"]["from"][:10]
        calls.append("process:" + d)
        if outages[0] and (
            fault == "process503"
            or fault == "secondprocess503"
            and calls.count("catalog") == 1
            and len([n for n in calls if n.startswith("process:")]) == 2
        ):
            return httpx.Response(503, request=req, headers={"Retry-After": "30"})
        return httpx.Response(200, request=req, content=archive(d))

    monkeypatch.setattr(httpx, "post", provider)
    original = worker.raster_processing_runtime.make_processing_context

    def ctx():
        context = original(upload_dir=str(tmp_path))
        context.object_store = SimpleNamespace(upload_cog=lambda path, key: Path(path).as_uri())
        return context

    monkeypatch.setattr(worker.raster_processing_runtime, "make_processing_context", ctx)

    async def run():
        pool = await asyncpg.create_pool(DSN, min_size=1, max_size=1)
        sql = await asyncpg.connect(DSN)
        rid = None
        presence = admission.WorkerPresence()
        try:
            assert not await admission.has_live_partition(sql, tenant)
            await presence.refresh()
            assert await admission.has_live_partition(sql, tenant)
            await sql.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
            await sql.execute(
                "INSERT INTO fields(field_id,tenant_id,name) VALUES($1,$2::uuid,$3)",
                field,
                tenant,
                "Yemen test",
            )
            assert not await sql.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
            if kind == "single_scene":
                ix = await db.enqueue_single_scene_process(
                    tenant_id=tenant,
                    field_id=field,
                    geometry_revision=1,
                    scene_id="scene-" + DAY,
                    index_name="ndvi",
                    acquisition_date=DAY,
                    clip_polygon_geojson=POLY,
                )
                assert ix is not None and ix["status"] == "planned", ix
                rid = ix["run_id"]
            else:
                # The monthly route resolves and checks admission before calling
                # this writer. Use that same policy against the real worker session.
                provider_choice, stamp = await admission.historical_selection()
                assert await admission.blocked(tenant, sql) is None
                rid = await db.insert_backfill_run(
                    tenant_id=tenant,
                    field_id=field,
                    preset="custom",
                    from_date=DAY,
                    to_date=D2,
                    months=1,
                    indices=["ndvi"],
                    geometry_revision=1,
                    clip_polygon_geojson=POLY,
                    max_cloud_pct=40,
                    apply_cloud_mask=True,
                    limit_per_month=2,
                    admission_plan=admission.pending_catalog(provider_choice, stamp),
                )
            assert rid
            # Observe the marker issued at admission; never inject/overwrite it.
            marker = json.loads(
                await sql.fetchval("SELECT cdse_scene_plan FROM backfill_runs WHERE id=$1", rid)
            )
            assert marker == {
                "pending_catalog": True,
                "provider": selected,
                "gate": ["lab", 1] if fault == "gatechanged" else None,
            }
            if fault.startswith("admitted_"):

                async def forbid_dynamic(*args, **kwargs):
                    calls.append("redispatched")
                    raise AssertionError(
                        "an accepted provider must never re-enter dynamic selection"
                    )

                async def empty_safe_fallback(*args, **kwargs):
                    calls.append("element84")
                    return {"source": "element84", "items": []}

                monkeypatch.setattr(worker.stac_search_helpers, "stac_search", forbid_dynamic)
                monkeypatch.setattr(
                    worker.stac_search_helpers, "stac_search_element84", empty_safe_fallback
                )
                # The operator may flip the default after acceptance, before the first poll.
                if fault == "admitted_cdse_revoked":
                    select_static("element84")
                elif fault == "admitted_e84":
                    select_static("cdse")
            if fault == "crash":
                # Stale wall-clock lease is 30 minutes: a new process must recover
                # immediately when a v299 advisory lock disappears, but never overlap.
                key = f"sahool:backfill:{rid}"
                await sql.fetchval("SELECT pg_advisory_lock(hashtextextended($1,0))", key)
                await sql.execute(
                    "UPDATE backfill_runs SET status='searching',cdse_retry_due_at=now() WHERE id=$1",
                    rid,
                )
                assert await worker.run_once(pool) == 0
                await sql.fetchval("SELECT pg_advisory_unlock(hashtextextended($1,0))", key)
            assert await worker.run_once(pool) == 1
            q = "SELECT *,extract(epoch FROM cdse_retry_due_at-updated_at) AS wait FROM backfill_runs WHERE id=$1"
            row = await sql.fetchrow(q, rid)
            if fault.startswith("admitted_"):
                if fault == "admitted_cdse_revoked":
                    assert (
                        row["status"] == "failed" and row["error"] == "cdse_backfill_source_changed"
                    )
                    assert not calls
                elif fault == "admitted_e84":
                    assert calls == ["element84"]
                    assert row["status"] == (
                        "completed" if kind == "backfill" else "completed_with_errors"
                    )
                else:
                    assert calls == ["catalog", "process:" + DAY] and row["status"] == "completed"
                return
            if fault in ("forbidden", "notfound", "empty", "longhold", "token403"):
                assert row["status"] in ("failed", "completed_with_errors"), dict(row)
                assert await worker.run_once(pool) == 0 and "process:" + DAY not in calls
                return
            if fault != "crash":
                assert row["status"] == "retry_wait", dict(row)
                assert row["cdse_retry_attempts"] == 1
                assert float(row["wait"]) == (
                    30 if "process" in fault or fault in ("token503", "token429") else 21600
                )
                assert await worker.run_once(pool) == 0
                if fault == "secondprocess503":
                    assert (
                        await sql.fetchval(
                            "SELECT count(*) FROM backfill_run_items WHERE run_id=$1 AND status='persisted'",
                            rid,
                        )
                        == 1
                    )
                    assert (
                        await sql.fetchval(
                            "SELECT count(*) FROM raster_assets WHERE field_id=$1", field
                        )
                        == 1
                    )
                # New process connection, with the clock advanced in the isolated DB.
                await pool.close()
                pool = await asyncpg.create_pool(DSN, min_size=1, max_size=1)
                await sql.execute(
                    "UPDATE backfill_runs SET cdse_retry_due_at=now()-interval '1 second', cdse_retry_started_at=now()-make_interval(hours=>$2) WHERE id=$1",
                    rid,
                    9 if fault == "deadline" else 6,
                )
                outages[0] = False
                if fault == "sourcechanged":
                    select_static("element84")

                    async def no_fallback(*args, **kwargs):
                        calls.append("element84")
                        raise AssertionError("an accepted CDSE job cannot switch providers")

                    monkeypatch.setattr(
                        worker.stac_search_helpers, "stac_search_element84", no_fallback
                    )
                if fault == "gatechanged":
                    gen[0] += 1
                assert await worker.run_once(pool) == 1
                row = await sql.fetchrow(q, rid)
                if fault in ("sourcechanged", "gatechanged"):
                    assert (
                        row["status"] == "failed" and row["error"] == "cdse_backfill_source_changed"
                    ), dict(row)
                    assert calls == ["catalog"]
                    return
                if fault == "deadline":
                    assert (
                        row["status"] == "failed"
                        and row["error"] == "cdse_retry_exhausted:deadline"
                    )
                    assert len(calls) == 1
                    return
            expected = 2 if fault == "secondprocess503" else 1
            assert row["status"] == "completed" and row["items_persisted"] == expected, dict(row)
            assert not row["error"] and row["cdse_retry_due_at"] is None
            assert (
                await sql.fetchval("SELECT count(*) FROM raster_assets WHERE field_id=$1", field)
                == expected
            )
            assert (
                await sql.fetchval(
                    "SELECT count(*) FROM backfill_run_items WHERE run_id=$1 AND status='persisted'",
                    rid,
                )
                == expected
            )
            assert calls.count("catalog") == (2 if fault == "catalog429" else 1)
            if fault == "secondprocess503":
                assert sorted(Counter(v for v in calls if v.startswith("process:")).values()) == [
                    1,
                    2,
                ]
            assert await worker.run_once(pool) == 0
        finally:
            await presence.close()
            assert not await admission.has_live_partition(sql, tenant)
            if rid:
                await sql.execute("DELETE FROM backfill_runs WHERE id=$1", rid)
            await sql.execute("DELETE FROM raster_assets WHERE field_id=$1", field)
            await sql.execute("DELETE FROM fields WHERE field_id=$1", field)
            await sql.close()
            await pool.close()

    asyncio.run(run())


def test_backfill_tenant_transaction_enforces_rls_and_resets_after_error():
    async def probe():
        tenant, other = uuid.uuid4(), uuid.uuid4()
        conn = await asyncpg.connect(DSN)
        txn = worker.backfill_recovery.tenant_transaction
        try:
            async with txn(conn, tenant):
                assert conn.is_in_transaction()
                run_id = await conn.fetchval(
                    "INSERT INTO backfill_runs(tenant_id,field_id,status) "
                    "VALUES($1,'tx_scope_test','planned') RETURNING id",
                    tenant,
                )
            async with txn(conn, other):
                assert not await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM backfill_runs WHERE id=$1)", run_id
                )
            with pytest.raises(RuntimeError, match="abort transaction"):
                async with txn(conn, tenant):
                    assert (
                        await conn.fetchval("SELECT status FROM backfill_runs WHERE id=$1", run_id)
                        == "planned"
                    )
                    await conn.execute(
                        "UPDATE backfill_runs SET status='failed' WHERE id=$1", run_id
                    )
                    raise RuntimeError("abort transaction")
            assert not conn.is_in_transaction()
            assert not await conn.fetchval(
                "SELECT NULLIF(current_setting('app.current_tenant',true),'')"
            )
            assert not await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM backfill_runs WHERE id=$1)", run_id
            )
            async with txn(conn, tenant):
                assert (
                    await conn.fetchval("SELECT status FROM backfill_runs WHERE id=$1", run_id)
                    == "planned"
                )
        finally:
            async with txn(conn, tenant):
                await conn.execute("DELETE FROM backfill_runs WHERE tenant_id=$1", tenant)
            await conn.close()

    asyncio.run(probe())
