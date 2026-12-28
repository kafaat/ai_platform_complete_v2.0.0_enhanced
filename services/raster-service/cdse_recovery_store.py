"""Tenant-scoped CDSE jobs in the existing v154 lease table; no new DB role or schema."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from contextlib import asynccontextmanager

import asyncpg


def dsn():
    return os.environ.get("DATABASE_URL", "")


def partitions():
    source = os.getenv("RASTER_CDSE_RECOVERY_TENANTS") or os.getenv("RASTER_FOLLOWUP_TENANTS", "")
    return tuple(sorted({str(uuid.UUID(x.strip())) for x in source.split(",") if x.strip()}))


def _obj(value):
    return json.loads(value) if isinstance(value, str) else (value or {})


@asynccontextmanager
async def connection(tenant):
    conn = await asyncpg.connect(dsn(), timeout=6, command_timeout=20, statement_cache_size=0)
    try:
        # Dedicated session, never returned to a pool with this tenant or its advisory lock.
        await conn.execute("SELECT set_config('app.current_tenant',$1,false)", tenant)
        yield conn
    finally:
        await conn.close(timeout=5)


class AdmissionConflict(ValueError):
    """The same field change cannot admit a second payload or gate generation."""


def _identity(tenant, field, request, gate):
    return [
        tenant,
        field,
        {**request, "indicators": sorted(request["indicators"])},
        [gate.get("gate_generation"), gate.get("environment_id")] if gate else None,
    ]


async def enqueue(tenant, field, req, gate):
    request = req.model_dump(mode="json")
    request["indicators"] = list(dict.fromkeys(request["indicators"]))
    fixed_intent = request.get("admission_key")
    if not fixed_intent:
        request.pop("admission_key", None)  # preserve existing unkeyed identities
    # Keep the original execution order. Lock keyed retries across payload and gate changes.
    identity = _identity(tenant, field, request, gate)
    key = hashlib.sha256(
        json.dumps(
            [tenant, field, fixed_intent] if fixed_intent else identity,
            sort_keys=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    prefix = f"cdse-recovery:{key}:"
    async with connection(tenant) as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", prefix)
        existing = await conn.fetchrow(
            "SELECT job_id,status,request_payload FROM raster_batch_jobs WHERE tenant_id=$1::uuid "
            "AND claim_key LIKE $2 "
            + ("LIMIT 1" if fixed_intent else "AND status IN ('pending','processing') LIMIT 1"),
            tenant,
            prefix + "%",
        )
        if existing:
            if fixed_intent:
                prior = _obj(existing["request_payload"])
                if _identity(tenant, field, prior["request"], prior.get("gate")) != identity:
                    raise AdmissionConflict("cdse_admission_conflict")
            return {"job_id": existing["job_id"], "status": existing["status"]}
        job_id = "cdseq_" + uuid.uuid4().hex
        await conn.execute(
            "INSERT INTO raster_batch_jobs (claim_key,job_id,tenant_id,field_id,status,request_payload)"
            " VALUES ($1,$2,$3::uuid,$4,'pending',$5::jsonb)",
            prefix + job_id,
            job_id,
            tenant,
            field,
            json.dumps({"request": request, "gate": gate}),
        )
        return {"job_id": job_id, "status": "pending"}


async def snapshot(tenant, job_id):
    async with connection(tenant) as conn:
        r = await conn.fetchrow(
            "SELECT * FROM raster_batch_jobs WHERE tenant_id=$1::uuid AND job_id=$2 "
            "AND claim_key LIKE 'cdse-recovery:%'",
            tenant,
            job_id,
        )
    if not r:
        return None
    state = _obj(r["result_payload"])
    return {
        "job_id": job_id,
        "tenant_id": tenant,
        "provider": "cdse",
        "status": r["status"],
        "progress_pct": 100 if r["completed_at"] else 0,
        "created_at": r["created_at"].isoformat(),
        "finished_at": r["completed_at"].isoformat() if r["completed_at"] else None,
        "error_message": r["error_code"],
        "attempt_count": r["attempt_count"],
        "retry_at": r["lease_expires_at"].isoformat()
        if r["status"] == "pending" and r["lease_expires_at"]
        else None,
        "cdse_results": state.get("cdse_results", {}),
        "cdse_failed": state.get("cdse_failed", {}),
        "cdse_persisted": state.get("cdse_persisted", {}),
        "cdse_persisted_count": sum(state.get("cdse_persisted", {}).values()),
    }


async def claim(conn, tenant):
    # Session-level advisory lock spans processing without an open transaction. It is
    # automatically released by PostgreSQL on process death. A processing row without
    # an owner session is immediately reclaimable: no SLA-sized lease timeout.
    due = """tenant_id=$1::uuid AND claim_key LIKE 'cdse-recovery:%' AND
        (status='processing' OR (status='pending' AND
        (lease_expires_at IS NULL OR lease_expires_at<=clock_timestamp())))"""
    async with conn.transaction():
        rows = await conn.fetch(
            "SELECT claim_key FROM raster_batch_jobs WHERE "
            + due
            + " ORDER BY (status='processing'), lease_expires_at NULLS FIRST, created_at FOR UPDATE SKIP LOCKED LIMIT 32",
            tenant,
        )
        for row in rows:
            key = row["claim_key"]
            if not await conn.fetchval("SELECT pg_try_advisory_lock(hashtextextended($1,1))", key):
                continue
            return await conn.fetchrow(
                "UPDATE raster_batch_jobs SET status='processing',attempt_count=attempt_count+1,"
                "lease_owner=$3,lease_token=$4,lease_expires_at=NULL,updated_at=now() "
                "WHERE tenant_id=$1::uuid AND claim_key=$2 RETURNING *",
                tenant,
                key,
                os.getenv("HOSTNAME", "raster-worker"),
                uuid.uuid4().hex,
            )
    return None


async def settle(conn, row, state, status, delay, error):
    result = await conn.execute(
        """UPDATE raster_batch_jobs SET status=$4,result_payload=$5::jsonb,error_code=$6,
        lease_expires_at=CASE WHEN $4='pending' THEN clock_timestamp()+$7::float8*interval '1 second' END,
        lease_owner=NULL,lease_token=NULL,updated_at=now(),
        completed_at=CASE WHEN $4 IN ('completed','failed') THEN now() END
        WHERE tenant_id=$1 AND job_id=$2 AND lease_token=$3 AND status='processing'""",
        row["tenant_id"],
        row["job_id"],
        row["lease_token"],
        status,
        json.dumps(state, allow_nan=False),
        error,
        delay,
    )
    if result != "UPDATE 1":
        raise RuntimeError("cdse_lease_lost")
