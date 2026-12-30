import { fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { expect, it, vi } from 'vitest';
import DecisionPlanHistory, { PlanRecord } from './DecisionPlanHistory';
import type { IrrigationWorkflowCandidate } from '../../services/api/decisionPlanHistory';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('../../services/api/client', () => ({ kongApi: api }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: () => '["t","u"]' }));
vi.mock('../../hooks/useAuth', () => ({
  useAuthSessionQueryIdentity: () => ['t', 'u', 'manager', 4],
  useAuthStore: Object.assign(() => 'token', { getState: () => ({
    token: 'token', tenantId: 't', isAuthenticated: true, user: { id: 'u', role: 'manager' },
  }) }),
}));
vi.mock('../../hooks/useSelectedField', () => ({ useSelectedField: () => ({ options: [
  { id: 'f', name: 'غرب' }, { id: 'g', name: 'شمال' },
] }) }));
vi.mock('../../hooks/useApi', () => ({ useSeasons: (field: string) => ({
  data: [{ season_id: 's', field_id: field, crops: ['ذرة'] }],
}) }));

const identity = { decision_id: 'd', candidate_lineage_id: 'l', decision_value_digest: 'a'.repeat(64), review_id: 'r' };
const grant = {
  dispatch_authorization_id: 'grant1', state: 'authorized', execution_plan_id: 'plan1',
  authorized_at: '2026-01-01T12:00:00Z', policy_version: 'version1', weather_snapshot_id: 'wx1', resource_snapshot_id: 'res1',
};
const plan = { ...identity, execution_plan_id: 'plan1', operation_type: 'irrigation', planned_end: null,
  plan_digest: 'b'.repeat(64), plan_state: 'planned', expired: false, authorization: grant };
const item: IrrigationWorkflowCandidate = {
  ...identity, field_id: 'f', season_id: 's', decision_type: 'irrigation', stage: 'candidate', review_state: 'approved',
  plan_history: plan, review: { ...identity, state: 'approved', previous_state: 'pending_approval',
    reviewed_by: 'r', reviewed_at: '2026-01-01T11:00:00Z' },
};

it('E01 restored status is server scoped, read only and discarded when switching fields', async () => {
  api.get.mockResolvedValue({ data: { tenant_id: 't', authoritative: true, persisted: true, items: [item], count: 1 } });
  render(<QueryClientProvider client={new QueryClient()}><DecisionPlanHistory /></QueryClientProvider>);
  const explanation = screen.getByText(/يحفظ قرار المراجعة فقط/);
  expect(explanation.textContent).toContain('تفويض الإرسال وطلب مهمة بشرية بخطوات منفصلة');
  expect(explanation.textContent).toContain('لا تُشغّل هذه الإجراءات أي معدّة');
  const click = () => fireEvent.click(screen.getByText('سجل خطط الري وتفويضات الإرسال'));
  const pick = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
  for (let i = 0; i < 2; i++) {
    click();
    pick('حقل الخطة', 'f');
    pick('موسم الخطة', 's');
    await screen.findByText(/grant1/);
    expect(screen.getByText(/version1/).textContent).toContain('res1');
    if (!i) click();
  }
  expect(api.get).toHaveBeenCalledTimes(2);
  expect(api.get).toHaveBeenCalledWith('/api/v1/decisions/review-queue', {
    params: { field_id: 'f', season_id: 's' }, expectedAuthScope: '["t","u"]',
  });
  pick('حقل الخطة', 'g');
  expect(screen.queryByText(/grant1/)).toBeNull();
  expect(api.post).not.toHaveBeenCalled();
});

it('E01 mismatched review, authorization and expired window are distinct', () => {
  const { rerender } = render(<PlanRecord candidate={{ ...item, plan_history: { ...plan, review_id: 'other' } }} />);
  expect(screen.getByText(/لا توجد خطة موثقة/)).toBeTruthy();
  rerender(<PlanRecord candidate={{ ...item, plan_history: { ...plan, expired: true, authorization: {
    ...grant, execution_plan_id: 'other',
  } } }} />);
  expect(screen.getByText(/انتهت نافذة/)).toBeTruthy();
  expect(screen.getByText(/تعذّر إثبات ارتباط/)).toBeTruthy();
  expect(screen.queryByText(/grant1/)).toBeNull();
});

it('E02 requires a matching receipt and verified outcome before displaying attribution', () => {
  const request = { execution_request_id: 'req', dispatch_authorization_id: 'grant1', request_state: 'accepted',
    delivery_attempt_id: 'attempt', receipt_id: null, run_opening: null, verified_outcome_id: 'out',
    verification_state: 'verified_success', attributions: [{ learning_attribution_id: 'attr', model_id: 'model' }] };
  const renderHistory = (receipt_id: string | null) => <PlanRecord candidate={{ ...item,
    plan_history: { ...plan, authorization: { ...grant, requests: [{ ...request, receipt_id }] } } }} />;
  const { rerender } = render(renderHistory(null));
  expect(screen.getByText(/قبول التسليم لا يثبت التنفيذ/)).toBeTruthy();
  expect(screen.queryByText(/إسناد التعلّم/)).toBeNull();
  rerender(renderHistory('receipt'));
  expect(screen.getByText(/إيصال مطابق receipt/)).toBeTruthy();
  expect(screen.getByText(/نتيجة متحقّقة out/)).toBeTruthy();
  expect(screen.getByText(/إسناد التعلّم attr/)).toBeTruthy();
  expect(screen.queryByRole('button')).toBeNull();
});

it('restores the authoritative grant and uncertainty notice together across the history refresh', async () => {
  const refs = { policy_version: 'version1', weather_snapshot_id: 'wx1', resource_snapshot_id: 'res1',
    valid_until: '2099-01-01T00:00:00Z' };
  function answer(authorization: typeof grant | null) {
    return { data: { tenant_id: 't', authoritative: true, persisted: true, count: 1,
      items: [{ ...item, plan_history: { ...plan, dispatch_evidence: refs, authorization } }] } };
  }
  api.get.mockResolvedValueOnce(answer(null)).mockResolvedValue(answer(grant));
  api.post.mockRejectedValueOnce(new Error('timeout'));
  render(<QueryClientProvider client={new QueryClient()}><DecisionPlanHistory /></QueryClientProvider>);
  fireEvent.click(screen.getByText('سجل خطط الري وتفويضات الإرسال'));
  fireEvent.change(screen.getByLabelText('حقل الخطة'), { target: { value: 'f' } });
  fireEvent.change(screen.getByLabelText('موسم الخطة'), { target: { value: 's' } });
  fireEvent.change(await screen.findByLabelText('سبب تفويض هذه الخطة'), { target: { value: 'تطابقت المراجع' } });
  fireEvent.click(screen.getByText('حفظ التفويض فقط'));
  await screen.findByText(/لم يتأكد رد الحفظ/);
  expect(screen.getByText(/grant1/)).toBeTruthy();
  expect(screen.queryByText('حفظ التفويض فقط')).toBeNull();
  expect(api.post).toHaveBeenCalledTimes(1);
});

it('keeps telling the requester that another person must verify, after the history was read again', async () => {
  const refs = { policy_version: 'version1', weather_snapshot_id: 'wx1', resource_snapshot_id: 'res1',
    valid_until: '2099-01-01T00:00:00Z' };
  const request = { execution_request_id: 'req', dispatch_authorization_id: 'grant1', request_state: 'accepted',
    target_type: 'task', delivery_attempt_id: 'attempt', receipt_id: 'receipt', run_opening: null,
    verified_outcome_id: null, verification_state: null, attributions: [] };
  const answer = { data: { tenant_id: 't', authoritative: true, persisted: true, count: 1,
    items: [{ ...item, plan_history: { ...plan, dispatch_evidence: refs, authorization: { ...grant, requests: [request] } } }] } };
  // As over a network, the second reading takes time: the form leaves the page meanwhile.
  let arrive = () => {};
  api.get.mockReset().mockResolvedValueOnce(answer)
    .mockImplementationOnce(() => new Promise(resolve => { arrive = () => resolve(answer); }));
  api.post.mockReset().mockRejectedValueOnce({ response: { status: 409,
    data: { detail: { detail: 'independent_verifier_required' } } } });
  render(<QueryClientProvider client={new QueryClient()}><DecisionPlanHistory /></QueryClientProvider>);
  fireEvent.click(screen.getByText('سجل خطط الري وتفويضات الإرسال'));
  fireEvent.change(screen.getByLabelText('حقل الخطة'), { target: { value: 'f' } });
  fireEvent.change(screen.getByLabelText('موسم الخطة'), { target: { value: 's' } });
  await screen.findByLabelText('نتيجة الرصد');
  for (const [name, value] of [['نتيجة الرصد', 'verified_success'], ['مرجع لقطة الدليل', 'obs'],
    ['القياس', 'water'], ['القيمة المرصودة', '1'], ['وحدة القياس', 'mm']]) {
    fireEvent.change(screen.getByLabelText(name), { target: { value } });
  }
  fireEvent.click(screen.getByText('تثبيت النتيجة الميدانية'));
  await screen.findByText('جارٍ استعادة السجلات…');
  expect(screen.queryByLabelText('نتيجة الرصد')).toBeNull();
  arrive();
  // The form is back, and the reason is still there.
  expect(await screen.findByLabelText('نتيجة الرصد')).toHaveValue('');
  expect(api.get).toHaveBeenCalledTimes(2);
  expect(screen.getByText(/أنت من طلب هذا التنفيذ/)).toBeVisible();
  expect(screen.queryByText(/لم يتأكد/)).toBeNull();
  fireEvent.change(screen.getByLabelText('موسم الخطة'), { target: { value: '' } });
  expect(screen.queryByText(/أنت من طلب هذا التنفيذ/)).toBeNull();
});
