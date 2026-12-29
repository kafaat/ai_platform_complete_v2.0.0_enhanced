"""Admission and autonomous retry of CDSE work. One database session lock per active job."""

from __future__ import annotations

import asyncio
import logging
import math
import os

import cdse_recovery_store as store
import imagery_source_gate
from cdse_recovery_tasks import finish_claim, stop_requested
from fastapi import HTTPException

log = logging.getLogger(__name__)
_STATE = {"worker_running": False, "last_error": None}


def readiness():
    return {
        **_STATE,
        "database_configured": bool(store.dsn()),
        "partitions": len(store.partitions()),
    }


def refuses_every_tenant() -> bool:
    """CDSE and a database are configured and no tenant is served: ``admit`` answers 503 always."""
    import cdse_client

    return cdse_client.is_configured() and bool(store.dsn()) and not store.partitions()


def _seconds(env, default, minimum, maximum):
    try:
        value = float(os.getenv(env, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value)) if math.isfinite(value) else default


async def admit(tenant, field, req, gate):
    if tenant not in store.partitions() or not _STATE["worker_running"]:
        raise HTTPException(503, "cdse_recovery_partition_unavailable")
    try:
        job = await store.enqueue(tenant, field, req, gate)
    except store.AdmissionConflict as exc:
        raise HTTPException(409, "cdse_admission_conflict") from exc
    except Exception as exc:
        log.warning("CDSE job admission failed: %s", type(exc).__name__)
        raise HTTPException(503, "cdse_recovery_store_unavailable") from exc
    return {
        "provider": "cdse",
        "available": True,
        "queued": True,
        "durable": True,
        **job,
        "indicators": list(req.indicators),
    }


async def status(job_id):
    from raster_security_context import REQ_TENANT

    tenant = REQ_TENANT.get()
    if not tenant or not store.dsn():
        return None
    try:
        import uuid

        tenant = str(uuid.UUID(str(tenant)))
    except ValueError:
        return None
    try:
        return await store.snapshot(tenant, job_id)
    except Exception as exc:
        raise HTTPException(503, "cdse_recovery_store_unavailable") from exc


async def _run(row, req, state, gate):
    from cdse_client import is_configured
    from raster_field_runtime import _cdse_request_on_stored_field, _run_cdse_processing
    from raster_runtime_state import JOBS

    if stop_requested():
        return {"_cdse_deferred": list(req.indicators)}
    tenant = str(row["tenant_id"])
    if imagery_source_gate.enforce_enabled() or gate:
        decision = await imagery_source_gate.resolve_active_source()
        if decision.degraded:
            raise HTTPException(503, "cdse_activation_lookup_unavailable")
        if not decision.use_cdse or (
            gate
            and (decision.generation, decision.environment_id)
            != (gate.get("gate_generation"), gate.get("environment_id"))
        ):
            raise ValueError("cdse_activation_changed")
    if not is_configured():
        raise ValueError("cdse_not_configured")
    bound = await _cdse_request_on_stored_field(row["field_id"], req, tenant)
    if bound.geometry != req.geometry or bound.geometry_revision != req.geometry_revision:
        raise ValueError("cdse_field_geometry_changed")
    if stop_requested():
        return {"_cdse_deferred": list(req.indicators)}
    job_id = row["job_id"]
    JOBS.set(
        job_id,
        {
            "job_id": job_id,
            "tenant_id": tenant,
            "status": "pending",
            "provider": "cdse",
            "_durable_anchor": row["created_at"].isoformat(),
            "_durable_window": state.get("_durable_window"),
        },
    )

    def process():
        _run_cdse_processing(job_id, row["field_id"], req)
        return JOBS.get(job_id) or {}

    return await asyncio.to_thread(process)


async def work_one(tenant):
    async with store.connection(tenant) as conn:
        row = await store.claim(conn, tenant)
        if not row:
            return False
        await finish_claim(_work_claimed(conn, row, tenant))
    return True


async def _work_claimed(conn, row, tenant):
    from raster_api_models import ProcessCdseRequest

    state = store._obj(row["result_payload"])
    try:
        wire = store._obj(row["request_payload"])
        req = ProcessCdseRequest.model_validate(wire["request"])
    except (ValueError, TypeError, KeyError):
        await store.settle(conn, row, {}, "failed", 0.0, "invalid_durable_request")
        return
    remaining = state.get("remaining", req.indicators)
    state.setdefault("cdse_results", {})
    state.setdefault("cdse_failed", {})
    state.setdefault("cdse_persisted", {})
    limit = int(_seconds("RASTER_CDSE_RECOVERY_MAX_ATTEMPTS", 128, 1, 256))
    attempt = row["attempt_count"]
    if attempt > limit:  # Includes process death during the previous attempt.
        await store.settle(conn, row, state, "failed", 0.0, "cdse_retry_exhausted")
        return
    req = req.model_copy(update={"indicators": remaining})
    from raster_security_context import REQ_TENANT

    token = REQ_TENANT.set(tenant)
    try:
        result = await _run(row, req, state, wire.get("gate"))
    except Exception as exc:
        code = getattr(exc, "detail", None) if isinstance(exc, HTTPException) else None
        # A temporary outage of the geometry authority is retryable; wrong owner,
        # changed revision, missing geometry and revoked gates are terminal.
        again = isinstance(exc, HTTPException) and exc.status_code == 503
        result = {
            "cdse_failed": {
                i: (str(code) if isinstance(code, str) else type(exc).__name__) for i in remaining
            },
            "_cdse_retry": dict.fromkeys(remaining, 0.0) if again else {},
        }
    finally:
        REQ_TENANT.reset(token)
    retries = result.get("_cdse_retry", {})
    deferred = result.get("_cdse_deferred", ())
    failed = result.get("cdse_failed", {})
    for ind in remaining:
        if result.get("cdse_persisted", {}).get(ind) is True and ind in result.get(
            "cdse_results", {}
        ):
            state["cdse_results"][ind] = result["cdse_results"][ind]
            state["cdse_persisted"][ind] = True
        elif ind not in retries and ind not in deferred:
            state["cdse_failed"][ind] = failed.get(ind, "output_not_persisted")
    if result.get("_durable_window"):
        state["_durable_window"] = result["_durable_window"]
    state["remaining"] = [i for i in remaining if i in retries or i in deferred]
    if retries:
        base = _seconds("RASTER_CDSE_RECOVERY_BACKOFF_SECONDS", 5, 0.1, 120)
        delay = max(min(300.0, base * 2 ** min(10, attempt - 1)), *retries.values())
        # Refuse extremely long holds instead of retrying early, or scheduling forever.
        if attempt < limit and math.isfinite(delay) and delay <= 86400:
            await store.settle(
                conn, row, state, "pending", delay, "provider_temporarily_unavailable"
            )
            return
        for i in state["remaining"]:
            state["cdse_failed"][i] = failed.get(i, "cdse_retry_exhausted")
        state["remaining"] = []
    elif state["remaining"]:
        await store.settle(conn, row, state, "pending", 0.0, "worker_interrupted")
        return
    completed = bool(state["cdse_results"])
    await store.settle(
        conn,
        row,
        state,
        "completed" if completed else "failed",
        0.0,
        None if completed else "cdse_processing_failed",
    )


async def serve(tenants):
    pause = _seconds("RASTER_CDSE_RECOVERY_POLL_SECONDS", 3, 0.1, 60)
    _STATE.update(worker_running=True, last_error=None)
    try:
        while True:
            busy = False
            for tenant in tenants:
                try:
                    busy = await work_one(tenant) or busy
                    _STATE["last_error"] = None
                except Exception as exc:
                    _STATE["last_error"] = type(exc).__name__
                    log.warning("CDSE recovery polling: %s", type(exc).__name__)
            await asyncio.sleep(0 if busy else pause)
    finally:
        _STATE["worker_running"] = False
