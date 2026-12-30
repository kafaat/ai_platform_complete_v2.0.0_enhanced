// Decision Service owns the immutable chain. A review can enqueue a command,
// never claim it or report that a registry alias changed.
import { getAuthScope } from '../../lib/authStorage';
import { kongApi } from './client';
import type { ProposalScope } from './governedLearning';

export type Environment = 'staging' | 'production';
export type Metric = { metric: string; baseline: number; candidate: number };
export interface Evidence {
  model_id: string;
  feature_set_id: string | null;
  candidate_artifact_digest: string;
  dataset_fingerprint: string;
  dataset_count: number;
  evaluator_version: string;
  metrics: Metric[];
}
export interface Evaluation extends Evidence {
  candidate_artifact_uri: string;
  artifact_format: string;
  holdout: {
    tested_independent_fields: number;
    tested_independent_seasons: number;
    dataset_frozen_at: string;
    evaluation_completed_at: string;
  };
}
export interface Policy {
  policy_version: string;
  primary_metric: string;
  lower_is_better: boolean;
  min_improvement: number;
  max_regression: number;
}
export interface Run extends Evidence { evaluation_run_id: string }
export interface Promotion extends Run {
  promotion_decision_id: string;
  policy_version: string;
  eligible: boolean;
  reason: string;
}
export interface Pending extends Run {
  promotion_decision_id: string;
  policy_version: string;
  activation_request_id: string;
  target_environment: Environment;
  independent: boolean;
  primary_metric: string;
  metrics: (Metric & {delta: number})[];
}
export type Review =
  | { review_decision: 'rejected'; review_reason: string }
  | { review_decision: 'approved'; review_reason: string; registry_alias: string;
      previous_artifact_uri: string; previous_artifact_digest: string };
export interface Command {
  scope: ProposalScope;
  signal: AbortSignal;
  key: string;
}

const digest = (value: string) => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);
const text = (value: unknown) => typeof value === 'string' && !!value.trim();
const reference = (id: string, prefix: string) => typeof id === 'string' &&
  id.startsWith(prefix) && /^[A-Za-z0-9_-]{1,128}$/.test(id);
const environment = (target: string) => target === 'staging' || target === 'production';
const safeURI = (value: string) => /^(s3|https|gs|az|registry):\/\/[^\s@?#]+$/i.test(value);
const validEvidence = (e: Evidence) => text(e?.model_id) && (e.feature_set_id === null || text(e.feature_set_id)) &&
  digest(e.candidate_artifact_digest) && digest(e.dataset_fingerprint) && text(e.evaluator_version) &&
  Number.isSafeInteger(e.dataset_count) && e.dataset_count > 0 && Array.isArray(e.metrics) && e.metrics.length > 0 &&
  e.metrics.every(m => text(m?.metric) && Number.isFinite(m.baseline) && Number.isFinite(m.candidate)) &&
  new Set(e.metrics.map(m => m.metric)).size === e.metrics.length;

export class ReleaseError extends Error {}
function check(valid: boolean, message = 'تعذّر تأكيد التسجيل. أعد الطلب نفسه للتحقق من إيصال الخادم.') {
  if (!valid) throw new ReleaseError(message);
}

function options({scope, signal, key}: Command) {
  check(!signal.aborted && getAuthScope() === scope.authScope, 'تغيّرت الجلسة، أعد فتح اللوحة.');
  return { expectedAuthScope: scope.authScope, signal, headers: { 'Idempotency-Key': key } };
}
function proof(ctx: Command, data: Record<string, unknown>, actor: string) {
  check(!ctx.signal.aborted && ctx.scope.authScope === getAuthScope() &&
    data?.tenant_id === ctx.scope.tenant && data[actor] === ctx.scope.actor &&
    data.authoritative === true && data.persisted === true && data.accepted === true &&
    typeof data.replay === 'boolean');
}
function sameVersion(data: Record<string, unknown>, input: Evidence) {
  return data.model_id === input.model_id && data.feature_set_id === input.feature_set_id &&
    data.candidate_artifact_digest === input.candidate_artifact_digest;
}

export async function registerEvaluation(ctx: Command, input: Evaluation): Promise<Run> {
  const { metrics, holdout, ...evidence } = input;
  check(validEvidence(input) && safeURI(input.candidate_artifact_uri) && text(input.artifact_format) &&
    Number.isSafeInteger(holdout.tested_independent_fields) && holdout.tested_independent_fields >= 2 &&
    Number.isSafeInteger(holdout.tested_independent_seasons) && holdout.tested_independent_seasons >= 2 &&
    Date.parse(holdout.dataset_frozen_at) < Date.parse(holdout.evaluation_completed_at) &&
    Date.parse(holdout.evaluation_completed_at) <= Date.now(),
    'راجع البصمات والقياسات المستقلة ورابط النموذج. يجب أن يسبق تجميد البيانات انتهاء التقييم.');
  const {data} = await kongApi.post('/api/v1/learning/evaluation-runs', {
    ...evidence, idempotency_key: ctx.key, metadata: {holdout},
    baseline_metrics: Object.fromEntries(metrics.map(m => [m.metric, m.baseline])),
    candidate_metrics: Object.fromEntries(metrics.map(m => [m.metric, m.candidate])),
  }, options(ctx));
  proof(ctx, data, 'evaluated_by');
  check(sameVersion(data, input) && data.evaluation_state === 'evaluated' &&
    data.dataset_fingerprint === input.dataset_fingerprint && data.dataset_count === input.dataset_count &&
    data.evaluator_version === input.evaluator_version && reference(data.evaluation_run_id, 'eval_'));
  return {
    model_id: input.model_id, feature_set_id: input.feature_set_id, metrics,
    candidate_artifact_digest: input.candidate_artifact_digest, evaluator_version: input.evaluator_version,
    dataset_count: input.dataset_count, dataset_fingerprint: input.dataset_fingerprint,
    evaluation_run_id: data.evaluation_run_id,
  };
}

export async function decidePromotion(ctx: Command, run: Run, policy: Policy): Promise<Promotion> {
  check(run.metrics.some(m => m.metric === policy.primary_metric) && text(policy.policy_version) &&
    [policy.max_regression, policy.min_improvement].every(n => Number.isFinite(n) && n >= 0),
    'راجع المقياس الأساسي وحدود السياسة.');
  const {data} = await kongApi.post('/api/v1/learning/promotion-decisions', {
    ...policy, evaluation_run_id: run.evaluation_run_id, idempotency_key: ctx.key,
    guardrail_metrics: run.metrics.map(m => m.metric).filter(name => name !== policy.primary_metric),
    metadata: { expected_candidate_digest: run.candidate_artifact_digest },
  }, options(ctx));
  proof(ctx, data, 'decided_by');
  check(sameVersion(data, run) && data.evaluation_run_id === run.evaluation_run_id &&
    data.policy_version === policy.policy_version && reference(data.promotion_decision_id, 'promo_') &&
    ['promotion_eligible', 'promotion_rejected'].includes(data.decision_state));
  return {...run, promotion_decision_id: data.promotion_decision_id, policy_version: policy.policy_version,
    eligible: data.decision_state === 'promotion_eligible', reason: data.decision_reason };
}

export async function requestActivation(ctx: Command, promotion: Promotion, target: Environment): Promise<string> {
  check(promotion.eligible && environment(target), 'يلزم قرار ترقية مؤهّل وبيئة محددة.');
  const {data} = await kongApi.post('/api/v1/learning/activation-requests', {
    promotion_decision_id: promotion.promotion_decision_id, target_environment: target,
    metadata: { expected_candidate_digest: promotion.candidate_artifact_digest }, idempotency_key: ctx.key,
  }, options(ctx));
  proof(ctx, data, 'requested_by');
  check(sameVersion(data, promotion) && data.evaluation_run_id === promotion.evaluation_run_id &&
    data.promotion_decision_id === promotion.promotion_decision_id && data.target_environment === target &&
    data.requested_state === 'pending_activation_approval' && reference(data.activation_request_id, 'activate_'));
  return data.activation_request_id;
}

export const queueLimit = 50;
export async function pendingReleases(scope: ProposalScope, signal: AbortSignal): Promise<Pending[]> {
  const {data} = await kongApi.get('/api/v1/decisions/review-queue', {
    params: {workflow: 'activation', limit: queueLimit}, expectedAuthScope: scope.authScope, signal,
  });
  check(!signal.aborted && scope.authScope === getAuthScope() && data?.tenant_id === scope.tenant &&
    data.workflow === 'activation' && data.authoritative === true && data.read_only === true &&
    Array.isArray(data.items) && data.items.length <= queueLimit, 'تعذّر التحقق من قائمة الطلبات.');
  return data.items;
}

export function reviewable(item: Pending) {
  return validEvidence(item) && item.independent === true && environment(item.target_environment) &&
    reference(item.activation_request_id, 'activate_') && reference(item.evaluation_run_id, 'eval_') &&
    reference(item.promotion_decision_id, 'promo_') && text(item.policy_version) &&
    item.metrics.some(m => m.metric === item.primary_metric) && item.metrics.every(m => Number.isFinite(m.delta));
}

export async function reviewActivation(ctx: Command, item: Pending, review: Review): Promise<string> {
  check(reviewable(item) && text(review.review_reason) && (review.review_decision === 'rejected' ||
    (review.review_decision === 'approved' && text(review.registry_alias) && safeURI(review.previous_artifact_uri) &&
    digest(review.previous_artifact_digest) && review.previous_artifact_digest !== item.candidate_artifact_digest)),
    'يلزم مراجع مستقل وسبب موثّق، وعند الموافقة يلزم مرجع رجوع مختلف عن المرشّح.');
  const {data} = await kongApi.post(
    `/api/v1/learning/activation-requests/${encodeURIComponent(item.activation_request_id)}/review`,
    { ...review, idempotency_key: ctx.key, metadata: {
      expected_candidate_digest: item.candidate_artifact_digest, expected_target_environment: item.target_environment,
    } }, options(ctx),
  );
  proof(ctx, data, 'reviewed_by');
  check(data.activation_request_id === item.activation_request_id && data.review_decision === review.review_decision &&
    data.review_reason === review.review_reason && reference(data.activation_review_id, 'actreview_'));
  const cmd = data.activation_command;
  if (review.review_decision === 'approved') {
    check(cmd?.command_state === 'queued' && sameVersion(cmd, item) && cmd.target_environment === item.target_environment &&
      cmd.registry_alias === review.registry_alias && cmd.previous_artifact_digest === review.previous_artifact_digest &&
      cmd.previous_artifact_uri === review.previous_artifact_uri && reference(cmd.activation_command_id, 'actcmd_'));
  } else {
    check(cmd === null);
  }
  return data.activation_review_id;
}

export interface SavedRelease {
  run: Run;
  promotion?: Promotion;
  targets: Environment[];
}

// Recover after navigation or an uncertain response. The server scopes these
// rows to the authenticated evaluator; the browser never sends another actor.
export async function ownReleases(scope: ProposalScope, signal: AbortSignal): Promise<(SavedRelease | null)[]> {
  const {data} = await kongApi.get('/api/v1/decisions/review-queue', {
    params: {workflow: 'model_release', limit: queueLimit}, expectedAuthScope: scope.authScope, signal,
  });
  check(!signal.aborted && scope.authScope === getAuthScope() && data?.tenant_id === scope.tenant &&
    data.workflow === 'model_release' && data.authoritative === true && data.read_only === true &&
    Array.isArray(data.items) && data.items.length <= queueLimit, 'تعذّر التحقق من سجل التقييم.');
  return data.items.map((row: Run & {
    policy_version: string | null; promotion_decision_id: string | null; decision_state: string | null;
    decision_reason: string; requested_environments: Environment[];
  }) => {
    const targets = row?.requested_environments;
    // Legacy evaluations can predate mandatory holdout and numeric metrics.
    // Keep those rows inert, without hiding a separate valid report.
    if (!validEvidence(row) || !reference(row.evaluation_run_id, 'eval_') ||
        !Array.isArray(targets) || !targets.every(environment)) return null;
    if (row.decision_state === null) {
      return row.promotion_decision_id === null && targets.length === 0 ? {run: row, targets} : null;
    }
    const eligible = row.decision_state === 'promotion_eligible';
    if ((!eligible && (row.decision_state !== 'promotion_rejected' || targets.length > 0)) ||
        !row.promotion_decision_id || !reference(row.promotion_decision_id, 'promo_') ||
        !row.policy_version || !text(row.policy_version)) return null;
    return {run: row, targets, promotion: {
      ...row, eligible, reason: row.decision_reason,
      policy_version: row.policy_version, promotion_decision_id: row.promotion_decision_id,
    }};
  });
}
