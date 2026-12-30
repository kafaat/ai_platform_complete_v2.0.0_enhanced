import { kongApi } from './client';
import { getAuthScope } from '../../lib/authStorage';
import type { DecisionReviewCandidate } from '../../lib/approvalsConsole';

export interface DeliveryRecord {
  execution_request_id: string; dispatch_authorization_id: string; request_state: string;
  run_opening: number | null; delivery_attempt_id: string | null; receipt_id: string | null;
  target_type?: 'task' | 'equipment' | null;
  evidence_snapshot_id?: string | null;
  verified_outcome_id: string | null; verification_state: string | null;
  attributions: { learning_attribution_id: string; model_id: string }[];
}

export interface DispatchEvidence {
  policy_version: string; weather_snapshot_id: string; resource_snapshot_id: string; valid_until: string;
}

export interface PlanHistory {
  dispatch_evidence?: DispatchEvidence | null;
  task_target_id?: string | null;
  decision_id: string; candidate_lineage_id: string; decision_value_digest: string; review_id: string;
  execution_plan_id: string; operation_type: string; plan_state: string; plan_digest: string;
  planned_end: string | null; expired: boolean;
  authorization: {
    dispatch_authorization_id: string; execution_plan_id: string; authorized_at: string;
    requests?: DeliveryRecord[];
    state: string; policy_version: string; weather_snapshot_id: string; resource_snapshot_id: string;
  } | null;
}

export interface IrrigationWorkflowCandidate extends Omit<DecisionReviewCandidate, 'review_state'> {
  season_id?: string | null;
  review_state: 'pending_approval' | 'approved';
  plan_history?: PlanHistory | null;
  review?: ApprovedIrrigationReview | null;
  execution_plan?: { execution_plan_id: string; decision_id: string; review_id: string; candidate_lineage_id: string; decision_value_digest: string; plan_state: string; plan_digest: string } | null;
}

export interface ApprovedIrrigationReview {
  state: 'approved';
  previous_state: 'pending_approval';
  reviewed_by: string;
  reviewed_at: string;
  decision_id: string;
  review_id: string;
  candidate_lineage_id: string;
  decision_value_digest: string;
}

export const sha256 = (value: unknown): value is string => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);
export const nonempty = (value: unknown): value is string => typeof value === 'string' && value.trim().length > 0;

export async function loadIrrigationCandidates(fieldId: string, seasonId: string, scope?: string): Promise<IrrigationWorkflowCandidate[]> {
  if (scope && scope !== getAuthScope()) throw new Error('decision_scope_changed');
  const { data } = await kongApi.get('/api/v1/decisions/review-queue', { params: { field_id: fieldId, season_id: seasonId }, ...(scope ? { expectedAuthScope: scope } : {}) });
  if (scope && (scope !== getAuthScope() || data?.tenant_id !== JSON.parse(scope)[0])) throw new Error('decision_scope_changed');
  if (data?.authoritative !== true || data?.persisted !== true || !Array.isArray(data.items) || data.count !== data.items.length) {
    throw new Error('لم يؤكد الخادم قائمة قرارات موثوقة.');
  }
  return data.items.filter((item: IrrigationWorkflowCandidate) => item.decision_type === 'irrigation'
    && item.field_id === fieldId && (item.season_id ?? item.decision_value?.season_id) === seasonId && item.stage === 'candidate' && ['pending_approval', 'approved'].includes(item.review_state));
}

export function validatedReview(candidate: IrrigationWorkflowCandidate, data: ApprovedIrrigationReview | null | undefined): data is ApprovedIrrigationReview {
  return data?.state === 'approved' && data.previous_state === 'pending_approval' && data.decision_id === candidate.decision_id
    && data.candidate_lineage_id === candidate.candidate_lineage_id && data.decision_value_digest === candidate.decision_value_digest
    && sha256(data.decision_value_digest) && nonempty(data.review_id) && nonempty(data.reviewed_by) && nonempty(data.reviewed_at);
}
