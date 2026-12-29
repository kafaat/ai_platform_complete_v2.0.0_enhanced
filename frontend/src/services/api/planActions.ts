import { assertInspectionSession, type InspectionScope } from '../../lib/inspectionSession';
import { kongApi } from './client';
import { nonempty, sha256, type PlanHistory } from './decisionPlanHistory';

export function canOperate(ctx: InspectionScope) {
  return ['owner', 'manager'].includes(String(ctx.session[2]));
}

function check(ctx: InspectionScope) {
  assertInspectionSession(ctx);
  if (!canOperate(ctx)) throw new Error('operator_required');
}

export function currentRefs(plan: PlanHistory) {
  const refs = plan.dispatch_evidence;
  if (!refs || plan.expired || plan.plan_state !== 'planned' || !sha256(plan.plan_digest) ||
      ![refs.policy_version, refs.weather_snapshot_id, refs.resource_snapshot_id].every(nonempty) ||
      !(Date.parse(refs.valid_until) > Date.now()) ||
      (plan.planned_end !== null && !(Date.parse(plan.planned_end) > Date.now()))) return null;
  return refs;
}

export async function authorizeReviewedPlan(ctx: InspectionScope, plan: PlanHistory) {
  check(ctx);
  const refs = currentRefs(plan);
  if (!refs || plan.authorization !== null) throw new Error('dispatch_unavailable');
  await kongApi.post(`/api/v1/execution-plans/${encodeURIComponent(plan.execution_plan_id)}/authorize-dispatch`, {
    decision_id: plan.decision_id, review_id: plan.review_id, candidate_lineage_id: plan.candidate_lineage_id,
    expected_plan_digest: plan.plan_digest, expected_plan_state: 'planned',
    policy_version: refs.policy_version, weather_snapshot_id: refs.weather_snapshot_id,
    resource_snapshot_id: refs.resource_snapshot_id, idempotency_key: `plan-grant:${plan.execution_plan_id}:${plan.plan_digest}`,
  }, { expectedAuthScope: ctx.authScope });
  assertInspectionSession(ctx);
}
