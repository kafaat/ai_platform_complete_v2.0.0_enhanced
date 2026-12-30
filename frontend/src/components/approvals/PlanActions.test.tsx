import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { TaskPlanning, PlanActions } from './PlanActions';
import type { PlanHistory } from '../../services/api/decisionPlanHistory';

const api = vi.hoisted(() => ({ post: vi.fn(), reload: vi.fn(), role: 'manager' }));
vi.mock('../../services/api/client', () => ({ kongApi: api }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: () => '["t","u"]' }));
vi.mock('../../hooks/useAuth', () => ({
  useAuthStore: Object.assign(() => 'token', { getState: () => ({
    token: 'token', tenantId: 't', isAuthenticated: true, user: { id: 'u', role: api.role },
  }) }),
  useAuthSessionQueryIdentity: () => ['t','u',api.role,1],
}));

const plan: PlanHistory = {
  execution_plan_id: 'p', decision_id: 'd', review_id: 'r', candidate_lineage_id: 'l',
  operation_type: 'irrigation', plan_state: 'planned', planned_end: null, expired: false,
  decision_value_digest: 'd'.repeat(64), plan_digest: 'a'.repeat(64), authorization: null,
  dispatch_evidence: { policy_version: 'v1', weather_snapshot_id: 'wx', resource_snapshot_id: 'res',
    valid_until: '2099-01-01T00:00:00Z' },
};
beforeEach(() => { vi.clearAllMocks(); api.role = 'manager'; });
const show = (p: PlanHistory, reviewer = 'reviewer') =>
  render(<PlanActions field="f" plan={p} reviewer={reviewer} reload={api.reload} />);

it('E01 write binds the saved evidence and reloads on reply loss without executing', async () => {
  api.post.mockRejectedValueOnce(new Error('timeout'));
  show(plan);
  const submit = screen.getByText('حفظ التفويض فقط');
  const reason = screen.getByLabelText('سبب تفويض هذه الخطة');
  fireEvent.change(reason, { target: { value: '   ' } });
  expect(submit).toBeDisabled();
  expect(api.post).not.toHaveBeenCalled();
  fireEvent.change(reason, { target: { value: ' راجعت الطقس والموارد ' } });
  fireEvent.click(submit);
  await waitFor(() => expect(api.reload).toHaveBeenCalledTimes(1));
  expect(api.post).toHaveBeenCalledTimes(1);
  expect(api.post).toHaveBeenCalledWith('/api/v1/execution-plans/p/authorize-dispatch',
    expect.objectContaining({ authorization_reason: 'راجعت الطقس والموارد', expected_plan_digest: plan.plan_digest, policy_version: 'v1', weather_snapshot_id: 'wx' }),
    { expectedAuthScope: '["t","u"]' });
});

it.each(['same actor','viewer','expired'])('E01 write blocked for %s', kind => {
  if (kind === 'viewer') api.role = 'viewer';
  show({ ...plan, expired: kind === 'expired' }, kind === 'same actor' ? 'u' : 'r');
  expect(screen.queryByRole('button')).toBeNull();
});

const grant = { ...plan.dispatch_evidence!, dispatch_authorization_id: 'a', execution_plan_id: 'p',
  state: 'authorized', authorized_at: '2026-01-01T00:00:00Z', requests: [] };
const row = { execution_request_id: 'x', dispatch_authorization_id: 'a', request_state: 'accepted',
  run_opening: null, delivery_attempt_id: 'attempt', receipt_id: 'receipt', verified_outcome_id: null,
  verification_state: null, attributions: [] };

it('E02 task posts only a human request and reads the chain after a lost reply', async () => {
  api.post.mockRejectedValueOnce(new Error('response lost'));
  show({ ...plan, authorization: grant, task_target_id: 'provider' });
  fireEvent.click(screen.getByText(/طلب مهمة بشرية/));
  await waitFor(() => expect(api.reload).toHaveBeenCalledTimes(1));
  expect(api.post.mock.calls[0][1]).toMatchObject({ target_type: 'task', target_id: 'provider',
    command_payload: { field_id: 'f' }, idempotency_key: 'human:a' });
  expect(api.post).toHaveBeenCalledTimes(1);
});

it('E02 task cannot verify an unbound receipt or requeue', () => {
  show({ ...plan, authorization: { ...grant, requests: [{ ...row, dispatch_authorization_id: 'b' }] },
    task_target_id: 'provider' });
  expect(screen.queryByRole('button')).toBeNull();
});

it('E02 task failed delivery accepts only an observed failure', async () => {
  show({ ...plan, authorization: { ...grant, requests: [{ ...row, request_state: 'failed' }] } });
  expect(screen.queryByText('نجاح متحقّق')).toBeNull();
  for (const [name, value] of [['نتيجة الرصد','verified_failure'],['مرجع لقطة الدليل','obs'],
    ['القياس','water'],['القيمة المرصودة','0'],['وحدة القياس','mm']]) {
    fireEvent.change(screen.getByLabelText(name), { target: { value } });
  }
  fireEvent.click(screen.getByText('تثبيت النتيجة الميدانية'));
  await waitFor(() => expect(api.reload).toHaveBeenCalledTimes(1));
  expect(api.post.mock.calls[0][1]).toMatchObject({ receipt_id: 'receipt', verification_state: 'verified_failure',
    evidence_snapshot_id: 'obs', actual: { measurement: 'water', observed_value: 0, unit: 'mm' } });
});

it.each([
  ['independent_verifier_required', false, expect.stringContaining('أنت من طلب هذا التنفيذ')],
  ['receipt_mismatch', true, undefined],
] as const)('E02 hands the page why the save was refused (%s)', async (reason, uncertain, refused) => {
  api.post.mockRejectedValueOnce({ response: { status: 409, data: { detail: { detail: reason } } } });
  show({ ...plan, authorization: { ...grant, requests: [{ ...row, target_type: 'task' }] } });
  for (const [name, value] of [['نتيجة الرصد','verified_success'],['مرجع لقطة الدليل','obs'],
    ['القياس','water'],['القيمة المرصودة','1'],['وحدة القياس','mm']]) {
    fireEvent.change(screen.getByLabelText(name), { target: { value } });
  }
  fireEvent.click(screen.getByText('تثبيت النتيجة الميدانية'));
  await waitFor(() => expect(api.reload).toHaveBeenCalledWith(uncertain, refused));
  expect(Boolean(screen.queryByText(/لم يتأكد الحفظ/))).toBe(uncertain);
});

it.each(['task', 'equipment', null] as const)('E02 only an accepted task permits success (%s)', target => {
  show({ ...plan, authorization: { ...grant, requests: [{ ...row, target_type: target }] } });
  expect(Boolean(screen.queryByText('نجاح متحقّق'))).toBe(target === 'task');
  expect(api.post).not.toHaveBeenCalled();
});

it.each([true, false])('E04 attribution derives label from saved proof and guards duplicates %s', async duplicate => {
  const record = { ...row, verified_outcome_id: 'result', verification_state: 'verified_failure',
    evidence_snapshot_id: 'snapshot', attributions: duplicate ? [{ model_id: 'M', learning_attribution_id: 'id' }] : [] };
  show({ ...plan, authorization: { ...grant, requests: [record] } });
  fireEvent.change(screen.getByLabelText('مرجع نموذج التعلّم'), { target: { value: 'M' } });
  fireEvent.click(screen.getByText('إسناد النتيجة دون تدريب'));
  await waitFor(() => expect(api.reload).toHaveBeenCalledTimes(1));
  if (duplicate) expect(api.post).not.toHaveBeenCalled();
  else expect(api.post.mock.calls[0][1]).toMatchObject({ label: 'failure', evidence_snapshot_id: 'snapshot',
    idempotency_key: 'attribute:result:M' });
});

it.each(['current', 'season', 'expired', 'unbound'])('E01 issued proof %s', async state => {
  render(<TaskPlanning reload={api.reload} candidate={{
    decision_id: 'd', field_id: 'f', decision_type: 'irrigation', stage: 'candidate',
    candidate_lineage_id: 'l', decision_value_digest: plan.decision_value_digest,
    season_id: 's', review_state: 'approved', plan_history: null,
    review: { reviewed_by: 'specialist', reviewed_at: '2026-01-01', state: 'approved',
      previous_state: 'pending_approval', decision_id: 'd', review_id: 'r', candidate_lineage_id: 'l',
      decision_value_digest: state === 'unbound' ? 'c'.repeat(64) : plan.decision_value_digest },
    decision_value: {
      task_source: {target_id: 'provider', season_id: state === 'season' ? 'other' : 's'},
      dispatch_evidence: {...plan.dispatch_evidence, resource_snapshot_id: 'c'.repeat(64),
        valid_until: state === 'expired' ? '2000-01-01' : '2099-01-01T00:00:00Z'},
    },
  }} />);
  if (state !== 'current') {
    expect(screen.queryByRole('button')).toBeNull();
    return;
  }
  fireEvent.click(screen.getByRole('button'));
  await waitFor(() => expect(api.reload).toHaveBeenCalledWith(false));
  expect(api.post).toHaveBeenCalledTimes(1);
  expect(api.post).toHaveBeenCalledWith('/api/v1/decisions/d/execution-plan', expect.objectContaining({
    review_id: 'r', planned_end: '2099-01-01T00:00:00Z',
    required_resources: [{target_type: 'task', target_id: 'provider'}],
  }), expect.anything());
});
