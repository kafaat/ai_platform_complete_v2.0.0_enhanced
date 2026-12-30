"""Read-only projections of the authoritative plan, receipt and verified result.

Never expose the command, device credentials, raw evidence or an idempotency key.
Reviewers act on the identifiers read here. The writers lock and re-read their
sources and enforce identity, version, evidence and actor checks independently.
"""

from __future__ import annotations

import math
from typing import Any

import persistence


def has_observation(actual: Any, metrics: Any) -> bool:
    """A measured zero or a witnessed boolean is evidence, a reference alone isn't."""
    for raw in (actual, metrics):
        obj = persistence._jsonish(raw)
        if isinstance(obj, dict) and any(
            type(value) in (int, bool) or (type(value) is float and math.isfinite(value))
            for key, value in obj.items()
            if key not in {"review_scope", "field_id", "season_id"}
        ):
            return True
    return False


def mismatched_scope(source, values: dict) -> bool:
    """The operator's selection cannot relabel an outcome from a different visit."""
    if not isinstance(values, dict) or "review_scope" not in values:
        return False  # Earlier clients send no scope. Scope is always taken from the DB.
    # A legacy decision may carry a season in its value only. Compare to the same
    # read projection, but keep canonical lineage columns unchanged on INSERT.
    season = source["season_id"]
    embedded = source.get("embedded_season")
    if season is not None and embedded is not None and season != embedded:
        return True
    return values["review_scope"] != {
        "field_id": source["field_id"],
        "season_id": season if season is not None else embedded,
        "decision_id": source["decision_id"],
        "execution_request_id": source["execution_request_id"],
    }


async def list_execution_reviews(
    *, tenant_id: str, limit: int, workflow: str, field_id: str | None, season_id: str | None
) -> list[dict]:
    """One tenant-scoped snapshot. A terminal receipt is never projected as a verdict."""
    conn = await persistence._connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rows = await conn.fetch(
                """SELECT d.field_id, COALESCE(d.season_id, d.decision_value->>'season_id') AS season_id,
                          p.decision_id, p.review_id, p.candidate_lineage_id, p.execution_plan_id,
                          p.operation_type, p.planned_start, p.planned_end, p.request_hash AS plan_digest,
                          CASE WHEN jsonb_typeof(p.target_zone_ids)='array' THEN
                              jsonb_array_length(p.target_zone_ids) END AS zone_count,
                          CASE WHEN jsonb_typeof(p.required_resources)='array' THEN
                              jsonb_array_length(p.required_resources) END AS resource_count,
                          rv.reviewed_by, rv.policy_version, a.dispatch_authorization_id,
                          er.execution_request_id, er.target_type, er.status AS receipt_status,
                          er.requested_by, er.receipt_id, o.outcome_id, o.evidence_snapshot_id,
                          o.verification_state, o.success, o.actual, o.metrics
                     FROM decision_execution_plans p
                     JOIN decision_record d
                       ON d.tenant_id=p.tenant_id AND d.decision_id=p.decision_id
                      AND d.candidate_lineage_id=p.candidate_lineage_id
                     JOIN decision_reviews rv
                       ON rv.tenant_id=p.tenant_id AND rv.review_id=p.review_id AND rv.action='approve'
                      AND rv.decision_id=p.decision_id AND rv.candidate_lineage_id=p.candidate_lineage_id
                      AND rv.approved_decision_value_digest=p.decision_value_digest
                     LEFT JOIN decision_dispatch_authorizations a
                       ON a.tenant_id=p.tenant_id AND a.execution_plan_id=p.execution_plan_id
                     LEFT JOIN decision_execution_requests er
                       ON er.tenant_id=a.tenant_id AND er.dispatch_authorization_id=a.dispatch_authorization_id
                      AND er.execution_plan_id=p.execution_plan_id AND er.decision_id=p.decision_id
                     LEFT JOIN decision_execution_delivery_attempts da
                       ON da.tenant_id=er.tenant_id AND da.execution_request_id=er.execution_request_id
                      AND da.receipt_id=er.receipt_id AND da.receipt_status=er.status
                     LEFT JOIN outcome_record o
                       ON o.tenant_id=er.tenant_id AND o.execution_request_id=er.execution_request_id
                    WHERE p.tenant_id=$1::uuid AND d.field_id IS NOT NULL
                      AND ($3::text IS NULL OR d.field_id=$3)
                      AND ($4::text IS NULL OR COALESCE(d.season_id, d.decision_value->>'season_id')=$4)
                      AND (d.season_id IS NULL OR d.decision_value->>'season_id' IS NULL
                           OR d.season_id=d.decision_value->>'season_id')
                      AND CASE WHEN $5='authorization' THEN
                         a.dispatch_authorization_id IS NULL AND p.status='planned'
                         AND d.review_state='approved' AND d.decision_value_digest=p.decision_value_digest
                         AND (p.planned_end IS NULL OR p.planned_end >= now())
                      ELSE
                         a.decision_id=p.decision_id AND a.review_id=p.review_id
                         AND a.candidate_lineage_id=p.candidate_lineage_id
                         AND er.status IN ('accepted','failed') AND er.status=er.receipt_status
                         AND da.receipt_id IS NOT NULL
                         AND (o.outcome_id IS NULL OR (
                              o.receipt_id=er.receipt_id AND o.decision_id=er.decision_id
                              AND o.execution_plan_id=p.execution_plan_id
                              AND o.dispatch_authorization_id=a.dispatch_authorization_id
                              AND o.verification_state IN ('verified_success','verified_failure')
                              AND o.success=(o.verification_state='verified_success')
                              AND (NOT o.success OR (er.target_type='task' AND er.status='accepted'))
                              AND o.evidence_snapshot_id IS NOT NULL))
                      END
                    ORDER BY (o.outcome_id IS NULL) DESC, p.created_at DESC, p.execution_plan_id,
                             er.execution_request_id LIMIT $2""",
                tenant_id,
                limit,
                field_id,
                season_id,
                workflow,
            )
            result = []
            for record in rows:
                item = dict(record)
                actual, metrics = item.pop("actual"), item.pop("metrics")
                if item["outcome_id"]:
                    actual = persistence._jsonish(actual)
                    if not has_observation(actual, metrics) or mismatched_scope(item, actual):
                        continue
                    if isinstance(actual, dict):
                        value = actual.get("observed_value")
                        key, unit = actual.get("measurement"), actual.get("unit")
                        if (
                            type(value) in (float, int)
                            and abs(value) <= 2**53 - 1
                            and all(isinstance(v, str) and 0 < len(v) <= 200 for v in (key, unit))
                        ):
                            item["observation"] = {"value": value, "measurement": key, "unit": unit}
                item["planned_start"] = persistence._iso(item["planned_start"])
                item["planned_end"] = persistence._iso(item["planned_end"])
                result.append(item)
            return result
    finally:
        await conn.close()
