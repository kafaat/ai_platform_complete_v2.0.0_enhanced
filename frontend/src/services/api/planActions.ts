import { assertInspectionSession, type InspectionScope } from '../../lib/inspectionSession';
import { kongApi } from './client';
import { nonempty, sha256, validatedReview, type IrrigationWorkflowCandidate, type DeliveryRecord, type PlanHistory } from './decisionPlanHistory';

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

export async function authorizeReviewedPlan(ctx: InspectionScope, plan: PlanHistory, reason: string) {
  check(ctx);
  const refs = currentRefs(plan);
  if (!refs || plan.authorization !== null || !reason.trim()) throw new Error('dispatch_unavailable');
  await kongApi.post(`/api/v1/execution-plans/${encodeURIComponent(plan.execution_plan_id)}/authorize-dispatch`, {
    decision_id: plan.decision_id, review_id: plan.review_id, candidate_lineage_id: plan.candidate_lineage_id,
    authorization_reason: reason.trim(), expected_plan_digest: plan.plan_digest, expected_plan_state: 'planned',
    policy_version: refs.policy_version, weather_snapshot_id: refs.weather_snapshot_id,
    resource_snapshot_id: refs.resource_snapshot_id, idempotency_key: `plan-grant:${plan.execution_plan_id}:${plan.plan_digest}`,
  }, { expectedAuthScope: ctx.authScope });
  assertInspectionSession(ctx);
}

export function humanTarget(plan: PlanHistory) {
  const grant = plan.authorization;
  const refs = currentRefs(plan);
  return grant && refs && grant.state === 'authorized' && grant.execution_plan_id === plan.execution_plan_id &&
    grant.policy_version === refs.policy_version && grant.resource_snapshot_id === refs.resource_snapshot_id &&
    grant.weather_snapshot_id === refs.weather_snapshot_id && Array.isArray(grant.requests) &&
    !grant.requests.length && plan.operation_type === 'irrigation' && nonempty(plan.task_target_id)
    ? plan.task_target_id : null;
}

export async function requestHumanTask(ctx: InspectionScope, plan: PlanHistory, field: string) {
  check(ctx);
  const target = humanTarget(plan);
  const grant = plan.authorization?.dispatch_authorization_id;
  if (!target || !nonempty(grant) || !nonempty(field)) throw new Error('task_unavailable');
  await kongApi.post(`/api/v1/dispatch-authorizations/${encodeURIComponent(grant)}/execute`, {
    dispatch_authorization_id: grant, execution_plan_id: plan.execution_plan_id,
    decision_id: plan.decision_id, operation_type: plan.operation_type, target_type: 'task',
    target_id: target, command_payload: { field_id: field }, idempotency_key: `human:${grant}`,
  }, { expectedAuthScope: ctx.authScope });
  assertInspectionSession(ctx);
}

export function terminal(plan: PlanHistory, row: DeliveryRecord) {
  return row.dispatch_authorization_id === plan.authorization?.dispatch_authorization_id &&
    nonempty(row.execution_request_id) && nonempty(row.delivery_attempt_id) && nonempty(row.receipt_id) &&
    ['accepted', 'failed'].includes(row.request_state);
}

export async function verifyDelivery(ctx: InspectionScope, plan: PlanHistory, row: DeliveryRecord, data: FormData) {
  check(ctx);
  const state = data.get('state');
  const snapshot = String(data.get('snapshot') ?? '').trim();
  const measurement = String(data.get('measurement') ?? '').trim();
  const value = String(data.get('observed_value') ?? '').trim();
  const unit = String(data.get('unit') ?? '').trim();
  if (!terminal(plan, row) || row.verified_outcome_id !== null || !snapshot || !measurement || !unit ||
      !value || !Number.isFinite(Number(value)) ||
      !(state === 'verified_failure' || (row.request_state === 'accepted' && row.target_type === 'task' && state === 'verified_success'))) {
    throw new Error('unverified_receipt');
  }
  await kongApi.post(`/api/v1/execution-requests/${encodeURIComponent(row.execution_request_id)}/verify-outcome`, {
    dispatch_authorization_id: row.dispatch_authorization_id, execution_plan_id: plan.execution_plan_id,
    decision_id: plan.decision_id, receipt_id: row.receipt_id, verification_state: state,
    evidence_snapshot_id: snapshot, actual: { measurement, observed_value: Number(value), unit }, metrics: {},
    idempotency_key: `verify:${row.execution_request_id}`,
  }, { expectedAuthScope: ctx.authScope });
  assertInspectionSession(ctx);
}

export function verifiedLabel(plan: PlanHistory, row: DeliveryRecord) {
  if (!terminal(plan, row) || !nonempty(row.evidence_snapshot_id) ||
      !nonempty(row.verified_outcome_id) || !Array.isArray(row.attributions)) return null;
  if (row.verification_state === 'verified_failure') return 'failure';
  return row.verification_state === 'verified_success' && row.request_state === 'accepted' ? 'success' : null;
}

export async function attributeOutcome(ctx: InspectionScope, plan: PlanHistory, row: DeliveryRecord, model: string) {
  check(ctx);
  const label = verifiedLabel(plan, row);
  const id = row.verified_outcome_id;
  if (!label || !id || !model || row.attributions.some(a => a.model_id === model)) throw new Error('invalid_attribution');
  await kongApi.post(`/api/v1/outcomes/${encodeURIComponent(id)}/learning-attribution`, {
    model_id: model, evidence_snapshot_id: row.evidence_snapshot_id, label,
    attribution_method: 'verified_outcome', idempotency_key: `attribute:${id}:${model}`,
  }, { expectedAuthScope: ctx.authScope });
  assertInspectionSession(ctx);
}

export function reviewedTask(candidate: IrrigationWorkflowCandidate) {
  const review = candidate.review;
  const value = candidate.decision_value;
  const source = value?.task_source as Record<string, unknown> | undefined;
  const refs = value?.dispatch_evidence as Record<string, unknown> | undefined;
  if (candidate.stage !== 'candidate' || candidate.decision_type !== 'irrigation' ||
    candidate.review_state !== 'approved' || candidate.plan_history !== null ||
    !validatedReview(candidate, review) || !nonempty(candidate.field_id) ||
    !source || !nonempty(source.target_id) || !nonempty(source.season_id) ||
    source.season_id !== (candidate.season_id ?? value?.season_id) ||
    !refs || !sha256(refs.resource_snapshot_id) || !nonempty(refs.weather_snapshot_id) ||
    !nonempty(refs.policy_version) || !nonempty(refs.valid_until) ||
    !(Date.parse(refs.valid_until) > Date.now())) return null;
  return { review, target: source.target_id, end: refs.valid_until, weather: refs.weather_snapshot_id,
    resource: refs.resource_snapshot_id, policy: refs.policy_version };
}

export async function planReviewedTask(ctx: InspectionScope, candidate: IrrigationWorkflowCandidate) {
  check(ctx);
  const proof = reviewedTask(candidate);
  if (!proof) throw new Error('task_evidence_missing');
  await kongApi.post(`/api/v1/decisions/${encodeURIComponent(candidate.decision_id)}/execution-plan`, {
    review_id: proof.review.review_id, candidate_lineage_id: candidate.candidate_lineage_id,
    operation_type: 'irrigation', planned_end: proof.end,
    required_resources: [{ target_type: 'task', target_id: proof.target }],
    idempotency_key: `human-plan:${proof.review.review_id}:${proof.review.decision_value_digest}`,
  }, { expectedAuthScope: ctx.authScope });
  assertInspectionSession(ctx);
}
