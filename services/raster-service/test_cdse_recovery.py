"""Process-level crash/retry, owner fencing and idempotence; PostgreSQL tests use the CI DSN."""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import cdse_recovery as recovery
import cdse_recovery_store as store
import httpx
import pytest
import yaml
from cdse_retry_policy import retry_delay
from fastapi import HTTPException
from raster_api_models import ProcessCdseRequest


@pytest.mark.parametrize(
    "status,header,expected",
    [
        (429, "3398", 3.398),
        (503, "3", 3.0),
        (504, None, 0),
        (403, None, None),
        (400, None, None),
        (500, None, None),
    ],
)
def test_retry_classification(status, header, expected):
    req = httpx.Request("POST", "https://example.test")
    err = httpx.HTTPStatusError(
        "upstream",
        request=req,
        response=httpx.Response(status, headers={"Retry-After": header} if header else {}),
    )
    assert retry_delay(err) == expected


@pytest.mark.asyncio
async def test_unserved_partition_rejects_before_writing(monkeypatch):
    monkeypatch.delenv("RASTER_CDSE_RECOVERY_TENANTS", raising=False)
    monkeypatch.delenv("RASTER_FOLLOWUP_TENANTS", raising=False)
    monkeypatch.setitem(recovery._STATE, "worker_running", True)
    with pytest.raises(HTTPException) as exc:
        await recovery.admit(str(uuid.uuid4()), "field", None, None)
    assert exc.value.status_code == 503
    assert exc.value.detail == "cdse_recovery_partition_unavailable"


@pytest.mark.asyncio
async def test_a_served_tenant_is_refused_before_writing_while_no_worker_runs(monkeypatch):
    """Lab receipt 2222-v1, R8: an accepted job would wait for a worker that is not there."""
    tenant, asked = str(uuid.uuid4()), []

    async def enqueue(*args):
        asked.append(args)
        return {"job_id": "j"}

    monkeypatch.setenv("RASTER_CDSE_RECOVERY_TENANTS", tenant)
    monkeypatch.setattr(recovery.store, "enqueue", enqueue)
    monkeypatch.setitem(recovery._STATE, "worker_running", False)
    with pytest.raises(HTTPException) as exc:
        await recovery.admit(tenant, "field", None, None)
    assert (exc.value.status_code, asked) == (503, [])
    assert exc.value.detail == "cdse_recovery_partition_unavailable"
    monkeypatch.setitem(recovery._STATE, "worker_running", True)
    assert (await recovery.admit(tenant, "field", SimpleNamespace(indicators=["ndvi"]), None))[
        "queued"
    ]
    assert len(asked) == 1


_NO_TENANT = (
    "no tenant is configured for CDSE (RASTER_CDSE_RECOVERY_TENANTS, RASTER_FOLLOWUP_TENANTS): "
    "every /process-cdse request that asks for a job is refused with 503"
)


@pytest.mark.parametrize(
    "dsn,recovery_tenants,followup_tenants,enabled,warned",
    [
        ("postgresql://db/none", "", "", "true", True),
        ("postgresql://db/none", ",", str(uuid.UUID(int=1)), "true", True),
        ("postgresql://db/none", "", "", "false", False),
        ("postgresql://db/none", str(uuid.UUID(int=1)), "", "true", False),
        ("postgresql://db/none", "", str(uuid.UUID(int=1)), "true", False),
        ("", "", "", "true", False),
    ],
)
@pytest.mark.asyncio
async def test_startup_says_when_no_tenant_is_served(
    monkeypatch, dsn, recovery_tenants, followup_tenants, enabled, warned
):
    """With CDSE, a database and no tenant every CDSE request is refused, and startup says so."""
    import follow_up_runtime
    import observation_sweep
    import raster_app_lifecycle
    import raster_read_pool

    from shared import db_role_guard

    async def nothing(*_args, **_kwargs):
        return None

    @asynccontextmanager
    async def no_pool(_dsn):
        yield

    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("CDSE_ENABLED", enabled)
    monkeypatch.setenv("CDSE_CLIENT_ID", "id")
    monkeypatch.setenv("CDSE_CLIENT_SECRET", "placeholder")
    monkeypatch.setenv("RASTER_CDSE_RECOVERY_TENANTS", recovery_tenants)
    monkeypatch.setenv("RASTER_FOLLOWUP_TENANTS", followup_tenants)
    monkeypatch.setattr(db_role_guard, "assert_dsn_role_rls_safe", nothing)
    monkeypatch.setattr(follow_up_runtime, "configured_tenants", lambda: ())
    monkeypatch.setattr(follow_up_runtime, "startup_check", nothing)
    monkeypatch.setattr(observation_sweep, "skip_reason", lambda: "test")
    monkeypatch.setattr(recovery, "serve", nothing)
    monkeypatch.setattr(raster_read_pool, "serve", no_pool)
    log = MagicMock()
    lifespan = raster_app_lifecycle.make_lifespan(
        logger=log,
        object_store_module=MagicMock(),
        database_url_getter=lambda: dsn,
        layer_evict_enabled=lambda: False,
        layer_evict_subscriber=nothing,
    )
    async with lifespan(MagicMock()):
        pass
    said = [call.args for call in log.warning.call_args_list if "/process-cdse" in str(call)]
    assert said == ([(_NO_TENANT,)] if warned else [])


def test_the_cloud_policy_setting_reaches_every_raster_process():
    """``CDSE_CLOUD_POLICY`` in ``.env`` has to reach the processes that read it."""
    root = Path(__file__).resolve().parents[2]
    services = yaml.safe_load((root / "docker-compose.v9.yml").read_text("utf-8"))["services"]
    for name in ("sahool-raster-service", "sahool-raster-backfill-scan-worker"):
        assert services[name]["environment"]["CDSE_CLOUD_POLICY"] == "${CDSE_CLOUD_POLICY:-strict}"
    values = yaml.safe_load((root / "helm/sahool/values.yaml").read_text("utf-8"))
    found = [
        block["sahool-raster-service"]["env"]["CDSE_CLOUD_POLICY"]
        for block in values.values()
        if isinstance(block, dict) and "sahool-raster-service" in block
    ]
    assert found == ["strict"]


@pytest.fixture
async def tenant(monkeypatch):
    dsn = os.getenv("RASTER_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("requires a migrated isolated PostgreSQL test database")
    monkeypatch.setenv("DATABASE_URL", dsn)
    tenant = str(uuid.uuid4())
    try:
        yield tenant
    finally:
        async with store.connection(tenant) as conn:
            await conn.execute("DELETE FROM raster_batch_jobs WHERE tenant_id=$1::uuid", tenant)


def request(tenant, inds=("ndvi",)):
    return ProcessCdseRequest(
        tenant_id=tenant, bbox=[44, 15, 44.01, 15.01], indicators=list(inds), date_from="2025-01-05"
    )


@pytest.mark.asyncio
async def test_concurrent_admission_fencing_and_real_process_crash(tenant):
    req = request(tenant)
    # Independent connections + changing authorization timestamps still share one active job.
    receipts = await asyncio.gather(
        *(
            store.enqueue(
                tenant, "field", req, {"gate_generation": 8, "decision_timestamp": str(n)}
            )
            for n in range(8)
        )
    )
    (jid,) = {j["job_id"] for j in receipts}
    assert not await store.snapshot(str(uuid.uuid4()), jid)
    script = """
import sys,os,asyncio
import cdse_recovery_store as store
async def main():
    async with store.connection(sys.argv[1]) as conn:
        row=await store.claim(conn,sys.argv[1])
        print(row['job_id'],flush=True)
        await asyncio.get_running_loop().run_in_executor(None,sys.stdin.readline)
        os._exit(21)
asyncio.run(main())
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        tenant,
        env={**os.environ, "PYTHONPATH": str(__import__("pathlib").Path(store.__file__).parent)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert (await asyncio.wait_for(proc.stdout.readline(), 8)).decode().strip() == jid
        async with store.connection(tenant) as conn:
            assert await store.claim(conn, tenant) is None
            # Another logical job (even for this same tenant) is not locked.
            second = await store.enqueue(tenant, "field2", req, None)
            other = await store.claim(conn, tenant)
            assert other["job_id"] == second["job_id"]
            await store.settle(conn, other, {}, "completed", 0, None)
        proc.stdin.write(b"exit\n")
        await proc.stdin.drain()
        assert await asyncio.wait_for(proc.wait(), 8) == 21
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    async with store.connection(tenant) as conn:
        reclaimed = await store.claim(conn, tenant)
        assert reclaimed["attempt_count"] == 2 and reclaimed["job_id"] == jid
        with pytest.raises(RuntimeError, match="cdse_lease_lost"):
            await store.settle(
                conn, {**dict(reclaimed), "lease_token": "stale"}, {}, "completed", 0, None
            )
        await store.settle(conn, reclaimed, {}, "completed", 0, None)
    assert (await store.snapshot(tenant, jid))["status"] == "completed"


@pytest.mark.asyncio
async def test_retry_after_persists_without_requeueing_completed_indices(tenant, monkeypatch):
    req = request(tenant, ("ndvi", "ndmi"))
    jid = (await store.enqueue(tenant, "field", req, None))["job_id"]
    ran = []

    async def perform(row, req, state, gate):
        ran.append(req.indicators)
        if len(ran) == 1:
            return {
                "cdse_persisted": {"ndvi": True},
                "cdse_results": {"ndvi": "layer-a"},
                "cdse_failed": {"ndmi": "HTTPStatusError"},
                "_cdse_retry": {"ndmi": 180},
            }
        return {"cdse_persisted": {"ndmi": True}, "cdse_results": {"ndmi": "layer-b"}}

    monkeypatch.setattr(recovery, "_run", perform)
    start = datetime.now(UTC)
    assert await recovery.work_one(tenant)
    waiting = await store.snapshot(tenant, jid)
    assert waiting["status"] == "pending" and waiting["cdse_results"] == {"ndvi": "layer-a"}
    assert datetime.fromisoformat(waiting["retry_at"]) >= start + timedelta(seconds=179)
    assert not await recovery.work_one(tenant)
    async with store.connection(tenant) as conn:
        # Advance only this isolated DB clock deadline, not the OS clock.
        await conn.execute(
            "UPDATE raster_batch_jobs SET lease_expires_at=now() WHERE job_id=$1", jid
        )
    assert await recovery.work_one(tenant) and not await recovery.work_one(tenant)
    snap = await store.snapshot(tenant, jid)
    assert snap["status"] == "completed" and snap["cdse_persisted_count"] == 2
    assert ran == [["ndvi", "ndmi"], ["ndmi"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["terminal", "exhaust", "unacceptable_hold"])
async def test_bounded_or_terminal_failure(tenant, monkeypatch, action):
    monkeypatch.setenv("RASTER_CDSE_RECOVERY_MAX_ATTEMPTS", "1" if action == "exhaust" else "4")
    jid = (await store.enqueue(tenant, "field", request(tenant), None))["job_id"]

    async def perform(*args):
        return {
            "cdse_failed": {
                "ndvi": "invalid_native_raster" if action == "terminal" else "upstream"
            },
            "_cdse_retry": {}
            if action == "terminal"
            else {"ndvi": 90000 if action == "unacceptable_hold" else 1},
        }

    monkeypatch.setattr(recovery, "_run", perform)
    assert await recovery.work_one(tenant) and not await recovery.work_one(tenant)
    snap = await store.snapshot(tenant, jid)
    assert snap["status"] == "failed" and snap["attempt_count"] == 1 and not snap["cdse_results"]


@pytest.mark.asyncio
async def test_default_queue_outlasts_six_hour_maintenance_and_recovers_without_resubmit(
    tenant, monkeypatch, record_property
):
    """Accelerate only this job's due time. Real claim/settle, PostgreSQL and attempt budget."""
    for name in ("RASTER_CDSE_RECOVERY_MAX_ATTEMPTS", "RASTER_CDSE_RECOVERY_BACKOFF_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    duration = 6 * 3600
    elapsed = 0.0
    starts = []
    jid = (await store.enqueue(tenant, "field", request(tenant), None))["job_id"]

    async def provider(*args):
        starts.append(elapsed)
        if elapsed < duration:
            return {"cdse_failed": {"ndvi": "HTTPStatusError"}, "_cdse_retry": {"ndvi": 0.0}}
        return {"cdse_results": {"ndvi": "known-layer"}, "cdse_persisted": {"ndvi": True}}

    monkeypatch.setattr(recovery, "_run", provider)
    # Observe the real settlement. now() is the transaction start, whereas
    # lease_expires_at is anchored to clock_timestamp() inside the UPDATE.
    original_settle = store.settle
    scheduled = []

    async def observe_settle(conn, row, state, status, delay, error):
        before = await conn.fetchval("SELECT clock_timestamp()")
        await original_settle(conn, row, state, status, delay, error)
        if status == "pending":
            after = await conn.fetchval("SELECT clock_timestamp()")
            scheduled.append((before, after, delay))

    monkeypatch.setattr(store, "settle", observe_settle)
    async with store.connection(tenant) as clock:
        for attempt in range(129):
            assert await recovery.work_one(tenant)
            row = await clock.fetchrow(
                "SELECT status,lease_expires_at FROM raster_batch_jobs WHERE job_id=$1", jid
            )
            if row["status"] == "completed":
                break
            assert row["status"] == "pending", "retry budget was exhausted before provider recovery"
            assert len(scheduled) == attempt + 1
            before, after, delay = scheduled[-1]
            assert delay == min(300, 5 * 2**attempt)
            offset = timedelta(seconds=delay)
            assert before + offset <= row["lease_expires_at"] <= after + offset
            assert not await recovery.work_one(tenant), (
                "job was eligible before PostgreSQL deadline"
            )
            elapsed += delay
            await clock.execute(
                "UPDATE raster_batch_jobs SET lease_expires_at=now() WHERE job_id=$1", jid
            )
    receipt = await store.snapshot(tenant, jid)
    assert receipt["status"] == "completed" and receipt["cdse_persisted_count"] == 1
    assert receipt["attempt_count"] == len(starts) < 128
    assert starts[:7] == [0, 5, 15, 35, 75, 155, 315]
    record_property("simulated_outage_seconds", duration)
    record_property("simulated_recovered_seconds", elapsed - duration)
    record_property("real_postgres_attempts", len(starts))
    assert duration <= elapsed < duration + 300


def test_durable_process_defers_immediately_preserving_the_server_hold(monkeypatch):
    from time import time

    import cdse_client as cdse

    monkeypatch.setenv("CDSE_PROCESS_MAX_RETRIES", "5")
    monkeypatch.setenv("CDSE_PROCESS_MIN_INTERVAL_SECONDS", "0")
    calls = []

    def provider(url, **kwargs):
        calls.append(url)
        return httpx.Response(503, request=httpx.Request("POST", url), headers={"Retry-After": "9"})

    monkeypatch.setattr(
        cdse.time, "sleep", lambda delay: pytest.fail(f"unexpected worker sleep: {delay}")
    )
    monkeypatch.setattr(httpx, "post", provider)
    cli = cdse.CdseClient(base_url="https://example.test")
    cli._token, cli._token_exp = "fixture", time() + 3600
    with pytest.raises(httpx.HTTPStatusError) as err:
        cli.process_index(
            index="ndvi",
            bbox=[44, 15, 44.01, 15.01],
            time_from="2025-01-05T00:00:00Z",
            time_to="2025-01-05T23:59:59Z",
            externally_scheduled=True,
        )
    assert len(calls) == 1 and retry_delay(err.value) == 9
