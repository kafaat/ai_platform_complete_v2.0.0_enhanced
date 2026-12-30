import { kongApi } from './client';
import { assertInspectionSession, type InspectionScope } from '../../lib/inspectionSession';

type Metrics = Record<string, number>;
export interface Release {
  owner_reference: string; target_environment: 'staging' | 'production'; registry_alias: string;
  previous_artifact_uri: string; previous_artifact_digest: string; feature_set_id: string | null;
  holdout: { tested_independent_fields: number; tested_independent_seasons: number;
    dataset_frozen_at: string; evaluation_completed_at: string };
  evaluation: { dataset_fingerprint: string; dataset_count: number; evaluator_version: string;
    baseline_metrics: Metrics; candidate_metrics: Metrics; candidate_artifact_digest: string;
    candidate_artifact_uri: string; artifact_format: string };
  policy: { policy_version: string; primary_metric: string; lower_is_better: boolean;
    min_improvement: number; max_regression: number; guardrail_metrics: string[] };
}
export interface ModelRecord {
  evaluation_run_id: string; dataset_fingerprint: string; candidate_artifact_digest: string;
  baseline_metrics: Metrics; candidate_metrics: Metrics; evaluator_version: string;
  promotion_decision_id: string | null; decision_state: string | null; policy_version: string | null;
  activation_request_id: string | null; requested_by: string | null; target_environment: string | null;
  activation_review_id: string | null; review_decision: string | null; activation_command_id: string | null;
  activation_receipt_id: string | null; activation_state: string | null; rollback_command_id: string | null;
  rollback_receipt_id: string | null; rollback_state: string | null;
}
export interface Dataset {
  model_id: string; feature_set_id: string | null; dataset_fingerprint: string | null; count: number;
  owner_release?: Release | null; model_history?: ModelRecord[];
  items: { outcome_id: string; evidence_snapshot_id: string; learning_attribution_id: string }[];
}

export async function readModelEvidence(ctx: InspectionScope, model: string, features: string | null): Promise<Dataset> {
  assertInspectionSession(ctx);
  const { data } = await kongApi.get('/api/v1/learning/calibration-dataset', {
    params: { model_id: model, feature_set_id: features, limit: 2000 }, expectedAuthScope: ctx.authScope,
  });
  assertInspectionSession(ctx);
  if (data?.tenant_id !== ctx.scope || !data.authoritative || !data.persisted || data.read_only !== true ||
      data.model_id !== model || data.feature_set_id !== features || !Array.isArray(data.items) ||
      data.count !== data.items.length || (data.model_history != null && !Array.isArray(data.model_history))) {
    throw new Error('unconfirmed_dataset');
  }
  return data;
}

export function matchingRelease(data: Dataset) {
  const r = data.owner_release;
  if (!r || !r.evaluation || !r.policy || !r.owner_reference || !r.holdout || !data.count ||
      r.feature_set_id !== data.feature_set_id || r.evaluation.dataset_count !== data.count ||
      !Array.isArray(data.model_history) || !data.dataset_fingerprint ||
      !/^[a-f0-9]{64}$/.test(r.evaluation.candidate_artifact_digest) ||
      !/^[a-f0-9]{64}$/.test(data.dataset_fingerprint) ||
      r.evaluation.dataset_fingerprint !== data.dataset_fingerprint) return null;
  return r;
}

export async function registerEvaluation(ctx: InspectionScope, data: Dataset, r: Release) {
  assertInspectionSession(ctx);
  if (matchingRelease(data) !== r) throw new Error('dataset_changed');
  await kongApi.post('/api/v1/learning/evaluation-runs', {
    ...r.evaluation, model_id: data.model_id, feature_set_id: data.feature_set_id,
    metadata: { holdout: r.holdout, owner_reference: r.owner_reference },
    idempotency_key: JSON.stringify(['evaluate', data.model_id, data.feature_set_id, data.dataset_fingerprint,
      r.evaluation.candidate_artifact_digest]),
  }, { expectedAuthScope: ctx.authScope });
}

export async function decidePromotion(ctx: InspectionScope, row: ModelRecord, r: Release) {
  assertInspectionSession(ctx);
  await kongApi.post('/api/v1/learning/promotion-decisions', {
    ...r.policy, evaluation_run_id: row.evaluation_run_id,
    metadata: { expected_candidate_digest: r.evaluation.candidate_artifact_digest },
    idempotency_key: JSON.stringify(['promote', row.evaluation_run_id, r.policy.policy_version]),
  }, { expectedAuthScope: ctx.authScope });
}

export async function submitActivation(ctx: InspectionScope, row: ModelRecord, r: Release) {
  assertInspectionSession(ctx);
  if (row.decision_state !== 'promotion_eligible' || row.policy_version !== r.policy.policy_version ||
      !row.promotion_decision_id) throw new Error('promotion_unconfirmed');
  await kongApi.post('/api/v1/learning/activation-requests', {
    promotion_decision_id: row.promotion_decision_id, target_environment: r.target_environment,
    metadata: { expected_candidate_digest: r.evaluation.candidate_artifact_digest },
    idempotency_key: JSON.stringify(['activate', row.promotion_decision_id, r.target_environment]),
  }, { expectedAuthScope: ctx.authScope });
}

export async function reviewActivation(ctx: InspectionScope, row: ModelRecord, r: Release,
  decision: 'approved' | 'rejected', reason: string) {
  assertInspectionSession(ctx);
  if (!reason.trim() || ctx.session[2] !== 'owner' || !row.activation_request_id || row.activation_review_id ||
      !row.requested_by || row.requested_by === String(ctx.session[1]) || row.target_environment !== r.target_environment) {
    throw new Error('independent_review_required');
  }
  await kongApi.post(`/api/v1/learning/activation-requests/${encodeURIComponent(row.activation_request_id)}/review`, {
    review_decision: decision, review_reason: reason.trim(),
    metadata: { expected_candidate_digest: r.evaluation.candidate_artifact_digest, expected_target_environment: r.target_environment },
    ...(decision === 'approved' ? { registry_alias: r.registry_alias, previous_artifact_uri: r.previous_artifact_uri,
      previous_artifact_digest: r.previous_artifact_digest } : {}),
    idempotency_key: JSON.stringify(['activation-review', row.activation_request_id]),
  }, { expectedAuthScope: ctx.authScope });
}
