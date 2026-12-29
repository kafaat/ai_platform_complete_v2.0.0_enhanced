"""Issue and re-read evidence for a human irrigation task, never a device command."""

import os
import re
from datetime import UTC, datetime, timedelta

from api.water_ledger_compute import ledger_day_start, ledger_today

# Rank before filtering eligibility. A later refusal must hide a previously good gate.
_CURRENT = """
WITH graph AS (
 SELECT *, count(*) OVER (PARTITION BY created_at) AS ties
 FROM canonical_irrigation_capability_graphs
 WHERE tenant_id=$1::uuid AND field_id=$2 AND season_id=$3
 ORDER BY created_at DESC LIMIT 1
), gate AS (
 SELECT *, count(*) OVER (PARTITION BY created_at) AS ties
 FROM irrigation_executability_gates
 WHERE tenant_id=$1::uuid AND field_id::text=$2 AND season_id::text=$3
 ORDER BY created_at DESC LIMIT 1
)
SELECT g.executability_digest, g.valid_until, w.weather_snapshot_id,
       w.ledger_id, w.updated_at, c.maximum_safe_depth_mm_event
FROM graph c JOIN gate g USING (tenant_id, project_id, machine_id)
JOIN irrigation_projects p ON p.id=c.project_id AND p.tenant_id=c.tenant_id
JOIN fields f ON f.tenant_id=c.tenant_id AND f.field_id=c.field_id AND f.farm_id=p.farm_id
JOIN water_ledger w ON w.tenant_id=c.tenant_id AND w.field_id=c.field_id
WHERE c.ties=1 AND g.ties=1 AND c.status='verified' AND c.operational_eligible
  AND c.capability_digest=g.irrigation_capability_digest
  AND g.execution_allowed AND g.blocking_reasons='[]'::jsonb AND g.valid_until>clock_timestamp()
  AND p.lifecycle_state IN ('certified','operational')
  AND (p.field_id IS NULL OR p.field_id=c.field_id)
  AND (p.season_id IS NULL OR p.season_id=c.season_id)
  AND w.ledger_date=$4 AND w.et0_quality='validated' AND w.et0_method='fao56_penman_monteith'
  AND w.et0_mm IS NOT NULL AND w.weather_snapshot_id IS NOT NULL
"""


def source_revision(proof):
    """Stable assignment, sample and limits. Ignore ages that change with wall time."""
    from api.irrigation_runtime_orchestrator import _digest

    verdicts = sorted(proof.get("source_verdicts", []), key=lambda v: str(v["water_source_id"]))
    return _digest({"mode": proof["mode"], "sources": verdicts})


async def current(conn, tenant, field, season):
    target = os.getenv("IRRIGATION_TASK_TARGET_ID", "").strip()
    policy = os.getenv("IRRIGATION_TASK_POLICY_VERSION", "").strip()
    if not target or not policy or "unresolved" in policy or not season:
        return None
    # Recheck at bind, authorization and claim. The first recommendation's
    # source check cannot attest to a sample recorded after that read.
    from api.irrigation_runtime_orchestrator import _current_salinity_proof, _salinity_blocker

    now = max(datetime.now(UTC), await conn.fetchval("SELECT clock_timestamp()"))
    proof = await _current_salinity_proof(conn, field_id=field, now=now)
    if _salinity_blocker(proof) is not None:
        return None
    day = ledger_today()
    row = await conn.fetchrow(_CURRENT, tenant, field, season, day)
    if (
        not row
        or not row["weather_snapshot_id"].strip()
        or not re.fullmatch("[0-9a-f]{64}", row["executability_digest"])
    ):
        return None
    end = min(ledger_day_start(day + timedelta(days=1)), row["valid_until"])
    return {
        "dispatch_evidence": {
            "policy_version": policy,
            "weather_snapshot_id": row["weather_snapshot_id"],
            "resource_snapshot_id": row["executability_digest"],
            "valid_until": end.astimezone(UTC).isoformat(),
        },
        "task_source": {
            "water_source_revision": source_revision(proof),
            "target_id": target,
            "season_id": season,
            "ledger_id": str(row["ledger_id"]),
            "ledger_revision": row["updated_at"].astimezone(UTC).isoformat(),
            "maximum_safe_depth_mm_event": float(row["maximum_safe_depth_mm_event"]),
        },
    }


async def bind(user, candidate, policy, ledger):
    """Only server-side references enter the candidate, before its content identity is sealed."""
    from api import platform_runtime

    if (
        not os.getenv("IRRIGATION_TASK_TARGET_ID")
        or not ledger
        or ledger.get("ledger_date") != ledger_today()
    ):
        return
    revision = ledger.get("updated_at")
    if (
        ledger.get("ledger_id") is None
        or not isinstance(revision, datetime)
        or revision.tzinfo is None
    ):
        return
    rec, evidence = candidate["recommendation"], candidate["provenance"]
    if (
        rec["should_irrigate"] is not True
        or rec["forecast_hold"]
        or candidate["requires_expert_review"]
        or evidence["applied_water_status"] != "recorded"
    ):
        return
    async with platform_runtime.tenant_connection(user, read_only=True) as conn:
        snapshot = await current(
            conn, str(user.tenant_id), candidate["field_id"], candidate["season_id"]
        )
    attach(candidate, policy, ledger, snapshot)


def attach(candidate, policy, ledger, snapshot):
    """Reject evidence read from a different version of today's water ledger."""
    if not snapshot:
        return
    rec, evidence = candidate["recommendation"], candidate["provenance"]
    revision = ledger["updated_at"]
    source = snapshot["task_source"]
    if (
        source["ledger_id"] != str(ledger["ledger_id"])
        or source["ledger_revision"] != revision.astimezone(UTC).isoformat()
        or ledger["ledger_date"] != ledger_today()
    ):
        return
    refs = snapshot["dispatch_evidence"]
    depth = rec.get("application", {}).get("gross_refill_mm")
    if (
        policy == refs["policy_version"]
        and evidence["et0"] == refs["weather_snapshot_id"]
        and type(depth) in (float, int)
        and 0 < depth <= snapshot["task_source"]["maximum_safe_depth_mm_event"]
    ):
        candidate.update(snapshot)
