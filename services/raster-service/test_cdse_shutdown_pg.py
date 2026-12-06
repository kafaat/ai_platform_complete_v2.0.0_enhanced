"""Shutdown must retain the real PostgreSQL fence through native result settlement."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import asyncpg
import backfill_scan_worker as backfill
import cdse_backfill_recovery
import cdse_client
import cdse_recovery as recovery
import cdse_recovery_store as store
import imagery_source_gate
import pytest
import raster_field_runtime
from raster_api_models import ProcessCdseRequest
from raster_runtime_state import JOBS


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["persisted", "provider_hold"])
@pytest.mark.parametrize("cancellations", [1, 2])
async def test_cancel_keeps_session_fence_until_native_outcome_is_durable(
    monkeypatch, outcome, cancellations
):
    dsn = os.getenv("RASTER_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires a migrated isolated PostgreSQL test database")
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setattr(cdse_client, "is_configured", lambda: True)
    monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: False)

    async def stored_geometry(_field, request, _tenant):
        return request

    monkeypatch.setattr(raster_field_runtime, "_cdse_request_on_stored_field", stored_geometry)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def native_process(job_id, _field, _request):
        started.set()
        if not release.wait(5):
            raise TimeoutError("test did not release native processing")
        state = JOBS.get(job_id)
        if outcome == "persisted":
            state.update(cdse_results={"ndvi": "fixture-layer"}, cdse_persisted={"ndvi": True})
        else:
            state.update(cdse_failed={"ndvi": "HTTPStatusError"}, _cdse_retry={"ndvi": 120.0})
        JOBS.set(job_id, state)
        finished.set()

    monkeypatch.setattr(raster_field_runtime, "_run_cdse_processing", native_process)
    tenant = str(uuid.uuid4())
    request = ProcessCdseRequest(
        tenant_id=tenant,
        bbox=[44, 15, 44.01, 15.01],
        indicators=["ndvi"],
        date_from="2025-01-05",
    )
    job_id = (await store.enqueue(tenant, "field-shutdown", request, None))["job_id"]
    started_at = datetime.now(UTC)
    task = asyncio.create_task(recovery.work_one(tenant))
    try:
        async with asyncio.timeout(5):
            while not started.is_set():
                if task.done():
                    await task
                    pytest.fail("worker exited without starting native processing")
                await asyncio.sleep(0.005)
        for _ in range(cancellations):
            task.cancel()
            await asyncio.sleep(0.02)
        assert not finished.is_set()
        async with store.connection(tenant) as observer:
            key = await observer.fetchval(
                "SELECT claim_key FROM raster_batch_jobs WHERE job_id=$1", job_id
            )
            assert not await observer.fetchval(
                "SELECT pg_try_advisory_lock(hashtextextended($1,1))", key
            ), "a second worker acquired the job while native processing was still active"
        assert not task.done(), "shutdown returned before the native operation finished"

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert finished.is_set()
        row = await store.snapshot(tenant, job_id)
        if outcome == "persisted":
            assert row["status"] == "completed"
            assert row["cdse_results"] == {"ndvi": "fixture-layer"}
            assert row["cdse_persisted_count"] == 1
        else:
            assert row["status"] == "pending"
            assert datetime.fromisoformat(row["retry_at"]) >= started_at + timedelta(seconds=120)
            assert not await recovery.work_one(tenant), "provider hold was retried too early"
        async with store.connection(tenant) as observer:
            assert await observer.fetchval(
                "SELECT pg_try_advisory_lock(hashtextextended($1,1))", key
            ), "finished worker retained its session lock"
    finally:
        release.set()
        with suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(asyncio.shield(task), 5)
        async with store.connection(tenant) as conn:
            await conn.execute("DELETE FROM raster_batch_jobs WHERE tenant_id=$1::uuid", tenant)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["backfill", "single_scene"])
@pytest.mark.parametrize("outcome", ["persisted", "provider_hold"])
@pytest.mark.parametrize("cancellations", [1, 2])
async def test_cancelled_historical_worker_settles_active_item_before_releasing_fence(
    monkeypatch, kind, outcome, cancellations
):
    dsn = os.getenv("RASTER_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires a migrated isolated PostgreSQL test database")
    tenant = str(uuid.uuid4())
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("RASTER_BACKFILL_TENANTS", tenant)
    monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: False)
    monkeypatch.setattr(backfill.stac_search_helpers, "HISTORICAL_SEARCH_PROVIDER", "cdse")
    polygon = {
        "type": "Polygon",
        "coordinates": [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15.01], [44, 15]]],
    }
    scene = {
        "item_id": "scene-shutdown",
        "datetime": "2025-01-05T07:00:00Z",
        "provider": "cdse",
        "bbox": [44, 15, 44.01, 15.01],
        "cloud_cover_pct": 0,
    }
    plan = {"provider": "cdse", "gate": None, "months": 1, "scenes": [scene]}
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def native_process(_scene, index, *_args):
        calls.append(index)
        started.set()
        if not release.wait(5):
            raise TimeoutError("test did not release native processing")
        finished.set()
        if outcome == "provider_hold":
            raise cdse_backfill_recovery.ProviderHold(120, "fixture-provider-hold")
        return backfill.SceneOutcome(True)

    monkeypatch.setattr(backfill, "_process_scene_index", native_process)
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=1)
    run_id, task = None, None
    started_at = datetime.now(UTC)
    try:
        async with store.connection(tenant) as conn:
            run_id = await conn.fetchval(
                """INSERT INTO backfill_runs
                (tenant_id,field_id,run_kind,from_date,to_date,indices,clip_polygon_geojson,
                 geometry_revision,cdse_scene_plan)
                VALUES ($1::uuid,'field-shutdown',$2,'2025-01-05','2025-01-05',
                        '["ndvi","ndmi"]',$3::jsonb,1,$4::jsonb) RETURNING id""",
                tenant,
                kind,
                json.dumps(polygon),
                json.dumps(plan),
            )
            if kind == "single_scene":
                for index in ("ndvi", "ndmi"):
                    await conn.execute(
                        """INSERT INTO backfill_run_items
                        (run_id,tenant_id,field_id,scene_id,index_name,acquisition_date,
                         provider,idempotency_key,status)
                        VALUES ($1,$2::uuid,'field-shutdown','scene-shutdown',$3,'2025-01-05',
                                'cdse',$4,'queued')""",
                        run_id,
                        tenant,
                        index,
                        uuid.uuid4().hex,
                    )
        task = asyncio.create_task(backfill.run_once(pool))
        async with asyncio.timeout(5):
            while not started.is_set():
                if task.done():
                    await task
                    pytest.fail("worker exited without starting native processing")
                await asyncio.sleep(0.005)
        for _ in range(cancellations):
            task.cancel()
            await asyncio.sleep(0.02)
        key = f"sahool:backfill:{run_id}"
        async with store.connection(tenant) as observer:
            assert not await observer.fetchval(
                "SELECT pg_try_advisory_lock(hashtextextended($1,0))", key
            ), "historical worker released ownership while its native thread was still active"
        assert not task.done() and not finished.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert calls == ["ndvi"], "cancelled worker started another indicator"
        async with store.connection(tenant) as observer:
            row = await observer.fetchrow("SELECT * FROM backfill_runs WHERE id=$1", run_id)
            item = await observer.fetchrow(
                "SELECT status,error FROM backfill_run_items WHERE run_id=$1 AND index_name='ndvi'",
                run_id,
            )
            if outcome == "provider_hold":
                assert row["status"] == "retry_wait"
                assert row["cdse_retry_due_at"] >= started_at + timedelta(seconds=120)
                assert item["status"] == "queued"
                assert not await backfill.run_once(pool), "provider hold was retried too early"
            else:
                assert item["status"] == "persisted"
                assert row["status"] in {"planned", "searching", "queued", "processing"}
            assert await observer.fetchval(
                "SELECT pg_try_advisory_lock(hashtextextended($1,0))", key
            ), "settled historical worker retained its session lock"
    finally:
        release.set()
        if task is not None:
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(task), 5)
        await pool.close()
        if run_id is not None:
            async with store.connection(tenant) as conn:
                await conn.execute("DELETE FROM backfill_runs WHERE id=$1", run_id)


@asynccontextmanager
async def historical_authority_run(monkeypatch, kind):
    """A saved CDSE plan and item in the same migrated DB consumed by the worker."""
    dsn = os.getenv("RASTER_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires a migrated isolated PostgreSQL test database")
    tenant = str(uuid.uuid4())
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("RASTER_BACKFILL_TENANTS", tenant)
    polygon = {
        "type": "Polygon",
        "coordinates": [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15.01], [44, 15]]],
    }
    plan = {
        "provider": "cdse",
        "gate": ["lab", 7],
        "months": 1,
        "scenes": [
            {
                "item_id": "scene-authority",
                "datetime": "2025-01-05T07:00:00Z",
                "provider": "cdse",
                "bbox": [44, 15, 44.01, 15.01],
                "cloud_cover_pct": 0,
            }
        ],
    }
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=1)
    run_id = None
    try:
        async with store.connection(tenant) as conn:
            run_id = await conn.fetchval(
                """INSERT INTO backfill_runs
                (tenant_id,field_id,run_kind,from_date,to_date,indices,clip_polygon_geojson,
                 geometry_revision,cdse_scene_plan)
                VALUES ($1::uuid,'field-authority',$2,'2025-01-05','2025-01-05',
                        '["ndvi"]',$3::jsonb,1,$4::jsonb) RETURNING id""",
                tenant,
                kind,
                json.dumps(polygon),
                json.dumps(plan),
            )
            await conn.execute(
                """INSERT INTO backfill_run_items
                (run_id,tenant_id,field_id,scene_id,index_name,acquisition_date,
                 provider,idempotency_key,status)
                VALUES ($1,$2::uuid,'field-authority','scene-authority','ndvi','2025-01-05',
                        'cdse',$3,'queued')""",
                run_id,
                tenant,
                uuid.uuid4().hex,
            )
        yield SimpleNamespace(tenant=tenant, run_id=run_id, plan=plan, pool=pool)
    finally:
        await pool.close()
        if run_id is not None:
            async with store.connection(tenant) as conn:
                await conn.execute("DELETE FROM backfill_runs WHERE id=$1", run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True])
async def test_historical_loop_closes_database_pool_after_shutdown(monkeypatch, tmp_path, busy):
    """Cancelling the owning loop must close its real PostgreSQL connections."""
    import backfill_admission_policy

    async with historical_authority_run(monkeypatch, "single_scene") as case:
        dsn = os.environ["RASTER_TEST_DATABASE_URL"]
        application = f"backfill-shutdown-{uuid.uuid4().hex}"
        separator = "&" if "?" in dsn else "?"
        monkeypatch.setenv("JOBS_DATABASE_URL", f"{dsn}{separator}application_name={application}")
        monkeypatch.setenv("WORKER_DB_POOL_MAX", "1")
        monkeypatch.setenv("WORKER_HEARTBEAT_DIR", str(tmp_path))
        monkeypatch.setattr(backfill, "_enabled", lambda: True)
        monkeypatch.setattr(backfill, "WORKER_POLL_SECONDS", 60)
        monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: True)

        async def resolve():
            return SimpleNamespace(
                degraded=False, use_cdse=True, environment_id="lab", generation=7
            )

        monkeypatch.setattr(imagery_source_gate, "resolve_active_source", resolve)
        entered, release = threading.Event(), threading.Event()

        def native_process(*_args):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test did not release native processing")
            return backfill.SceneOutcome(True)

        monkeypatch.setattr(backfill, "_process_scene_index", native_process)
        async with store.connection(case.tenant) as observer:
            if not busy:
                await observer.execute(
                    "UPDATE backfill_runs SET status='completed' WHERE id=$1", case.run_id
                )
            task = asyncio.create_task(backfill.loop_worker())
            try:
                async with asyncio.timeout(5):
                    while True:
                        if task.done():
                            await task
                            pytest.fail("worker exited before the shutdown point")
                        ready = (
                            entered.is_set()
                            if busy
                            else await backfill_admission_policy.has_live_partition(
                                observer, case.tenant
                            )
                        )
                        if ready:
                            break
                        await asyncio.sleep(0.005)
                assert await observer.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE application_name=$1", application
                ) == (1 if busy else 2)
                task.cancel()
                if busy:
                    await asyncio.sleep(0.01)
                    task.cancel()
                    await asyncio.sleep(0.01)
                    assert not task.done(), "pool cleanup overtook the active native operation"
                    assert await observer.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE application_name=$1)",
                        application,
                    )
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
                assert not await observer.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE application_name=$1)",
                    application,
                ), "cancelled worker left its pooled database connection open"
                assert not await backfill_admission_policy.has_live_partition(observer, case.tenant)
                if busy:
                    assert (
                        await observer.fetchval(
                            "SELECT status FROM backfill_runs WHERE id=$1", case.run_id
                        )
                        == "completed"
                    )
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await asyncio.wait_for(asyncio.shield(task), 5)
                # Also clean up the owned backends when testing an unfixed version.
                await observer.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE application_name=$1 AND pid<>pg_backend_pid()",
                    application,
                )


def forbid_imagery_calls(monkeypatch):
    calls = []

    def native(*args, **kwargs):
        calls.append("native")
        pytest.fail("untrusted or cancelled work started native imagery processing")

    async def provider(*args, **kwargs):
        calls.append("provider")
        pytest.fail("untrusted or cancelled work contacted an imagery provider")

    monkeypatch.setattr(backfill, "_process_scene_index", native)
    for name in (
        "stac_search_cdse",
        "stac_search_element84",
        "stac_search",
        "stac_search_landsat_unique",
    ):
        monkeypatch.setattr(backfill.stac_search_helpers, name, provider)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,mode,scheduled,item_status",
    [
        ("single_scene", "missing_scene", 0, "failed"),
        ("single_scene", "previous_failed_without_job", 0, "failed"),
        ("single_scene", "previous_failed", 1, "failed"),
        ("single_scene", "previous_persisted", 1, "persisted"),
        ("single_scene", "previous_skipped", 1, "skipped"),
        ("single_scene", "output_appeared", 1, "skipped"),
        ("single_scene", "ready_before_dispatch", 0, "skipped"),
        ("single_scene", "processing_failed", 1, "failed"),
        ("backfill", "output_appeared", 1, "skipped"),
        ("backfill", "ready_before_dispatch", 0, "skipped"),
    ],
)
async def test_historical_status_counts_assigned_jobs_in_pg(
    monkeypatch, kind, mode, scheduled, item_status
):
    """Count assigned jobs independently of lookup failures and resumed item status."""
    import db_persist
    from imagery_product_identity import canonical_processing_version

    async with historical_authority_run(monkeypatch, kind) as case:
        monkeypatch.setattr(db_persist, "DATABASE_URL", os.environ["RASTER_TEST_DATABASE_URL"])
        monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: True)

        async def resolve():
            return SimpleNamespace(
                degraded=False, use_cdse=True, environment_id="lab", generation=7
            )

        monkeypatch.setattr(imagery_source_gate, "resolve_active_source", resolve)
        calls = []

        def native_process(*_args):
            calls.append("native")
            return backfill.SceneOutcome(False, "fixture_processing_failed")

        monkeypatch.setattr(backfill, "_process_scene_index", native_process)
        async with store.connection(case.tenant) as conn:
            try:
                await conn.execute(
                    "UPDATE backfill_runs SET indices='[\"truecolor\"]' WHERE id=$1", case.run_id
                )
                await conn.execute(
                    "UPDATE backfill_run_items SET index_name='truecolor',idempotency_key=$2 "
                    "WHERE run_id=$1",
                    case.run_id,
                    backfill._idempotency_key(
                        case.tenant,
                        "field-authority",
                        1,
                        "cdse",
                        "scene-authority",
                        "truecolor",
                        canonical_processing_version(),
                    ),
                )
                if mode == "missing_scene":
                    await conn.execute(
                        "UPDATE backfill_runs SET cdse_scene_plan=$2::jsonb WHERE id=$1",
                        case.run_id,
                        json.dumps({**case.plan, "scenes": []}),
                    )
                if mode.startswith("previous_") or mode == "output_appeared":
                    await conn.execute(
                        "UPDATE backfill_runs SET status='processing',cdse_retry_due_at=now() "
                        "WHERE id=$1",
                        case.run_id,
                    )
                    await conn.execute(
                        "UPDATE backfill_run_items SET status=$2,job_id=$3 WHERE run_id=$1",
                        case.run_id,
                        "processing" if mode == "output_appeared" else item_status,
                        None if mode == "previous_failed_without_job" else "previous-assigned-job",
                    )
                if mode in {"output_appeared", "ready_before_dispatch"}:
                    # Real ready-asset preflight. Truecolor avoids unrelated native-QA fixtures.
                    await conn.execute(
                        "INSERT INTO raster_assets(tenant_id,field_id,scene_id,index_name,"
                        "acquisition_date,cog_uri,geometry_revision,algorithm_version,asset_status) "
                        "VALUES($1::uuid,'field-authority','scene-authority','truecolor',"
                        "'2025-01-05','s3://fixture/ready-truecolor.tif',1,$2,'ready')",
                        case.tenant,
                        canonical_processing_version(),
                    )
                assert await backfill.run_once(case.pool) == 1
                status = await db_persist.get_backfill_run_status(case.run_id, case.tenant)
                assert status is not None
                assert status["jobs_scheduled"] == scheduled
                assert status["item_counts"] == {item_status: 1}
                assert status["status"] in {"completed", "completed_with_errors"}
                assert calls == (["native"] if mode == "processing_failed" else [])
                assert not await backfill.run_once(case.pool)
            finally:
                await conn.execute(
                    "DELETE FROM raster_assets WHERE tenant_id=$1::uuid", case.tenant
                )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["backfill", "single_scene"])
async def test_ready_output_recovery_clears_previous_provider_hold_error(monkeypatch, kind):
    """A reused ready output settles the item after an actual durable provider hold."""
    import db_persist
    from imagery_product_identity import canonical_processing_version

    async with historical_authority_run(monkeypatch, kind) as case:
        monkeypatch.setattr(db_persist, "DATABASE_URL", os.environ["RASTER_TEST_DATABASE_URL"])
        monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: True)

        async def resolve():
            return SimpleNamespace(
                degraded=False, use_cdse=True, environment_id="lab", generation=7
            )

        monkeypatch.setattr(imagery_source_gate, "resolve_active_source", resolve)
        calls = []

        def held_process(*_args):
            calls.append("native")
            raise cdse_backfill_recovery.ProviderHold(120.0, "cdse_process_429")

        monkeypatch.setattr(backfill, "_process_scene_index", held_process)
        async with store.connection(case.tenant) as conn:
            try:
                await conn.execute(
                    "UPDATE backfill_runs SET indices='[\"truecolor\"]' WHERE id=$1", case.run_id
                )
                await conn.execute(
                    "UPDATE backfill_run_items SET index_name='truecolor',idempotency_key=$2 "
                    "WHERE run_id=$1",
                    case.run_id,
                    backfill._idempotency_key(
                        case.tenant,
                        "field-authority",
                        1,
                        "cdse",
                        "scene-authority",
                        "truecolor",
                        canonical_processing_version(),
                    ),
                )
                assert await backfill.run_once(case.pool) == 1
                held = await db_persist.get_backfill_run_status(case.run_id, case.tenant)
                assert held["status"] == "retry_wait" and held["error"] == "cdse_process_429"
                assert held["item_counts"] == {"queued": 1}
                before = await conn.fetchrow(
                    "SELECT job_id,error FROM backfill_run_items WHERE run_id=$1", case.run_id
                )
                assert before["job_id"] and before["error"] == "cdse_process_429"
                await conn.execute(
                    "INSERT INTO raster_assets(tenant_id,field_id,scene_id,index_name,"
                    "acquisition_date,cog_uri,geometry_revision,algorithm_version,asset_status) "
                    "VALUES($1::uuid,'field-authority','scene-authority','truecolor',"
                    "'2025-01-05','s3://fixture/ready-truecolor.tif',1,$2,'ready')",
                    case.tenant,
                    canonical_processing_version(),
                )
                await conn.execute(
                    "UPDATE backfill_runs SET cdse_retry_due_at=now()-interval '1 second' "
                    "WHERE id=$1",
                    case.run_id,
                )
                assert await backfill.run_once(case.pool) == 1
                recovered = await db_persist.get_backfill_run_status(case.run_id, case.tenant)
                assert recovered["status"] == "completed" and recovered["error"] is None
                assert recovered["item_counts"] == {"skipped": 1}
                assert recovered["jobs_scheduled"] == 1 and recovered["failed_items"] == []
                item = await conn.fetchrow(
                    "SELECT status,job_id,error,processed_at FROM backfill_run_items WHERE run_id=$1",
                    case.run_id,
                )
                assert item["status"] == "skipped" and item["processed_at"] is not None
                assert item["job_id"] == before["job_id"]
                assert calls == ["native"], "ready-output recovery repeated the provider request"
                assert item["error"] is None, (
                    "settled item retained an obsolete provider-hold error"
                )
            finally:
                await conn.execute(
                    "DELETE FROM raster_assets WHERE tenant_id=$1::uuid", case.tenant
                )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["backfill", "single_scene"])
@pytest.mark.parametrize("fault", ["gate_changed", "retry_budget", "retry_deadline"])
async def test_terminal_recovery_status_retains_assigned_job_count(monkeypatch, kind, fault):
    import db_persist
    from imagery_product_identity import canonical_processing_version

    async with historical_authority_run(monkeypatch, kind) as case:
        monkeypatch.setattr(db_persist, "DATABASE_URL", os.environ["RASTER_TEST_DATABASE_URL"])
        monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: True)
        calls, authority_assignments = [], []

        def native_process(*_args):
            calls.append("native")
            raise cdse_backfill_recovery.ProviderHold(60, "fixture_provider_hold")

        monkeypatch.setattr(backfill, "_process_scene_index", native_process)
        async with store.connection(case.tenant) as conn:

            async def resolve():
                assigned = await conn.fetchval(
                    "SELECT job_id FROM backfill_run_items WHERE run_id=$1", case.run_id
                )
                authority_assignments.append(assigned is not None)
                return SimpleNamespace(
                    degraded=False,
                    use_cdse=True,
                    environment_id="lab",
                    generation=8 if fault == "gate_changed" and assigned else 7,
                )

            monkeypatch.setattr(imagery_source_gate, "resolve_active_source", resolve)
            await conn.execute(
                "UPDATE backfill_runs SET indices='[\"truecolor\"]' WHERE id=$1", case.run_id
            )
            await conn.execute(
                "UPDATE backfill_run_items SET index_name='truecolor',idempotency_key=$2 "
                "WHERE run_id=$1",
                case.run_id,
                backfill._idempotency_key(
                    case.tenant,
                    "field-authority",
                    1,
                    "cdse",
                    "scene-authority",
                    "truecolor",
                    canonical_processing_version(),
                ),
            )
            if fault == "retry_budget":
                await conn.execute(
                    "UPDATE backfill_runs SET cdse_retry_attempts=$2 WHERE id=$1",
                    case.run_id,
                    cdse_backfill_recovery.MAX_ATTEMPTS,
                )
            elif fault == "retry_deadline":
                await conn.execute(
                    "UPDATE backfill_runs SET status='processing',cdse_retry_due_at=now(),"
                    "cdse_retry_started_at=now()-interval '9 hours' WHERE id=$1",
                    case.run_id,
                )
                await conn.execute(
                    "UPDATE backfill_run_items SET status='processing',job_id='prior-assignment' "
                    "WHERE run_id=$1",
                    case.run_id,
                )
            assert await backfill.run_once(case.pool) == 1
            assert await conn.fetchval(
                "SELECT job_id IS NOT NULL FROM backfill_run_items WHERE run_id=$1", case.run_id
            )
            status = await db_persist.get_backfill_run_status(case.run_id, case.tenant)
            assert status is not None and status["status"] == "failed"
            assert status["jobs_scheduled"] == 1
            assert status["item_counts"] == {"failed": 1}
            assert calls == (["native"] if fault == "retry_budget" else [])
            if fault == "gate_changed":
                assert authority_assignments == [False, True]
                assert status["error"] == "cdse_backfill_source_changed"
            else:
                assert status["error"].startswith("cdse_retry_exhausted:")
            assert not await backfill.run_once(case.pool)


@pytest.mark.asyncio
async def test_ready_asset_keeps_foreign_run_item_ownership(monkeypatch):
    import db_persist
    from imagery_product_identity import canonical_processing_version

    async with historical_authority_run(monkeypatch, "backfill") as case:
        monkeypatch.setattr(db_persist, "DATABASE_URL", os.environ["RASTER_TEST_DATABASE_URL"])
        monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: True)

        async def resolve():
            return SimpleNamespace(
                degraded=False, use_cdse=True, environment_id="lab", generation=7
            )

        monkeypatch.setattr(imagery_source_gate, "resolve_active_source", resolve)
        calls = forbid_imagery_calls(monkeypatch)
        async with store.connection(case.tenant) as conn:
            current = None
            try:
                await conn.execute(
                    "UPDATE backfill_runs SET status='processing',indices='[\"truecolor\"]' "
                    "WHERE id=$1",
                    case.run_id,
                )
                await conn.execute(
                    "UPDATE backfill_run_items SET index_name='truecolor',status='processing',"
                    "job_id='foreign-assignment',idempotency_key=$2 WHERE run_id=$1",
                    case.run_id,
                    backfill._idempotency_key(
                        case.tenant,
                        "field-authority",
                        1,
                        "cdse",
                        "scene-authority",
                        "truecolor",
                        canonical_processing_version(),
                    ),
                )
                current = await conn.fetchval(
                    "INSERT INTO backfill_runs(tenant_id,field_id,run_kind,from_date,to_date,indices,"
                    "clip_polygon_geojson,geometry_revision,cdse_scene_plan) "
                    "SELECT tenant_id,field_id,run_kind,from_date,to_date,indices,clip_polygon_geojson,"
                    "geometry_revision,cdse_scene_plan FROM backfill_runs WHERE id=$1 RETURNING id",
                    case.run_id,
                )
                await conn.execute(
                    "INSERT INTO raster_assets(tenant_id,field_id,scene_id,index_name,acquisition_date,"
                    "cog_uri,geometry_revision,algorithm_version,asset_status) "
                    "VALUES($1::uuid,'field-authority','scene-authority','truecolor','2025-01-05',"
                    "'s3://fixture/ready-truecolor.tif',1,$2,'ready')",
                    case.tenant,
                    canonical_processing_version(),
                )
                assert await backfill.run_once(case.pool) == 1
                status = await db_persist.get_backfill_run_status(current, case.tenant)
                assert status is not None and status["status"] == "completed"
                assert status["jobs_scheduled"] == 0 and status["items_skipped"] == 1
                assert status["item_counts"] == {}
                item = await conn.fetchrow(
                    "SELECT run_id,status,job_id FROM backfill_run_items WHERE run_id=$1",
                    case.run_id,
                )
                assert dict(item) == {
                    "run_id": case.run_id,
                    "status": "processing",
                    "job_id": "foreign-assignment",
                }
                assert not calls
            finally:
                if current is not None:
                    await conn.execute("DELETE FROM backfill_runs WHERE id=$1", current)
                await conn.execute(
                    "DELETE FROM raster_assets WHERE tenant_id=$1::uuid", case.tenant
                )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["backfill", "single_scene"])
@pytest.mark.parametrize(
    "degraded,provider,generation,expected",
    [
        (True, "element84", None, "retry_wait"),
        (False, "element84", 8, "failed"),
        (False, "cdse", 8, "failed"),
    ],
)
async def test_historical_authority_outage_defers_but_revocation_is_terminal_in_pg(
    monkeypatch, kind, degraded, provider, generation, expected
):
    async def resolve():
        return SimpleNamespace(
            degraded=degraded,
            use_cdse=provider == "cdse",
            generation=generation,
            environment_id="lab",
        )

    monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: True)
    monkeypatch.setattr(imagery_source_gate, "resolve_active_source", resolve)
    calls = forbid_imagery_calls(monkeypatch)
    async with historical_authority_run(monkeypatch, kind) as work:
        started_at = datetime.now(UTC)
        assert await backfill.run_once(work.pool) == 1
        async with store.connection(work.tenant) as conn:
            row = await conn.fetchrow("SELECT * FROM backfill_runs WHERE id=$1", work.run_id)
            item = await conn.fetchrow(
                "SELECT status,job_id FROM backfill_run_items WHERE run_id=$1", work.run_id
            )
            assert row["id"] == work.run_id and str(row["tenant_id"]) == work.tenant
            assert row["field_id"] == "field-authority" and row["run_kind"] == kind
            assert json.loads(row["cdse_scene_plan"]) == work.plan
            assert row["status"] == expected
            assert item["job_id"] is None
            if degraded:
                assert row["error"] == "cdse_activation_lookup_unavailable"
                assert row["cdse_retry_attempts"] == 1
                assert row["cdse_retry_started_at"] is not None
                assert row["cdse_retry_due_at"] >= started_at + timedelta(seconds=5)
                assert item["status"] == "queued"
            else:
                assert row["error"] == "cdse_backfill_source_changed"
                assert row["cdse_retry_attempts"] == 0
                assert row["cdse_retry_due_at"] is None
                assert item["status"] == "failed"
        assert not await backfill.run_once(work.pool), "terminal or deferred run was reclaimed"
        assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["backfill", "single_scene"])
async def test_cancel_during_authority_lookup_retains_unstarted_run_in_pg(monkeypatch, kind):
    entered, release = asyncio.Event(), asyncio.Event()

    async def resolve():
        entered.set()
        await release.wait()
        return SimpleNamespace(degraded=False, use_cdse=True, generation=7, environment_id="lab")

    monkeypatch.setattr(imagery_source_gate, "enforce_enabled", lambda: True)
    monkeypatch.setattr(imagery_source_gate, "resolve_active_source", resolve)
    calls = forbid_imagery_calls(monkeypatch)
    async with historical_authority_run(monkeypatch, kind) as work:
        task = asyncio.create_task(backfill.run_once(work.pool))
        key = f"sahool:backfill:{work.run_id}"
        try:
            await asyncio.wait_for(entered.wait(), 5)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0.01)
            async with store.connection(work.tenant) as observer:
                assert not await observer.fetchval(
                    "SELECT pg_try_advisory_lock(hashtextextended($1,0))", key
                )
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
            async with store.connection(work.tenant) as conn:
                row = await conn.fetchrow("SELECT * FROM backfill_runs WHERE id=$1", work.run_id)
                item = await conn.fetchrow(
                    "SELECT status,job_id FROM backfill_run_items WHERE run_id=$1", work.run_id
                )
                assert row["id"] == work.run_id and str(row["tenant_id"]) == work.tenant
                assert json.loads(row["cdse_scene_plan"]) == work.plan
                assert row["status"] in {"searching", "queued", "processing"}
                assert row["cdse_retry_attempts"] == 0
                assert row["cdse_retry_due_at"] is not None
                assert row["cdse_retry_due_at"] <= datetime.now(UTC)
                assert item["status"] == "queued" and item["job_id"] is None
                assert await conn.fetchval(
                    "SELECT pg_try_advisory_lock(hashtextextended($1,0))", key
                ), "finished cancelled worker retained its session lock"
            assert calls == []
        finally:
            release.set()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(task), 5)
