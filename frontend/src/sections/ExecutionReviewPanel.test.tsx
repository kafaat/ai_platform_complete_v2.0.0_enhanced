import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { STORAGE_KEYS } from '../lib/authStorage';
import { kongApi } from '../services/api/client';
import ApprovalsConsolePage from './ApprovalsConsolePage';
import ExecutionFeedbackPage from './ExecutionFeedbackPage';
import DecisionRuntimePage from './DecisionRuntimePage';

const queue = vi.hoisted(() => ({
  data: { selective_handoff: true, count: 1, queued: [{
    decision_id: 'd1', field_id: 'f1', state: 'ready', action_type: 'inspection', exec_status: 'queued',
    approvals_collected: 1, required_approvals: 1, reason_ar: 'متابعة', risk_level: 'LOW', command: 'private-value',
  }] }, isSuccess: true, refetch: vi.fn(),
}));
vi.mock('../hooks/useApi', () => ({
  useDispatchQueue: () => queue, useDispatchDecisions: () => ({refetch:vi.fn()}),
  usePendingAgentApprovals: () => ({}), useDecideAgentApproval: () => ({}), useDecisionReviewQueue: () => ({}),
  useReviewDecisionCandidate: () => ({}), useExecutionFeedback: () => ({}),
  useDecisionLedger: () => ({}), useDecisionPolicies: () => ({}), useMeasureOutcome: () => ({}), useEvaluateDispatch: () => ({}),
}));
vi.mock('../components/decision/DecisionInsightPanel', () => ({default: () => null}));
vi.mock('../components/decision/DecisionDeepPanel', () => ({default: () => null}));
vi.mock('../components/decision/RecommendationsLifecyclePanel', () => ({default: () => null}));

const plan = {
  decision_id: 'd1', field_id: 'f1', season_id: 's1', independent: true,
  policy_version: 'policy1', review_id: 'r1', execution_plan_id: 'p1', plan_digest: 'c'.repeat(64),
  candidate_lineage_id: 'line1', operation_type: 'inspection', planned_start: null, planned_end: null,
  dispatch_authorization_id: null, execution_request_id: null, target_type: null, receipt_status: null,
  receipt_id: null, outcome_id: null, verification_state: null, evidence_snapshot_id: null, success: null,
};
const request = {...plan, dispatch_authorization_id:'a1', execution_request_id:'req1', target_type:'task',
  receipt_status:'accepted', receipt_id:'receipt1'};
const outcome = {...request, outcome_id:'out1', verification_state:'verified_failure', evidence_snapshot_id:'ev1', success:false};
const at = '2026-12-30T00:00:00Z';
const authTitle = 'تفويض خطط التنفيذ المعتمدة', reviewTitle = 'التحقق المستقل وإسناد النتائج';
const ok = (data: unknown) => ({status:200, data});
const list = (item: unknown, workflow = 'authorization') => ok({
  workflow, tenant_id:'A', read_only:true, authoritative:true, persisted:true, items:[item], count:1,
});

function login(role = 'manager', tenant = 'A') {
  const user = { id:17, email:'user@example.test', role, tenant_id:tenant };
  sessionStorage.setItem(STORAGE_KEYS.accessToken,'sample');
  sessionStorage.setItem(STORAGE_KEYS.tenantId,tenant);
  sessionStorage.setItem(STORAGE_KEYS.user,JSON.stringify(user));
  useAuthStore.setState({user,tenantId:tenant,token:'sample',isAuthenticated:true,isDemoMode:false});
}
beforeEach(() => login());
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
  queue.data.selective_handoff = true;
});

function mount(authorization = true) {
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter>
    {authorization ? <ApprovalsConsolePage /> : <ExecutionFeedbackPage />}
  </MemoryRouter></QueryClientProvider>);
  const title = authorization ? authTitle : reviewTitle;
  const panel = within(screen.getByRole('region', {name:title}));
  fireEvent.click(panel.getByRole('button', {name:title}));
  return panel;
}

const fill = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), {target:{value}});
async function authorize() {
  const panel = mount();
  fireEvent.click(await panel.findByRole('button', {name:/مراجعة p1/}));
  fill('مرجع لقطة الطقس','wx1');
  fill('مرجع لقطة الموارد','resources1');
  expect(panel.getByRole('checkbox')).toBeDisabled();
  fill('سبب التفويض','تمت المراجعة');
  fireEvent.click(panel.getByRole('checkbox'));
  const submit = panel.getByRole('button',{name:'تسجيل تفويض الإرسال'});
  fireEvent.click(submit);
  fireEvent.click(submit);
  return panel;
}

it('U01 the old read-only queue cannot invoke bulk consumption', () => {
  queue.data.selective_handoff = false;
  const post = vi.spyOn(kongApi, 'post');
  render(<DecisionRuntimePage />);
  expect(screen.queryByText('متابعة إشعار يدوي واحد')).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

it('U01 selects a single inspected notification and refreshes after explicit acceptance', async () => {
  const post = vi.spyOn(kongApi, 'post').mockResolvedValueOnce(ok({
    consumed:1, channel:'mobile_task', consumed_by:'17',
    notifications:[{decision_id:'d1', field_id:'f1', requires_human_action:true, body_ar:'موعد الزيارة'}],
  }));
  render(<DecisionRuntimePage />);
  const select = screen.getByRole('combobox', {name:/متابعة إشعار يدوي واحد/});
  expect(select.innerHTML).not.toContain('private-value');
  fireEvent.change(select, {target:{value:(select as HTMLSelectElement).options[1].value}});
  expect(post).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button',{name:'تأكيد استلام هذا الإشعار'}));
  expect(await screen.findByText(/استُلم الإشعار/)).toBeVisible();
  expect(post).toHaveBeenCalledWith('/api/v1/decision/dispatch/consume', null, expect.objectContaining({
    params:{limit:1, field_id:'f1', decision_id:'d1', channel:'mobile_task'}, expectedAuthScope:'["A","17"]',
  }));
  expect(queue.refetch).toHaveBeenCalledTimes(1);
});

it('U02 authorizes only the reviewed version without execution or double submission', async () => {
  const get = vi.spyOn(kongApi, 'get').mockResolvedValueOnce(list(plan));
  const post = vi.spyOn(kongApi, 'post').mockResolvedValueOnce(ok({
    ...plan, state:'authorized', dispatch_authorization_id:'a1', authorized_at:at, replay:false,
  }));
  const ui = await authorize();
  expect(await ui.findByText(/سُجّل التفويض فقط/)).toBeVisible();
  expect(get).toHaveBeenCalledWith('/api/v1/decisions/review-queue', expect.objectContaining({params:{workflow:'authorization',limit:100}}));
  expect(post).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledWith('/api/v1/execution-plans/p1/authorize-dispatch', expect.objectContaining({
    expected_plan_digest:plan.plan_digest, candidate_lineage_id:'line1', weather_snapshot_id:'wx1',
    resource_snapshot_id:'resources1', authorization_reason:'تمت المراجعة', policy_version:'policy1',
  }),expect.objectContaining({expectedAuthScope:'["A","17"]'}));
});

it.each([
  {...plan, planned_end:'2000-01-01T00:00:00Z'}, {...plan, plan_digest:'bad'},
  {...plan, dispatch_authorization_id:'a1'}, {...plan, execution_plan_id:'../nested'},
])('U02 omits stale, malformed or already authorized plans %#', async item => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(list(item));
  const ui = mount();
  expect(await ui.findByText(/لا سجلات مؤهلة/)).toBeVisible();
  expect(ui.queryByRole('checkbox')).toBeNull();
});

it('a late authorization reply cannot transfer between tenants', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(list(plan));
  const post = vi.spyOn(kongApi, 'post').mockImplementation(() => new Promise(() => {}));
  await authorize();
  act(() => login('manager','B'));
  expect(post.mock.calls[0][2]?.signal?.aborted).toBe(true);
  expect(screen.queryByText('p1')).toBeNull();
});

it('an unbound receipt never confirms a save or retries automatically', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(list(plan));
  const post = vi.spyOn(kongApi, 'post').mockResolvedValueOnce(ok({
    ...plan, state:'authorized', decision_id:'foreign', dispatch_authorization_id:'a1', authorized_at:at, replay:false,
  }));
  const ui = await authorize();
  expect(await ui.findByRole('alert')).toHaveTextContent('تعذّر تأكيد الحفظ');
  expect(post).toHaveBeenCalledTimes(1);
});

it.each([plan,request])('U02/U03 require an independent actor %#', async item => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(list({...item, independent:false}, item===plan?'authorization':'execution'));
  const ui = mount(item===plan);
  fireEvent.click(await ui.findByRole('button', {name:/مراجعة /}));
  expect(ui.getByRole('note')).toHaveTextContent(item === plan
    ? /^أنت من اعتمد هذا القرار.*اطلب من مالك أو مدير آخر/ : /^أنت من طلب هذا التنفيذ.*اطلب من مالك أو مدير آخر/);
  expect(ui.queryByRole('checkbox')).toBeNull();
});

const refused = (status: number, detail: unknown) => Object.assign(new Error('refused'), {response:{status, data:{detail}}});
it.each([
  [409, {detail:'independent_verifier_required'}, /أنت من طلب هذا التنفيذ/],
  [409, 'independent_verifier_required', /أنت من طلب هذا التنفيذ/],
  [409, {detail:'execution_outcome_already_exists'}, /حدّث القائمة وراجع السجل/],
  [409, {detail:'constructor'}, /حدّث القائمة وراجع السجل/],
  [409, null, /حدّث القائمة وراجع السجل/],
])('tells the requester why their own result is refused, and no one else %#', async (status, detail, text) => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(list(request,'execution'));
  vi.spyOn(kongApi,'post').mockRejectedValueOnce(refused(status, detail));
  const ui = mount(false);
  fireEvent.click(await ui.findByRole('button', {name:/مراجعة req1/}));
  fill('حكم التحقق','failure');
  fill('مرجع الدليل المستقل','ev1');
  fill('اسم القياس الفعلي','ماء');
  fill('وحدة القياس','mm');
  fill('القيمة المرصودة','0');
  fireEvent.click(ui.getByRole('checkbox'));
  fireEvent.click(ui.getByRole('button',{name:'توثيق النتيجة'}));
  expect(await ui.findByRole('alert')).toHaveTextContent(text);
});

it.each([
  [403, {detail:'separation_of_duties_violation'}, /أنت من اعتمد هذا القرار/],
  [403, 'missing permission', /الصلاحية غير متاحة/],
])('tells the approver why they cannot authorize it %#', async (status, detail, text) => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(list(plan));
  vi.spyOn(kongApi,'post').mockRejectedValueOnce(refused(status, detail));
  const ui = await authorize();
  expect(await ui.findByRole('alert')).toHaveTextContent(text);
});

it.each([{...request, target_type:'equipment'}, {...request, receipt_status:'failed'}])('U03 never offers broker or failed receipt as success %#', async item => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(list(item,'execution'));
  const ui = mount(false);
  fireEvent.click(await ui.findByRole('button', {name:/مراجعة req1/}));
  expect(ui.queryByRole('option',{name:'نجاح موثّق'})).toBeNull();
});

it('U03 records an independently observed zero and waits for a separate human attribution', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(list(request,'execution'));
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce(ok({
    ...outcome, state:'verified_failure', verified_at:at, replay:false,
  }));
  const ui = mount(false);
  fireEvent.click(await ui.findByRole('button', {name:/مراجعة req1/}));
  fill('حكم التحقق','failure');
  fill('مرجع الدليل المستقل','ev1');
  fill('اسم القياس الفعلي','ماء');
  fill('وحدة القياس','mm');
  expect(ui.getByRole('checkbox')).toBeDisabled();
  fill('القيمة المرصودة','0');
  fireEvent.click(ui.getByRole('checkbox'));
  fireEvent.click(ui.getByRole('button',{name:'توثيق النتيجة'}));
  expect(await ui.findByText(/وُثّقت النتيجة/)).toBeVisible();
  expect(post).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledWith('/api/v1/execution-requests/req1/verify-outcome', expect.objectContaining({
    verification_state:'verified_failure', evidence_snapshot_id:'ev1', receipt_id:'receipt1',
    actual:{measurement:'ماء', unit:'mm', observed_value:0, review_scope:{field_id:'f1',season_id:'s1',decision_id:'d1',execution_request_id:'req1'}},
  }), expect.anything());
});

it('U10 attributes the verified label and its original scope only', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(list({
    ...outcome, observation:{value:0,measurement:'water',unit:'mm'},
  },'execution'));
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce(ok({
    ...outcome, model_id:'model', feature_set_id:null, label:'failure', learning_state:'attributed',
    learning_attribution_id:'lat1', attributed_at:at, replay:false,
  }));
  const ui = mount(false);
  fireEvent.click(await ui.findByRole('button', {name:/مراجعة الإسناد/}));
  expect(ui.getByText('0 mm')).toBeVisible();
  fill('معرّف النموذج','model');
  fireEvent.click(ui.getByRole('checkbox'));
  fireEvent.click(ui.getByRole('button',{name:'إسناد النتيجة للتعلّم'}));
  expect(await ui.findByText(/لم يتغيّر النموذج/)).toBeVisible();
  expect(post).toHaveBeenCalledWith('/api/v1/outcomes/out1/learning-attribution', expect.objectContaining({
    label:'failure', model_id:'model', evidence_snapshot_id:'ev1', metadata:{
      review_scope:{field_id:'f1',season_id:'s1',decision_id:'d1',execution_request_id:'req1'},
    },
  }), expect.anything());
});

it.each(['farmer','agronomist','viewer'])('hides the operator workflows for %s', role => {
  login(role);
  const get = vi.spyOn(kongApi, 'get');
  render(<><DecisionRuntimePage /><ExecutionFeedbackPage /></>);
  expect(screen.queryByRole('region',{name:reviewTitle})).toBeNull();
  expect(screen.queryByText('متابعة إشعار يدوي واحد')).toBeNull();
  expect(get).not.toHaveBeenCalled();
});
