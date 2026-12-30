import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { STORAGE_KEYS } from '../lib/authStorage';
import { kongApi } from '../services/api/client';
import { readGovernedProposals, recordProposalReview, type ProposalSummary } from '../services/api/governedLearning';
import ApprovalsConsolePage from './ApprovalsConsolePage';
import LearningDashboardPage from './LearningDashboardPage';

vi.mock('../hooks/useApi', () => ({
  useDecisionRecords: () => ({ data: {decisions:[], count:0} }),
  useLearningSummary: () => ({ data: null }),
  usePersistedEvidence: () => ({}),
  usePendingAgentApprovals: () => ({}),
  useDispatchDecisions: () => ({}),
  useDecideAgentApproval: () => ({}),
  useDecisionReviewQueue: () => ({}),
  useReviewDecisionCandidate: () => ({}),
}));

const path = '/api/v1/learning/governed-proposals';
const region = 'مقترحات التعلّم المعلّقة';
const scope = {tenant:'A',actor:'17',authScope:'["A","17"]'};
const pool = 'b'.repeat(64);
const model = {
  kind: 'model_promotion', proposal_id:'gmp_1', status:'review_ready', digest:'a'.repeat(64),
  review_required:true, auto_promote:false, reviewed_by:null, reviewed_at:null,
  created_at:'2025-03-02T12:47:33.000Z', task:'yield_forecast_calibration',
  evidence:{pool_digest:pool, outcome_count:4, independent_units:3, field_id:'PRIVATE'},
};
const water = {
  kind:'irrigation', proposal_id:'ilp_22', status:'blocked', digest:'c'.repeat(64),
  review_required:true, auto_adjust:false, reviewed_by:null, reviewed_at:null,
  created_at:'2025-03-02T13:47:33.000Z', proposed_parameter_changes:[{name:'PRIVATE'}],
};
const chosen: ProposalSummary = {
  kind:'model_promotion', reference:model.proposal_id, status:'review_ready', digest:model.digest,
  created:model.created_at, pool, outcomes:4, independentUnits:3, changes:null,
};
const accepted = {
  ...model, tenant_id:'A', decision:'accept', status:'approved', reviewed_by:'17',
  reviewed_at:'2025-03-04T12:47:33Z', applied:false, reason:'سبب موثّق', idempotent_replay:false,
};
const list = (...items: unknown[]) => ({status:200, data:{tenant_id:'A',items,count:items.length,read_only:true}});
const login = (role = 'owner', tenant = 'A', id = 17) => {
  const user = { id, email: 'user'+id+'@example.test', role, tenant_id: tenant };
  sessionStorage.setItem(STORAGE_KEYS.accessToken, 'sample');
  sessionStorage.setItem(STORAGE_KEYS.tenantId, tenant);
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  useAuthStore.setState({ user, tenantId:tenant, token:'sample', isAuthenticated:true, isDemoMode:false });
};
beforeEach(() => login());
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});

function mount(host: 'learning' | 'approvals') {
  const client = new QueryClient();
  render(<QueryClientProvider client={client}><MemoryRouter>
    {host === 'learning' ? <LearningDashboardPage/> : <ApprovalsConsolePage/>}
  </MemoryRouter></QueryClientProvider>);
  return client;
}
function open() {
  const panel = within(screen.getByRole('region', {name:region}));
  fireEvent.click(panel.getByRole('button', {name:region}));
  return panel;
}
async function prepareReview(item = model.proposal_id, decision = 'accept') {
  mount('approvals');
  const panel = open();
  fireEvent.click(await panel.findByRole('button',{name:'مراجعة '+item}));
  const button = panel.getByRole('button',{name:'تسجيل قرار المراجعة'});
  expect(button).toBeDisabled();
  const select = panel.getByRole('combobox');
  fireEvent.change(select, {target:{value:decision}});
  fireEvent.change(panel.getByRole('textbox'), {target:{value:'    '}});
  expect(panel.getByRole('checkbox')).toBeDisabled();
  fireEvent.change(panel.getByRole('textbox'), {target:{value:' سبب موثّق '}});
  expect(button).toBeDisabled();
  fireEvent.click(panel.getByRole('checkbox'));
  return {panel,button};
}

it('U14 connects the dashboard to a lazy owner read and discards raw evidence', async () => {
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce(list(model, water))
    .mockResolvedValueOnce(list()).mockResolvedValueOnce({status:403,data:{}});
  const post = vi.spyOn(kongApi,'post');
  const client = mount('learning');
  expect(get).not.toHaveBeenCalled();
  const panel = open();
  expect(await panel.findByText('جاهز للمراجعة')).toBeVisible();
  expect(panel.getByText('محجوب')).toBeVisible();
  expect(panel.getByText(/سجل تعلّم الريّ/)).toBeVisible();
  expect(panel.getByText(/نتائج العيّنة/)).toHaveTextContent('4');
  expect(panel.queryByText(/PRIVATE/)).toBeNull();
  expect(JSON.stringify(client.getQueriesData({queryKey:['pending-governed-proposals']}))).not.toContain('PRIVATE');
  expect(panel.queryByRole('button',{name:/مراجعة /})).toBeNull();
  expect(get).toHaveBeenCalledWith(path, expect.objectContaining({expectedAuthScope:scope.authScope,params:{limit:50}}));
  const refresh = panel.getByRole('button', {name:'تحديث المقترحات'});
  fireEvent.click(refresh);
  expect(await panel.findByText(/لا توجد مقترحات/)).toBeVisible();
  fireEvent.click(refresh);
  expect(await panel.findByRole('alert')).toHaveTextContent('صلاحية');
  expect(panel.queryByText(/لا توجد مقترحات/)).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

it.each(['manager','agronomist'])('does not grant %s access to the owner queue', role => {
  login(role);
  const get = vi.spyOn(kongApi, 'get');
  mount('approvals');
  expect(screen.queryByRole('region', {name:region})).toBeNull();
  expect(get).not.toHaveBeenCalled();
});

it('U15 rereads the exact revision and records only a reasoned review, never applying it', async () => {
  const get = vi.spyOn(kongApi,'get').mockResolvedValue(list(model));
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce({status:200,data:accepted});
  const {panel, button} = await prepareReview();
  expect(post).not.toHaveBeenCalled();
  expect(panel.getByText(pool)).toBeVisible();
  fireEvent.click(button);
  expect(await panel.findByText(/سُجّلت المراجعة دون تطبيق/)).toBeVisible();
  expect(get.mock.calls.map(([url]) => url)).toEqual([path,path]);
  expect(post).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledWith(path+'/model_promotion/gmp_1/review', {
    decision:'accept',reason:accepted.reason,reviewed_pool_digest:pool,reviewed_proposal_digest:model.digest,
  }, expect.objectContaining({expectedAuthScope:scope.authScope}));
  expect(panel.queryByRole('button',{name:'تسجيل قرار المراجعة'})).toBeNull();
});

it('U15 blocks acceptance of irrigation holds and labels an existing rejection replay', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValue(list(water));
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce({status:200,data:{
    ...accepted, ...water, status:'rejected', decision:'reject', idempotent_replay:true, reviewed_at:accepted.reviewed_at,
  }});
  const {panel,button} = await prepareReview('ilp_22','reject');
  expect(panel.queryByRole('option',{name:'قبول المقترح'})).toBeNull();
  fireEvent.click(button);
  expect(await panel.findByText(/لم تُسجّل مراجعة ثانية/)).toBeVisible();
  expect(post).toHaveBeenCalledWith(path+'/irrigation/ilp_22/review', {
    decision:'reject',reason:accepted.reason,reviewed_proposal_digest:water.digest,
  }, expect.objectContaining({expectedAuthScope:scope.authScope}));
});

it('cancels the authorization reread and discards reason and confirmation after A → B → A', async () => {
  let finish!: () => void;
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce(list(model)).mockImplementationOnce(async () => {
    await new Promise<void>(resolve => {finish = resolve;});
    return list(model);
  });
  const post = vi.spyOn(kongApi,'post');
  const {button} = await prepareReview();
  fireEvent.click(button);
  expect(get).toHaveBeenCalledTimes(2);
  act(() => { login('owner', 'B', 41); login(); });
  expect(get.mock.calls[1][1]?.signal?.aborted).toBe(true);
  await act(async () => finish());
  expect(post).not.toHaveBeenCalled();
  expect(screen.queryByDisplayValue(/موثّق/)).toBeNull();
  expect(screen.getByRole('button',{name:region})).toHaveAttribute('aria-expanded','false');
});

it.each([
  {...model,digest:'c'.repeat(64)}, {...model,evidence:{pool_digest:'e'.repeat(64)}},
  {...model,status:'monitor'}, {...model,proposal_id:'gmp_2'},
])('refuses stale context before sending a review %#', async row => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(list(row));
  const post = vi.spyOn(kongApi,'post');
  expect(await recordProposalReview(scope,chosen,'accept','reason',new AbortController().signal)).toBe('stale');
  expect(post).not.toHaveBeenCalled();
});

it.each([
  {status:409,data:{detail:'LEARNING_PROPOSAL_DIGEST_MISMATCH'},expected:'stale'},
  {status:403,data:{},expected:'denied'}, {status:404,data:{},expected:'stale'},
  {status:200,data:{...accepted,applied:true},expected:'unconfirmed'},
  {status:200,data:{...accepted,reviewed_by:'91'},expected:'unconfirmed'},
  {status:200,data:{...accepted,tenant_id:'foreign'},expected:'unconfirmed'},
  {status:200,data:{...accepted,kind:'irrigation'},expected:'unconfirmed'},
])('does not claim or retry a failed or unverified receipt %#', async ({status,data,expected}) => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(list(model));
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce({status,data});
  expect(await recordProposalReview(scope,chosen,'accept',accepted.reason,new AbortController().signal)).toBe(expected);
  expect(post).toHaveBeenCalledTimes(1);
});

it.each([
  {...model,kind:'irrigation'}, {...model,proposal_id:'../other'}, {...model,tenant_id:'other'},
  {...model,auto_promote:true}, {...water,auto_adjust:true}, {...model,status:'approved'},
])('rejects a mismatched, unsafe or already reviewed candidate %#', async row => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(list(row));
  expect(await readGovernedProposals(scope,new AbortController().signal)).toEqual({state:'unverified'});
});
