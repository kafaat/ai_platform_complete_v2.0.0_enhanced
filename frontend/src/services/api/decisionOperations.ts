import { getAuthScope } from '../../lib/authStorage';
import { commandId } from '../../lib/commandId';
import type { DispatchDecision } from '../../lib/decisionRuntime';
import { kongApi } from './client';

export type ReviewQueue = 'authorization' | 'execution';
export interface Operator { tenant: string; actor: string; authScope: string }
export interface ExecutionRow {
  decision_id: string;
  field_id: string;
  season_id: string | null;
  execution_plan_id: string;
  review_id: string;
  candidate_lineage_id: string;
  plan_digest: string;
  operation_type: string;
  policy_version: string;
  planned_start: string | null;
  planned_end: string | null;
  independent: boolean;
  zone_count?: number | null;
  resource_count?: number | null;
  observation?: { value: number; measurement: string; unit: string };
  dispatch_authorization_id: string | null;
  execution_request_id: string | null;
  target_type: 'equipment' | 'task' | null;
  receipt_status: 'accepted' | 'failed' | null;
  receipt_id: string | null;
  outcome_id: string | null;
  verification_state: 'verified_success' | 'verified_failure' | null;
  evidence_snapshot_id: string | null;
  success: boolean | null;
}
export type Operation =
  | { type: 'authorize'; weather: string; resources: string; reason: string }
  | { type: 'verify'; evidence: string; success: boolean; value: number; unit: string; measurement: string }
  | { type: 'attribute'; model: string; features: string };
export interface Receipt { reference: string; replay: boolean; message: string }

const nonEmpty = (s: unknown): s is string => typeof s === 'string' && !!s.trim();
const pathId = (s: unknown): s is string => typeof s === 'string' && /^[A-Za-z0-9_-]{1,200}$/.test(s);
export const snapshot = (s: string) => /^[A-Za-z0-9][A-Za-z0-9._:/=+-]{0,199}$/.test(s)
  && (!s.startsWith('veg_') || /^veg_[A-Za-z0-9_-]{8,64}$/.test(s));
const date = (s: unknown) => nonEmpty(s) && Number.isFinite(Date.parse(s));

function requireSession(operator: Operator, signal: AbortSignal) {
  if (signal.aborted || operator.authScope !== getAuthScope()
    || operator.authScope !== JSON.stringify([operator.tenant, operator.actor])) throw new Error('session changed');
}

function validRow(r: ExecutionRow, view: ReviewQueue) {
  if (!r || !pathId(r.execution_plan_id) || !nonEmpty(r.decision_id) || !nonEmpty(r.field_id)
    || (r.season_id !== null && !nonEmpty(r.season_id)) || !nonEmpty(r.operation_type)
    || !nonEmpty(r.review_id) || !nonEmpty(r.candidate_lineage_id) || !nonEmpty(r.policy_version)
    || typeof r.independent !== 'boolean' || !/^[a-f0-9]{64}$/.test(r.plan_digest)) return false;
  if (r.observation && (!Number.isFinite(r.observation.value) || !nonEmpty(r.observation.measurement)
    || !nonEmpty(r.observation.unit))) return false;
  if (view === 'authorization') return r.dispatch_authorization_id === null && r.execution_request_id === null
    && r.outcome_id === null && (r.planned_end === null || (date(r.planned_end) && Date.parse(r.planned_end) > Date.now()));
  if (!nonEmpty(r.dispatch_authorization_id) || !pathId(r.execution_request_id) || !nonEmpty(r.receipt_id)
    || !['task', 'equipment'].includes(r.target_type ?? '') || !['accepted', 'failed'].includes(r.receipt_status ?? '')) return false;
  if (r.outcome_id === null) return r.success === null && r.verification_state === null && r.evidence_snapshot_id === null;
  return pathId(r.outcome_id) && nonEmpty(r.evidence_snapshot_id)
    && ((r.verification_state === 'verified_failure' && r.success === false)
      || (r.verification_state === 'verified_success' && r.success === true && r.target_type === 'task' && r.receipt_status === 'accepted'));
}

export async function readExecutionReviews(operator: Operator, workflow: ReviewQueue, signal: AbortSignal) {
  requireSession(operator, signal);
  const { data, status } = await kongApi.get('/api/v1/decisions/review-queue', {
    params: { workflow, limit: 100 }, expectedAuthScope: operator.authScope, signal,
  });
  requireSession(operator, signal);
  if (status !== 200 || data?.tenant_id !== operator.tenant || data.workflow !== workflow
    || data.authoritative !== true || data.persisted !== true || data.read_only !== true
    || !Array.isArray(data.items) || data.count !== data.items.length || data.count > 100) throw new Error('queue mismatch');
  const items = (data.items as ExecutionRow[]).filter(row => validRow(row, workflow));
  return { items, incomplete: data.truncated === true || data.count === 100 || items.length !== data.count };
}

export async function recordExecutionReview(
  operator: Operator, row: ExecutionRow, op: Operation, signal: AbortSignal,
): Promise<Receipt> {
  requireSession(operator, signal);
  const { decision_id, field_id, season_id, execution_request_id, execution_plan_id, review_id, candidate_lineage_id } = row;
  const review_scope = { field_id, season_id, decision_id, execution_request_id };
  if (!validRow(row, op.type === 'authorize' ? 'authorization' : 'execution')
    || (op.type !== 'attribute' && !row.independent)) throw new Error('invalid selection');
  const idempotency_key = commandId();
  const config = { signal, expectedAuthScope: operator.authScope, headers: { 'Idempotency-Key': idempotency_key } };
  if (op.type === 'authorize') {
    if (!snapshot(op.weather) || !snapshot(op.resources) || !op.reason.trim()) throw new Error('missing evidence');
    const { data, status } = await kongApi.post(
      `/api/v1/execution-plans/${encodeURIComponent(execution_plan_id)}/authorize-dispatch`,
      { decision_id, review_id, candidate_lineage_id, expected_plan_state: 'planned', expected_plan_digest: row.plan_digest,
        policy_version: row.policy_version, weather_snapshot_id: op.weather, resource_snapshot_id: op.resources,
        authorization_reason: op.reason.trim(), idempotency_key }, config);
    requireSession(operator, signal);
    if (status !== 200 || data?.decision_id !== decision_id || data.execution_plan_id !== execution_plan_id
      || data.review_id !== review_id || data.candidate_lineage_id !== candidate_lineage_id || data.state !== 'authorized'
      || !pathId(data.dispatch_authorization_id) || typeof data.replay !== 'boolean' || !date(data.authorized_at)) throw new Error('authorization mismatch');
    return { reference: data.dispatch_authorization_id, replay: data.replay, message: 'سُجّل التفويض فقط. لم يُنشأ طلب تنفيذ.' };
  }
  if (!execution_request_id) throw new Error('terminal request missing');
  if (op.type === 'verify') {
    if (row.outcome_id || !snapshot(op.evidence) || !Number.isFinite(op.value) || !op.measurement.trim() || !op.unit.trim()
      || (op.success && (row.receipt_status !== 'accepted' || row.target_type !== 'task'))) throw new Error('invalid observation');
    const verification_state = op.success ? 'verified_success' : 'verified_failure';
    const { data, status } = await kongApi.post(
      `/api/v1/execution-requests/${encodeURIComponent(execution_request_id)}/verify-outcome`,
      { decision_id, execution_plan_id, dispatch_authorization_id: row.dispatch_authorization_id, receipt_id: row.receipt_id,
        verification_state, evidence_snapshot_id: op.evidence,
        actual: { review_scope, observed_value: op.value, measurement: op.measurement.trim(), unit: op.unit.trim() },
        idempotency_key }, config);
    requireSession(operator, signal);
    if (status !== 200 || data?.decision_id !== decision_id || data.execution_request_id !== execution_request_id
      || data.state !== verification_state || data.success !== op.success || data.evidence_snapshot_id !== op.evidence
      || !pathId(data.outcome_id) || typeof data.replay !== 'boolean' || !date(data.verified_at)) throw new Error('outcome mismatch');
    return { reference: data.outcome_id, replay: data.replay, message: 'وُثّقت النتيجة. حدّث القائمة لمراجعة إسنادها للتعلّم.' };
  }
  if (!row.outcome_id || !op.model.trim()) throw new Error('verified outcome required');
  const label = row.success ? 'success' : 'failure';
  const model_id = op.model.trim(), feature_set_id = op.features.trim() || null;
  const { data, status } = await kongApi.post(
    `/api/v1/outcomes/${encodeURIComponent(row.outcome_id)}/learning-attribution`,
    { model_id, feature_set_id, label, evidence_snapshot_id: row.evidence_snapshot_id,
      attribution_method: 'verified_outcome', weight: 1, metadata: { review_scope }, idempotency_key }, config);
  requireSession(operator, signal);
  if (status !== 200 || data?.outcome_id !== row.outcome_id || data.execution_request_id !== execution_request_id
    || data.decision_id !== decision_id || data.label !== label || data.model_id !== model_id || data.feature_set_id !== feature_set_id
    || data.learning_state !== 'attributed' || !pathId(data.learning_attribution_id) || typeof data.replay !== 'boolean'
    || !date(data.attributed_at)) throw new Error('attribution mismatch');
  return { reference: data.learning_attribution_id, replay: data.replay, message: 'سُجّل الإسناد. لم يتغيّر النموذج.' };
}

export async function claimHandoff(operator: Operator, row: DispatchDecision, signal: AbortSignal): Promise<Receipt> {
  requireSession(operator, signal);
  if (!row.field_id || !row.decision_id || row.state !== 'ready' || row.exec_status !== 'queued'
      || !(row.approvals_collected >= row.required_approvals)) throw new Error('not ready');
  const { data, status } = await kongApi.post('/api/v1/decision/dispatch/consume', null, {
    params: { decision_id: row.decision_id, field_id: row.field_id, limit: 1, channel: 'mobile_task' },
    expectedAuthScope: operator.authScope, signal,
  });
  requireSession(operator, signal);
  const notice = data?.notifications?.[0];
  if (status !== 200 || data?.consumed !== 1 || data.consumed_by !== operator.actor
    || data.channel !== 'mobile_task' || data.notifications?.length !== 1 || notice?.decision_id !== row.decision_id
    || notice.field_id !== row.field_id || notice.requires_human_action !== true || !nonEmpty(notice.body_ar)) throw new Error('handoff mismatch');
  return { reference: row.decision_id, replay: false, message: `استُلم الإشعار للمتابعة اليدوية. لم يُرسل أمر إلى جهاز. ${notice.body_ar}` };
}
