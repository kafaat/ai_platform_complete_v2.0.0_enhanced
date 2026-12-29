"""ADV-03 CDSE partition, quota, replay and coverage checks without provider traffic."""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import asyncpg
import backfill_scan_worker as worker
import bootstrap_admission as bootstrap
import cdse_backfill_recovery
import cdse_client
import cdse_recovery
import cdse_recovery_store as store
import db_persist as db
import observation_sweep
import pytest
import raster_backfill_admission as admission
from fastapi import HTTPException
from ndvi_revision import SIGNED_NATIVE
from raster_api_models import HistoricalBackfillRequest, ProcessCdseRequest

CLIP = {
    "type": "Polygon",
    "coordinates": [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15.01], [44, 15]]],
}


@pytest.mark.asyncio
async def test_bootstrap_refuses_unserved_partition_and_fallback(monkeypatch):
    tenant = str(uuid4())
    monkeypatch.setattr(cdse_client, "is_configured", lambda: True)
    req = HistoricalBackfillRequest(indices=["ndvi"], limit_per_month=1, geometry_revision=9)
    monkeypatch.setenv("RASTER_CDSE_RECOVERY_TENANTS", tenant)
    monkeypatch.setenv("RASTER_OBSERVATION_SWEEP_TENANTS", tenant)
    monkeypatch.setitem(cdse_recovery._STATE, "worker_running", True)
    monkeypatch.setitem(observation_sweep._STATE, "running", True)
    await admission.check_workers(tenant, req, "cdse", 9)
    for selected, provider, revision in [
        (tenant, "element84", 9),
        (str(uuid4()), "cdse", 9),
        (tenant, "cdse", 10),
    ]:
        with pytest.raises(HTTPException):
            await admission.check_workers(selected, req, provider, revision)
    monkeypatch.setitem(cdse_recovery._STATE, "worker_running", False)
    with pytest.raises(HTTPException, match="cdse_recovery_partition_unavailable"):
        await admission.check_workers(tenant, req, "cdse", 9)
    monkeypatch.setitem(cdse_recovery._STATE, "worker_running", True)
    monkeypatch.setitem(observation_sweep._STATE, "running", False)
    with pytest.raises(HTTPException, match="observation_sweep_partition_unavailable"):
        await admission.check_workers(tenant, req, "cdse", 9)


@pytest.mark.parametrize("day", [1, 8, 15, 28, 31])
def test_periods_are_24_whole_months_from_the_fields_own_day(day):
    first, last = date(2023, 12, day), date(2025, 12, day) - timedelta(days=1)
    periods = bootstrap.periods(first, last)
    assert len(periods) == 24 and periods[0][0] == first and periods[-1][1] == last
    for (_, end), (start, _) in zip(periods, periods[1:], strict=False):
        assert start == end + timedelta(days=1)
    # A stub of a few days at either end could never be promised a scene.
    assert min((b - a).days for a, b in periods) >= 27


def test_leap_day_window_ends_where_the_journal_ends():
    periods = bootstrap.periods("2022-02-28", "2024-02-28")
    assert len(periods) == 24 and periods[-1] == (date(2024, 1, 28), date(2024, 2, 28))


def test_an_ordinary_backfill_keeps_its_calendar_months():
    run = {"preset": "custom", "from_date": date(2024, 1, 1), "to_date": date(2025, 12, 31)}
    assert bootstrap.scan_windows(run) is None and bootstrap.scan_windows({}) is None


def _live_dsn():
    dsn = os.getenv("M4_TEST_DATABASE_URL")
    if not dsn:
        if os.getenv("M4_REQUIRE_PG16") == "1":
            pytest.fail("M4_REQUIRE_PG16=1 requires M4_TEST_DATABASE_URL")
        pytest.skip("local M4 database required")
    assert urlparse(dsn).hostname in ("127.0.0.1", "localhost", "::1")
    return dsn


@pytest.mark.asyncio
async def test_pg_scoped_backfill_replay_coverage_and_quota(monkeypatch):
    dsn = _live_dsn()
    migrations = Path(__file__).resolve().parents[2] / "migrations"
    tenant, other = str(uuid4()), str(uuid4())
    schema = "adv_" + uuid4().hex
    role = "role_" + schema
    admin = await asyncpg.connect(dsn)
    try:
        await admin.execute(
            f"CREATE ROLE {role} NOSUPERUSER NOBYPASSRLS NOLOGIN; CREATE SCHEMA {schema}; SET search_path TO {schema}"
        )
        await admin.execute((migrations / "v144_backfill_runs.sql").read_text())
        batch = next(migrations.glob("v154_*.sql")).read_text()
        await admin.execute(
            "BEGIN;" + batch[batch.index("CREATE TABLE IF NOT EXISTS raster_batch_jobs") :]
        )
        for name in (
            "v146_backfill_runs_outcome_counters.sql",
            "v147_backfill_runs_source_landsat_thermal.sql",
            "v213_backfill_runs_single_scene.sql",
            "v299_backfill_cdse_retry.sql",
        ):
            await admin.execute((migrations / name).read_text())
        await admin.execute(f"""
        CREATE TABLE raster_assets(tenant_id uuid,field_id text,geometry_revision int,acquisition_date date,
          index_name text,asset_status text,cog_uri text,scene_id text,provenance jsonb,
          algorithm_version text,qa_mask_version text,valid_pixel_ratio float8);
        GRANT USAGE ON SCHEMA {schema} TO {role};
        GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA {schema} TO {role};
        GRANT USAGE ON ALL SEQUENCES IN SCHEMA {schema} TO {role}""")

        async def connect():
            conn = await asyncpg.connect(dsn)
            await conn.execute(f"SET ROLE {role}; SET search_path TO {schema}")
            return conn

        @asynccontextmanager
        async def scoped(tid):
            conn = await connect()
            try:
                await conn.execute("SELECT set_config('app.current_tenant',$1,false)", tid)
                yield conn
            finally:
                await conn.close()

        monkeypatch.setattr(db, "_connect", connect)
        monkeypatch.setattr(store, "connection", scoped)
        req = ProcessCdseRequest(
            admission_key=str(uuid4()), bbox=[44, 15, 45, 16], geometry_revision=7
        )
        gate = {"gate_generation": 42, "environment_id": "test"}
        ack = await store.enqueue(tenant, "fld_x", req, gate)
        await admin.execute("UPDATE raster_batch_jobs SET status='completed',completed_at=now()")
        assert (await store.enqueue(tenant, "fld_x", req, gate))["job_id"] == ack["job_id"]
        with pytest.raises(store.AdmissionConflict):
            await store.enqueue(tenant, "fld_x", req, dict(gate, gate_generation=43))
        with pytest.raises(store.AdmissionConflict):
            await store.enqueue(
                tenant, "fld_x", req.model_copy(update={"geometry_revision": 8}), gate
            )
        assert await admin.fetchval("SELECT count(*) FROM raster_batch_jobs") == 1
        # Without the platform's key a finished job is no answer to a new request.
        plain = ProcessCdseRequest(bbox=[44, 15, 45, 16], geometry_revision=7)
        done = await store.enqueue(tenant, "fld_x", plain, gate)
        assert await store.enqueue(tenant, "fld_x", plain, gate) == done
        # Nor does one asked again while it is being worked on start it a second time.
        await admin.execute(
            "UPDATE raster_batch_jobs SET status='processing' WHERE job_id=$1", done["job_id"]
        )
        running = {"job_id": done["job_id"], "status": "processing"}
        assert await store.enqueue(tenant, "fld_x", plain, gate) == running
        await admin.execute("UPDATE raster_batch_jobs SET status='completed',completed_at=now()")
        again = await store.enqueue(tenant, "fld_x", plain, gate)
        assert again["status"] == "pending" and again["job_id"] != done["job_id"]
        await admin.execute("DELETE FROM raster_batch_jobs WHERE job_id<>$1", ack["job_id"])

        async def submit(key="a", revision=7):
            return await db.insert_backfill_run(
                tenant_id=tenant,
                field_id="fld_x",
                preset="bootstrap:" + key * 64,
                from_date="2023-12-15",
                to_date="2025-12-14",
                months=24,
                indices=["ndvi"],
                max_cloud_pct=50,
                geometry_revision=revision,
                limit_per_month=1,
                clip_polygon_geojson=CLIP,
            )

        first, second = await asyncio.gather(submit(), submit())
        assert first == second and first is not None
        assert await db.get_backfill_run_status(first, tenant_id=other) is None
        # The worker's own claim and scan. One scene in each window it searches must be enough.
        windows = []

        async def search(run, helpers, bbox, start, end, *args, **kwargs):
            windows.append((date.fromisoformat(start[:10]), date.fromisoformat(end[:10])))
            return {"source": "cdse-catalog", "items": []}

        monkeypatch.setattr(cdse_backfill_recovery, "search", search)
        async with scoped(tenant) as conn:
            assert await worker._run_partition(conn) == 1
        assert windows == bootstrap.periods("2023-12-15", "2025-12-14")
        await admin.execute("UPDATE backfill_runs SET status='completed',items_failed=0")
        await admin.execute(
            """INSERT INTO raster_assets SELECT $1,'fld_x',7,
          captured,'ndvi','ready','uri','cdse:sh:'||n,
          jsonb_build_object('current_cog_uri','uri','provider','cdse',
            'field_coverage',jsonb_build_object('valid_pixel_ratio',0.8),
            'stats',jsonb_build_object('cloud_mask_applied',true,
              'cdse_native_qa',jsonb_build_object('native_valid_pixels',20,'scene_id','cdse:sh:'||n,
                 'algorithm_version',$2::text,'qa_mask_version','cdse-native-scl-datamask/3',
                 'acquisition_datetime',captured::text||'T12:00:00Z',
                 'input_checksum',repeat('a',64),'request_sha256',repeat('b',64)))),
          $2::text,'cdse-native-scl-datamask/3',0.8
          FROM unnest($3::date[]) WITH ORDINALITY AS days(captured, n)""",
            tenant,
            SIGNED_NATIVE,
            [last for _, last in windows],
        )
        for path, bad in (
            ("{stats,cloud_mask_applied}", "false"),
            ("{stats,cdse_native_qa,acquisition_datetime}", '"2010-01-01T00:00:00Z"'),
            ("{stats,cdse_native_qa,request_sha256}", "null"),
            ("{stats,cdse_native_qa,algorithm_version}", '"stale"'),
            ("{field_coverage,valid_pixel_ratio}", "1.1"),
            ("{field_coverage,valid_pixel_ratio}", "0"),
        ):
            await admin.execute("BEGIN")
            try:
                await admin.execute(
                    "UPDATE raster_assets SET provenance=jsonb_set(provenance,$1::text::text[],$2::jsonb)",
                    path,
                    bad,
                )
                rejected = await bootstrap.coverage(
                    admin, tenant, await admin.fetchrow("SELECT * FROM backfill_runs")
                )
                assert not rejected["complete"] and rejected["sample_count"] == 0
            finally:
                await admin.execute("ROLLBACK")
        status = await db.get_backfill_run_status(first, tenant_id=tenant)
        assert status["coverage"]["complete"] and status["coverage"]["sample_count"] == 24
        assert status["bootstrap_key"] == "a" * 64, "the platform refuses a run without its key"
        await admin.execute("UPDATE backfill_runs SET items_failed=1")
        status = await db.get_backfill_run_status(first, tenant_id=tenant)
        assert not status["coverage"]["complete"] and not status["coverage"]["gaps"]
        await admin.execute("UPDATE backfill_runs SET items_failed=0")
        await admin.execute(
            "UPDATE raster_assets SET geometry_revision=8 WHERE acquisition_date='2024-06-14'"
        )
        status = await db.get_backfill_run_status(first, tenant_id=tenant)
        assert not status["coverage"]["complete"] and status["coverage"]["gaps"] == ["2024-05-15"]
        await admin.execute(
            """UPDATE raster_batch_jobs SET result_payload='{"cdse_failed":{"ndvi":"cdse_quota_exhausted"}}'"""
        )
        with pytest.raises(bootstrap.BootstrapRefusal) as conflict:
            await submit(revision=8)
        assert (
            conflict.value.status_code == 409
            and conflict.value.detail == "bootstrap_request_conflict"
        )
        with pytest.raises(bootstrap.BootstrapRefusal) as exhausted:
            await submit("b")
        assert (
            exhausted.value.status_code == 429 and exhausted.value.detail == "cdse_quota_exhausted"
        )
        assert await submit() == first
    finally:
        await admin.execute(
            f"ROLLBACK; DROP SCHEMA IF EXISTS {schema} CASCADE; DROP ROLE IF EXISTS {role}"
        )
        await admin.close()
