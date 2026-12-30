"""Read-only activation review evidence. Never return artifact URIs or raw metadata."""

from __future__ import annotations

import persistence


async def list_activation_queue(*, tenant_id: str, limit: int) -> list[dict]:
    """One tenant snapshot of eligible, unreviewed, internally consistent candidates."""
    conn = await persistence._connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rows = await conn.fetch(
                """SELECT r.activation_request_id, r.requested_by, r.target_environment,
                          r.model_id, r.feature_set_id, r.candidate_artifact_digest,
                          r.evaluation_run_id, r.promotion_decision_id,
                          p.policy_version, p.policy_snapshot->>'primary_metric' AS primary_metric,
                          p.metric_deltas, e.evaluator_version, e.dataset_count,
                          e.dataset_fingerprint, e.baseline_metrics, e.candidate_metrics
                     FROM decision_model_activation_requests r
                     JOIN decision_model_promotion_decisions p
                       ON p.tenant_id=r.tenant_id AND p.promotion_decision_id=r.promotion_decision_id
                      AND p.evaluation_run_id=r.evaluation_run_id AND p.model_id=r.model_id
                      AND p.feature_set_id IS NOT DISTINCT FROM r.feature_set_id
                      AND p.candidate_artifact_digest=r.candidate_artifact_digest
                      AND p.candidate_artifact_uri=r.candidate_artifact_uri
                     JOIN decision_model_evaluation_runs e
                       ON e.tenant_id=r.tenant_id AND e.evaluation_run_id=r.evaluation_run_id
                      AND e.model_id=r.model_id AND e.feature_set_id IS NOT DISTINCT FROM r.feature_set_id
                      AND e.candidate_artifact_digest=r.candidate_artifact_digest
                      AND e.candidate_artifact_uri=r.candidate_artifact_uri
                    WHERE r.tenant_id=$1::uuid AND r.requested_state='pending_activation_approval'
                      AND p.decision_state='promotion_eligible' AND e.evaluation_state='evaluated'
                      AND NOT EXISTS (
                          SELECT 1 FROM decision_model_activation_reviews v
                          WHERE v.tenant_id=r.tenant_id AND v.activation_request_id=r.activation_request_id)
                    ORDER BY r.requested_at, r.activation_request_id LIMIT $2""",
                tenant_id,
                limit,
            )
            items = []
            for row in rows:
                item = dict(row)
                for name in ("metric_deltas", "baseline_metrics", "candidate_metrics"):
                    item[name] = persistence._jsonish(item[name])
                items.append(item)
            return items
    finally:
        await conn.close()


async def list_model_releases(*, tenant_id: str, actor: str, limit: int) -> list[dict]:
    """The caller's own immutable evaluations, including any promotion and requested targets."""
    conn = await persistence._connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rows = await conn.fetch(
                """SELECT e.evaluation_run_id, e.evaluated_by, e.model_id, e.feature_set_id,
                          e.candidate_artifact_digest, e.evaluator_version, e.dataset_count,
                          e.dataset_fingerprint, e.baseline_metrics, e.candidate_metrics,
                          p.promotion_decision_id, p.policy_version, p.decision_state, p.decision_reason,
                          ARRAY(SELECT r.target_environment FROM decision_model_activation_requests r
                                WHERE r.tenant_id=e.tenant_id
                                  AND r.promotion_decision_id=p.promotion_decision_id
                                ORDER BY r.target_environment) AS requested_environments
                     FROM decision_model_evaluation_runs e
                     LEFT JOIN decision_model_promotion_decisions p
                       ON p.tenant_id=e.tenant_id AND p.evaluation_run_id=e.evaluation_run_id
                    WHERE e.tenant_id=$1::uuid AND e.evaluated_by=$2 AND e.evaluation_state='evaluated'
                      AND (p.promotion_decision_id IS NULL OR (
                           p.model_id=e.model_id AND p.feature_set_id IS NOT DISTINCT FROM e.feature_set_id
                           AND p.candidate_artifact_digest=e.candidate_artifact_digest
                           AND p.candidate_artifact_uri=e.candidate_artifact_uri))
                    ORDER BY e.evaluated_at DESC, e.evaluation_run_id LIMIT $3""",
                tenant_id,
                actor,
                limit,
            )
            return [
                {
                    **dict(row),
                    "baseline_metrics": persistence._jsonish(row["baseline_metrics"]),
                    "candidate_metrics": persistence._jsonish(row["candidate_metrics"]),
                }
                for row in rows
            ]
    finally:
        await conn.close()
