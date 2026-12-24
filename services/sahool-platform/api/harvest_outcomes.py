"""Link measured yield to delivered, season-bound predictions. One authoritative writer."""

from __future__ import annotations

import hashlib
import json
import logging
import math

from core.outcome_reconciler import find_stored_value, reconcile_recommendation_outcome_labels
from fastapi import HTTPException

from api.api_models import OutcomeRecordRequest
from api.decision_sor_mode import get_platform_decision_sor_mode

logger = logging.getLogger(__name__)


def harvest_payload(row, actual, digest):
    """Use the first harvest date, never the retry date, for the maturity window."""
    raw = find_stored_value(row["recommendation"], "predicted_yield_t_ha")
    if (
        row["match_count"] != 1
        or not row["issued_at"]
        or not row["harvest_date"]
        or not isinstance(raw, (float, int))
        or isinstance(raw, bool)
        or not 0 <= raw <= 99999.999
        or not math.isfinite(raw)
        or not 0 < actual <= 99999.999
        or not 0 < len(row["rec_id"]) <= 64
    ):
        return None
    labels = reconcile_recommendation_outcome_labels(
        stored=dict(row),
        client_predicted=None,
        client_matured=False,
        actual=float(actual),
        crop=row["crop"],
        field_id=row["field_id"],
        now=row["harvest_date"].isoformat(),
    )
    if not labels["matured_within_lag"]:
        return None
    scope = [str(row["tenant_id"]), row["field_id"], row["season_id"], row["rec_id"], digest]
    key = hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()
    return dict(
        recommendation_id=row["rec_id"],
        field_id=row["field_id"],
        season_id=row["season_id"],
        outcome="actual_recorded",
        idempotency_key="harvest:" + key,
        metadata={
            **labels,
            "source": "verified_harvest",
            "harvest_digest": digest,
            "farm_id": row["farm_id"],
            "crop": row["crop"],
            "actual_yield_t_ha": float(actual),
        },
    )


async def reconcile_harvest_outcomes(
    conn, *, user, field_id, season_id, crop, actual_yield_t_ha, harvest_digest
):
    """Caller owns the season lock and transaction including lot and financial evidence."""
    from api.routers.recommendations import _record_platform_outcome

    tenant = str(user.tenant_id)
    remote = get_platform_decision_sor_mode().strict_decision_service_required
    owner = "decision-service" if remote else "sahool-platform"
    rows = await conn.fetch(
        """SELECT r.tenant_id,r.field_id,s.season_id,f.farm_id,r.crop,r.rec_id,r.issued_at,
                  r.recommendation, (SELECT count(*) FROM recommendations x
                    WHERE x.tenant_id=r.tenant_id AND x.rec_id=r.rec_id) AS match_count,
                  (SELECT min(harvest_date) FROM harvest_lots l WHERE l.tenant_id=r.tenant_id
                    AND l.field_id=r.field_id AND l.season_id=s.season_id) AS harvest_date
           FROM recommendations r JOIN fields f USING(tenant_id,field_id)
           JOIN seasons s USING(tenant_id,field_id)
           WHERE r.tenant_id=$1::uuid AND r.field_id=$2 AND s.season_id=$3 AND r.crop=$4
             AND r.delivered AND (r.farm_id IS NULL OR r.farm_id=f.farm_id)
             AND r.provenance #>> '{input_snapshot,canonical_agronomic_context,season_id}'=$3
             AND s.harvest_digest=$5 AND (r.issued_at AT TIME ZONE 'UTC')::date >= s.sowing_date
             AND (s.season_end IS NULL OR (r.issued_at AT TIME ZONE 'UTC')::date <= s.season_end)
           ORDER BY r.rec_id FOR SHARE OF r""",
        tenant,
        field_id,
        season_id,
        crop,
        harvest_digest,
    )
    counts = dict(recorded=0, pending=0, replayed=0, ineligible=0, missing_prediction=0)
    for row in rows:
        payload = harvest_payload(row, actual_yield_t_ha, harvest_digest)
        if payload is None:
            counts["ineligible"] += 1
            if find_stored_value(row["recommendation"], "predicted_yield_t_ha") is None:
                counts["missing_prediction"] += 1
            continue
        key = payload["idempotency_key"]
        # The unique key remains in force across writer cutovers.
        created = await conn.fetchval(
            """INSERT INTO harvest_outcome_links
                (tenant_id,field_id,season_id,recommendation_id,harvest_digest,owner,delivery_key,payload)
               VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8::jsonb)
               ON CONFLICT (tenant_id,recommendation_id) DO NOTHING RETURNING TRUE""",
            tenant,
            field_id,
            season_id,
            row["rec_id"],
            harvest_digest,
            owner,
            key,
            json.dumps(payload, allow_nan=False),
        )
        if not created:
            old = await conn.fetchrow(
                """SELECT delivery_key,outcome_id FROM harvest_outcome_links
                   WHERE tenant_id=$1::uuid AND recommendation_id=$2""",
                tenant,
                row["rec_id"],
            )
            if not old or old["delivery_key"] != key:
                raise HTTPException(409, "harvest_outcome_link_conflict")
            counts["replayed" if old["outcome_id"] else "pending"] += 1
        elif remote:
            counts["pending"] += 1
        else:
            req = OutcomeRecordRequest(
                field_id=field_id,
                season_id=season_id,
                farm_id=row["farm_id"],
                crop=crop,
                recommendation_id=row["rec_id"],
                actual_yield_t_ha=float(actual_yield_t_ha),
                predicted_yield_t_ha=payload["metadata"]["predicted_yield_t_ha"],
            )
            result = await _record_platform_outcome(
                conn, req, user, measured_at=row["harvest_date"].isoformat()
            )
            if result.get("season_id") != season_id or not result.get("matured_within_lag"):
                raise HTTPException(409, "harvest_outcome_unverified")
            await conn.execute(
                """UPDATE harvest_outcome_links SET outcome_id=$3, delivered_at=now()
                   WHERE tenant_id=$1::uuid AND delivery_key=$2""",
                tenant,
                key,
                result["outcome_id"],
            )
            counts["replayed" if result.get("replayed") else "recorded"] += 1
    return counts


async def send_verified(job, send):
    payload = job["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    receipt = await send(payload, tenant_id=str(job["tenant_id"]))
    if not isinstance(receipt, dict):
        return None
    oid = receipt.get("outcome_id")
    if (
        receipt.get("authoritative") is True
        and receipt.get("persisted") is True
        and receipt.get("tenant_id") == str(job["tenant_id"])
        and receipt.get("recommendation_id") == job["recommendation_id"]
        and type(oid) is int
        and oid > 0
    ):
        return oid
    return None


async def dispatch_harvest(pool, send):
    """One scoped pool claims in one statement. No open transaction during HTTP."""
    if not get_platform_decision_sor_mode().strict_decision_service_required:
        return 0
    async with pool.acquire() as conn:
        jobs = await conn.fetch(
            """WITH claim AS (
                 SELECT tenant_id,delivery_key FROM harvest_outcome_links
                 WHERE owner='decision-service' AND outcome_id IS NULL AND next_attempt_at<=now()
                 ORDER BY next_attempt_at,tenant_id,delivery_key LIMIT 8 FOR UPDATE SKIP LOCKED)
               UPDATE harvest_outcome_links l SET attempts=attempts+1,
                 next_attempt_at=now()+make_interval(secs=>LEAST(3600,120*power(2,LEAST(attempts,5)))::int)
               FROM claim c WHERE l.tenant_id=c.tenant_id AND l.delivery_key=c.delivery_key
               RETURNING l.tenant_id,l.delivery_key,l.recommendation_id,l.payload,l.attempts"""
        )
    delivered = 0
    for job in jobs:
        try:
            oid = await send_verified(job, send)
        except Exception as exc:
            logger.warning("harvest delivery deferred: %s", type(exc).__name__)
            continue
        if not oid:
            logger.warning("harvest receipt unconfirmed")
            continue
        async with pool.acquire() as conn:
            ack = await conn.fetchval(
                """UPDATE harvest_outcome_links SET outcome_id=$4,delivered_at=now()
                   WHERE tenant_id=$1 AND delivery_key=$2 AND attempts=$3 AND outcome_id IS NULL
                   RETURNING TRUE""",
                job["tenant_id"],
                job["delivery_key"],
                job["attempts"],
                oid,
            )
        delivered += int(bool(ack))
    return delivered


async def dispatch_pending_tenants(pool, send):
    """Use the jobs role for discovery only. No payloads read outside tenant RLS."""
    from core.canonical_schemas import UserRole, UserSchema

    from api.platform_runtime import tenant_connection

    if not get_platform_decision_sor_mode().strict_decision_service_required:
        return 0
    async with pool.acquire() as discovery:
        tenants = await discovery.fetch("""SELECT tenant_id FROM harvest_outcome_links
            WHERE owner='decision-service' AND outcome_id IS NULL AND next_attempt_at<=now()
            GROUP BY tenant_id ORDER BY min(next_attempt_at),tenant_id LIMIT 8""")

    class ScopedPool:
        def __init__(self, tenant):
            self.actor = UserSchema("system-scheduler", str(tenant), UserRole.OWNER, "نظام الجدولة")

        def acquire(self):
            return tenant_connection(self.actor)

    delivered = 0
    for tenant in tenants:
        try:
            delivered += await dispatch_harvest(ScopedPool(tenant["tenant_id"]), send)
        except Exception as exc:
            logger.warning("harvest tenant dispatch deferred: %s", type(exc).__name__)
    return delivered


def register_harvest_dispatch(scheduler, cluster_singleton):
    from api.decision_service_client import record_recommendation_outcome

    def pool_getter():
        from api import main

        return main._JOBS_POOL

    async def sweep():
        pool = pool_getter()
        if pool is not None:
            await dispatch_pending_tenants(pool, record_recommendation_outcome)
        elif get_platform_decision_sor_mode().strict_decision_service_required:
            logger.warning("harvest dispatch requires the jobs pool")

    name = "harvest_outcome_dispatch"
    scheduler.register(name, 30, cluster_singleton(sweep, task_name=name, pool_getter=pool_getter))


async def read_harvest_context(conn, user, field_id, *, with_economics=False):
    """Last sealed harvest, separate from the current crop and active season."""
    from core.authorization import Permission

    from api.farm_scope import allowed_on_server_farm, require_server_farm_scope
    from api.harvest_reconciliation import read_harvest_economics

    unavailable = {"available": False, "reason": "harvest_unavailable"}
    try:
        async with conn.transaction():
            await require_server_farm_scope(conn, user)
            row = await conn.fetchrow(
                """SELECT s.season_id,f.farm_id,s.actual_yield_kg_ha,s.harvested_area_ha,s.harvest_digest,
                          max(l.harvest_date) AS harvest_date, min(l.crop) AS crop
                   FROM seasons s JOIN fields f USING(tenant_id,field_id)
                   JOIN harvest_lots l USING(tenant_id,field_id,season_id)
                   WHERE s.tenant_id=$1::uuid AND s.field_id=$2 AND s.harvest_digest IS NOT NULL
                   GROUP BY s.season_id,f.farm_id,s.actual_yield_kg_ha,s.harvested_area_ha,s.harvest_digest
                   ORDER BY max(l.harvest_date) DESC, s.season_id LIMIT 1""",
                str(user.tenant_id),
                field_id,
            )
        if (
            not row
            or not row["farm_id"]
            or not allowed_on_server_farm(user, Permission.FIELD_VIEW, row["farm_id"])
        ):
            return unavailable, unavailable
        measure = {
            "available": True,
            "source": "verified_harvest",
            "harvest_digest": row["harvest_digest"],
            "season_id": row["season_id"],
            "crop": row["crop"],
            "harvest_date": row["harvest_date"].isoformat(),
            "actual_yield_kg_ha": float(row["actual_yield_kg_ha"]),
            "harvested_area_ha": float(row["harvested_area_ha"]),
        }
    except Exception as exc:
        logger.warning("harvest history unavailable: %s", type(exc).__name__)
        return unavailable, unavailable
    if with_economics and allowed_on_server_farm(user, Permission.ANALYTICS_VIEW, row["farm_id"]):
        try:
            async with conn.transaction():
                return measure, await read_harvest_economics(
                    conn,
                    user=user,
                    tenant_id=str(user.tenant_id),
                    field_id=field_id,
                    season_id=row["season_id"],
                )
        except Exception as exc:
            logger.warning("harvest economics unavailable: %s", type(exc).__name__)
    return measure, unavailable
