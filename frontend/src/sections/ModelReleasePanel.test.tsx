import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { STORAGE_KEYS } from '../lib/authStorage';
import { kongApi } from '../services/api/client';
import LearningDashboardPage from './LearningDashboardPage';
import ApprovalsConsolePage from './ApprovalsConsolePage';

vi.mock('../hooks/useApi', () => ({
  useDecisionRecords: () => ({data:{decisions:[], count:0}}), useLearningSummary: () => ({data:null}),
  usePersistedEvidence: () => ({}), usePendingAgentApprovals: () => ({}), useDispatchDecisions: () => ({}),
  useDecideAgentApproval: () => ({}), useDecisionReviewQueue: () => ({}), useReviewDecisionCandidate: () => ({}),
}));

const evaluate = 'تقييم نموذج وطلب تفعيله';
const approvals = 'مراجعة طلبات تفعيل النماذج';
const candidate = 'a'.repeat(64);
const previous = 'b'.repeat(64);
const dataset = 'c'.repeat(64);
const actor = '17';
const proof = {tenant_id:'A', accepted:true, persisted:true, authoritative:true, replay:false};
const run = {
  ...proof, evaluated_by: actor, dataset_fingerprint: dataset, dataset_count: 24, evaluator_version: 'v2',
  model_id:'yield', feature_set_id:'crop', evaluation_run_id:'eval_1',
  evaluation_state:'evaluated', candidate_artifact_digest:candidate,
};
const promotion = {
  ...run, decided_by: actor, policy_version:'v1', decision_state:'promotion_eligible', promotion_decision_id:'promo_1',
};
const request = {
  ...promotion, requested_by:actor, requested_state:'pending_activation_approval', target_environment:'staging',
  activation_request_id:'activate_1',
};
const item = {
  ...request, independent:true, primary_metric:'accuracy',
  metrics:[{metric:'accuracy',baseline:0,candidate:0.75,delta:0.75}],
};
const queue = {tenant_id:'A', authoritative:true, workflow:'activation', read_only:true, items:[item]};
const receipt = {
  ...proof, reviewed_by:actor, activation_request_id:'activate_1', activation_review_id:'actreview_1',
  review_reason:'موثّق', review_decision:'approved', activation_command:{
    activation_command_id:'actcmd_1', model_id:'yield', feature_set_id:'crop', candidate_artifact_digest:candidate,
    target_environment:'staging', registry_alias:'yield-stage', previous_artifact_uri:'s3://model/previous',
    previous_artifact_digest:previous, command_state:'queued',
  },
};
const ok = (data: unknown) => ({data, status:200});

function login(role = 'manager', tenant = 'A') {
  const user = { id:17, email:'user@example.test', role, tenant_id:tenant };
  sessionStorage.setItem(STORAGE_KEYS.accessToken,'login');
  sessionStorage.setItem(STORAGE_KEYS.tenantId,tenant);
  sessionStorage.setItem(STORAGE_KEYS.user,JSON.stringify(user));
  useAuthStore.setState({user,tenantId:tenant,token:'login',isAuthenticated:true,isDemoMode:false});
}
beforeEach(() => login());
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});
function mount(review = false) {
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter>
    {review ? <ApprovalsConsolePage /> : <LearningDashboardPage />}
  </MemoryRouter></QueryClientProvider>);
}
function open(review = false) {
  mount(review);
  const name = review ? approvals : evaluate;
  const region = screen.getByRole('region',{name});
  const panel = within(region);
  fireEvent.click(panel.getByRole('button',{name}));
  const fill = (inputs: Record<string,string>) => {
    for (const [name,value] of Object.entries(inputs)) {
      fireEvent.change(region.querySelector('[name="'+name+'"]')!, {target:{value}});
    }
  };
  function submit() {
    fireEvent.click(panel.getByRole('checkbox'));
    const button = region.querySelector('button[type="submit"]')!;
    fireEvent.click(button);
    return button;
  }
  return {panel,fill,submit,region};
}
const report = {
  model:'yield',features:'crop',evaluator:'v2',count:'24',dataset,digest:candidate,uri:'s3://model/yield',format:'onnx',
  fields:'2',seasons:'2',freeze:'2024-01-01T06:00',completed:'2024-01-02T06:00',
  metric0:'accuracy',baseline0:'0',candidate0:'0.75',
};
const policy = {policy:'v1',direction:'higher',improvement:'0.1',regression:'0'};
const approve = {decision:'approved',reason:'موثّق',alias:'yield-stage',uri:'s3://model/previous',digest:previous};

it('records immutable evaluation, separately decides promotion, requests once, and never self-approves', async () => {
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce(ok(run))
    .mockResolvedValueOnce(ok(promotion)).mockResolvedValueOnce(ok(request));
  const {panel,fill,submit} = open();
  expect(post).not.toHaveBeenCalled();
  fill(report);
  fireEvent.click(panel.getByRole('checkbox'));
  fireEvent.click(panel.getByText('إضافة مقياس'));
  expect(panel.getByText('تسجيل التقييم')).toBeDisabled();
  fill({metric1:'rmse',baseline1:'1.4',candidate1:'0.8'});
  submit();
  await panel.findByText('تسجيل قرار الترقية');
  expect(post).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledWith('/api/v1/learning/evaluation-runs',expect.objectContaining({
    model_id:'yield', feature_set_id:'crop', dataset_fingerprint:dataset, dataset_count:24,
    baseline_metrics:{accuracy:0,rmse:1.4},candidate_metrics:{accuracy:0.75,rmse:0.8},
    metadata:{holdout:{tested_independent_fields:2,tested_independent_seasons:2,
      dataset_frozen_at:'2024-01-01T06:00Z',evaluation_completed_at:'2024-01-02T06:00Z'}},
  }),expect.objectContaining({expectedAuthScope:'["A","17"]'}));
  fill(policy);
  submit();
  await panel.findByText('إرسال طلب التفعيل');
  expect(post).toHaveBeenCalledTimes(2);
  expect(post.mock.calls[1][0]).toBe('/api/v1/learning/promotion-decisions');
  expect(post.mock.calls[1][1]).toMatchObject({
    evaluation_run_id:'eval_1',policy_version:'v1',primary_metric:'accuracy',guardrail_metrics:['rmse'],
    metadata:{expected_candidate_digest:candidate}, lower_is_better:false, max_regression:0,
  });
  fill({target:'staging'});
  const button = submit();
  fireEvent.click(button);
  expect(await panel.findByRole('status')).toHaveTextContent('activate_1');
  expect(post).toHaveBeenCalledTimes(3);
  expect(post.mock.calls[2][0]).toBe('/api/v1/learning/activation-requests');
  expect(post.mock.calls[2][1]).toMatchObject({promotion_decision_id:'promo_1',target_environment:'staging',
    metadata:{expected_candidate_digest:candidate}});
  expect(new Set(post.mock.calls.map(call => (call[1] as any).idempotency_key)).size).toBe(3);
});

it.each([{tenant_id:'B'}, {evaluated_by:'other'}, {dataset_fingerprint:previous},
  {candidate_artifact_digest:previous}, {persisted:false}, {evaluation_state:'failed'}])(
  'withholds promotion for unproven run %j', async patch => {
    const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce(ok({...run,...patch}));
    const {panel,fill,submit} = open();
    fill(report);
    submit();
    expect(await panel.findByRole('alert')).toBeVisible();
    expect(panel.queryByText('تسجيل قرار الترقية')).toBeNull();
    expect(post).toHaveBeenCalledTimes(1);
  });

it.each([{completed:'2024-01-01T05:00'}, {uri:'https://example.test/download?secret=PRIVATE'},
  {uri:'https://user:password@example.test/object'}])('refuses unsafe report %j', async patch => {
  const post = vi.spyOn(kongApi,'post');
  const {panel,fill,submit} = open();
  fill({...report,...patch});
  submit();
  expect(await panel.findByRole('alert')).toHaveTextContent(/راجع البصمات/);
  expect(post).not.toHaveBeenCalled();
});

it('honors a rejected promotion and preserves the command on a timeout', async () => {
  const post = vi.spyOn(kongApi,'post').mockRejectedValueOnce(new Error('PRIVATE'))
    .mockResolvedValueOnce(ok({...run,replay:true}))
    .mockResolvedValueOnce(ok({...promotion,decision_state:'promotion_rejected',decision_reason:'guardrail_regression'}));
  const {panel,fill,submit} = open();
  fill(report);
  submit();
  expect(await panel.findByRole('alert')).not.toHaveTextContent('PRIVATE');
  fireEvent.click(panel.getByText('تسجيل التقييم'));
  await panel.findByText('تسجيل قرار الترقية');
  expect(post.mock.calls[0][1]).toEqual(post.mock.calls[1][1]);
  fill(policy);
  submit();
  expect(await panel.findByRole('status')).toHaveTextContent(/رُفضت الترقية/);
  expect(panel.queryByText('إرسال طلب التفعيل')).toBeNull();
  expect(post).toHaveBeenCalledTimes(3);
});

it('cancels an in-flight evaluation across an A-B-A switch and clears entered evidence', async () => {
  let finish!: (data:any) => void;
  const post = vi.spyOn(kongApi,'post').mockImplementation(() => new Promise(resolve => {finish=resolve;}));
  const {fill,submit} = open();
  fill(report);
  submit();
  act(() => {login('manager','B');login();});
  expect(post.mock.calls[0][2]?.signal?.aborted).toBe(true);
  await act(async () => {finish(ok(run));});
  expect(screen.queryByText('تسجيل قرار الترقية')).toBeNull();
  fireEvent.click(screen.getByRole('button',{name:evaluate}));
  expect(screen.getByLabelText('معرّف النموذج')).toHaveValue('');
});

it.each(['manager','expert','viewer','platform_admin'])('blocks %s from the independent review', role => {
  login(role);
  const get = vi.spyOn(kongApi,'get');
  mount(true);
  expect(screen.queryByRole('region',{name:approvals})).toBeNull();
  expect(get).not.toHaveBeenCalled();
});

it('admin queue is lazy, bound to the active tenant and not reviewable by the requester', async () => {
  login('owner');
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok({...queue,tenant_id:'B'}))
    .mockResolvedValueOnce(ok({...queue,items:[{...item,independent:false},{...item,candidate_artifact_digest:''}]}));
  const post = vi.spyOn(kongApi,'post');
  const {panel} = open(true);
  expect(await panel.findByRole('alert')).toBeVisible();
  expect(panel.queryByText(/activate_1/)).toBeNull();
  fireEvent.click(panel.getByText('تحديث طلبات التفعيل'));
  expect(await panel.findByText(/مالك آخر\.$/)).toBeVisible();
  expect(panel.queryByRole('button',{name:/activate_1/})).toBeNull();
  expect(get).toHaveBeenCalledWith('/api/v1/decisions/review-queue',expect.objectContaining({
    params:{workflow:'activation',limit:50},expectedAuthScope:'["A","17"]',
  }));
  expect(post).not.toHaveBeenCalled();
});

it.each(['approved','rejected'])('records %s with independent, explicit review and no registry call', async decision => {
  login('owner');
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok(queue));
  const approved = decision === 'approved';
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce(ok(approved ? receipt :
    {...receipt,review_decision:'rejected',activation_command:null}));
  const {panel,fill,submit} = open(true);
  fireEvent.click(await panel.findByRole('button',{name:/activate_1/}));
  expect(panel.getByText('0')).toBeVisible();
  expect(panel.getByText(candidate)).toBeVisible();
  fill(approved ? approve : {decision,reason:'موثّق'});
  const button = submit();
  fireEvent.click(button);
  expect(await panel.findByRole('status')).toHaveTextContent(approved ? /أُدرج أمر/ : /دون إنشاء أمر/);
  expect(post).toHaveBeenCalledTimes(1);
  expect(post.mock.calls[0][0]).toBe('/api/v1/learning/activation-requests/activate_1/review');
  expect(post.mock.calls[0][1]).toMatchObject({review_decision:decision,review_reason:'موثّق',
    metadata:{expected_target_environment:'staging',expected_candidate_digest:candidate}});
  if (!approved) expect(post.mock.calls[0][1]).not.toHaveProperty('previous_artifact_digest');
});

it('requires distinct rollback artifact and refuses a queued command for another environment', async () => {
  login('owner');
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok(queue));
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce(ok({
    ...receipt,activation_command:{...receipt.activation_command,target_environment:'production'},
  }));
  const {panel,fill,submit} = open(true);
  fireEvent.click(await panel.findByRole('button',{name:/activate_1/}));
  fill({...approve,digest:candidate});
  submit();
  expect(await panel.findByRole('alert')).toHaveTextContent(/مرجع رجوع/);
  expect(post).not.toHaveBeenCalled();
  fill({digest:previous});
  submit();
  expect(await panel.findByRole('alert')).toHaveTextContent(/تعذّر تأكيد التسجيل/);
  expect(panel.queryByRole('status')).toBeNull();
});

it('resumes a registered evaluation in this session without re-running it', async () => {
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok({...queue,workflow:'model_release',
    items:[{...item,promotion_decision_id:null,decision_state:null,requested_environments:[]}]}));
  const post = vi.spyOn(kongApi,'post');
  const {panel} = open();
  expect(get).not.toHaveBeenCalled();
  fireEvent.click(panel.getByText('استئناف تقييم سابق'));
  fireEvent.click(await panel.findByText(/متابعة yield/));
  expect(panel.getByText('تسجيل قرار الترقية')).toBeDisabled();
  expect(get).toHaveBeenCalledWith('/api/v1/decisions/review-queue',expect.objectContaining({
    params:{workflow:'model_release',limit:50},expectedAuthScope:'["A","17"]',
  }));
  expect(post).not.toHaveBeenCalled();
});

it.each([['staging'],['staging','production']])('resume excludes previously requested targets %s %s', async (...targets) => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok({...queue,workflow:'model_release',
    items:[{...item,requested_environments:targets}]}));
  const post = vi.spyOn(kongApi,'post');
  const {panel} = open();
  fireEvent.click(panel.getByText('استئناف تقييم سابق'));
  fireEvent.click(await panel.findByText(/متابعة yield/));
  expect(panel.queryByRole('option',{name:'التأهيل'})).toBeNull();
  expect(!!panel.queryByRole('option',{name:'الإنتاج'})).toBe(targets.length === 1);
  expect(panel.getByText(/سبق تسجيل طلب/)).toBeVisible();
  expect(post).not.toHaveBeenCalled();
});

it('refuses to resume a different workflow or tenant evaluation', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok(queue));
  const {panel} = open();
  fireEvent.click(panel.getByText('استئناف تقييم سابق'));
  expect(await panel.findByRole('alert')).toBeVisible();
  expect(panel.queryByText(/متابعة yield/)).toBeNull();
});

it('leaves healthy releases resumable when another evaluation has incomplete evidence', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok({...queue,workflow:'model_release',items:[
    {...item,metrics:[],evaluation_run_id:'eval_missing',requested_environments:[]},
    {...item,requested_environments:[]},
  ]}));
  const {panel} = open();
  fireEvent.click(panel.getByText('استئناف تقييم سابق'));
  expect(await panel.findByText(/لنقص بياناته/)).toBeVisible();
  expect(panel.queryByText(/eval_missing/)).toBeNull();
  fireEvent.click(panel.getByText(/متابعة yield/));
  expect(panel.getByText('إرسال طلب التفعيل')).toBeDisabled();
});
