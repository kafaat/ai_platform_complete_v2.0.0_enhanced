import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { STORAGE_KEYS } from '../lib/authStorage';
import { kongApi } from '../services/api/client';
import { submitExtension, type FarmerRecord } from '../services/api/extensionImpact';
import ExtensionFarmerPanel from './ExtensionFarmerPanel';

const row: FarmerRecord = {
  field_id:'plot', season_id:'s1', revision:3, consent_active:false, advisory_only:true,
  pending_task_id:'abed1234-762d-44d1-bcdd-bbbb00000001', pending_task_type:'irrigation',
  farmer_decision:null, decision_reason:null, reviewer_id:null, expires_at:null,
};
const panel = <ExtensionFarmerPanel fieldId="plot" seasonId="s1" />;
const expectedAuthScope = JSON.stringify(['t1','12']);
const inspect = () => fireEvent.click(screen.getByText('عرض سجل المزارع'));
const change = (name:RegExp, value:string) => fireEvent.change(screen.getByLabelText(name), {target:{value}});

function login(role = 'worker', tenantId = 't1') {
  const token = 'fixture';
  const user = { id:12, email:'farmer@example.invalid', role, tenant_id:tenantId };
  sessionStorage.setItem(STORAGE_KEYS.tenantId, tenantId);
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  sessionStorage.setItem(STORAGE_KEYS.accessToken, token);
  act(() => useAuthStore.setState({tenantId, user, token, isAuthenticated:true, isDemoMode:false}));
}

function open(initial: FarmerRecord = row, next: FarmerRecord = {...row, revision:4}) {
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce({data:initial}).mockResolvedValue({data:next});
  const post = vi.spyOn(kongApi,'post').mockImplementation(async (_url, body: any) => ({
    data:{event_id:body.event_id, revision:initial.revision+1, replayed:false},
  }));
  const view = render(panel);
  expect(get).not.toHaveBeenCalled();
  inspect();
  return {view, get, post};
}

beforeEach(() => {
  vi.stubEnv('VITE_EXTENSION_EVIDENCE','true');
  login();
});
afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  useAuthStore.setState({tenantId:null,user:null,token:null,isAuthenticated:false});
  sessionStorage.clear();
});

it('stays hidden without explicit opt in, a season, or a worker identity', () => {
  const get = vi.spyOn(kongApi,'get');
  vi.stubEnv('VITE_EXTENSION_EVIDENCE','false');
  const view = render(panel);
  expect(screen.queryByRole('button')).toBeNull();
  vi.stubEnv('VITE_EXTENSION_EVIDENCE','true');
  view.rerender(<ExtensionFarmerPanel fieldId="plot" />);
  expect(screen.queryByRole('button')).toBeNull();
  login('owner');
  view.rerender(panel);
  expect(screen.queryByRole('button')).toBeNull();
  login('farmer');
  expect(screen.getByText('عرض سجل المزارع')).toBeEnabled();
  expect(get).not.toHaveBeenCalled();
});

it.each(['accepted', 'rejected'] as const)('sends %s for the displayed task only and reads back the farmer decision', async decision => {
  const { get, post } = open(row, {...row, revision:4, pending_task_id:null, pending_task_type:null,
    farmer_decision:decision, decision_reason:'إفادة محفوظة'});
  const send = await screen.findByText(decision === 'accepted' ? 'قبول التوصية' : 'رفض التوصية');
  expect(screen.getByText('ري')).toBeVisible();
  expect(get).toHaveBeenCalledExactlyOnceWith('/api/v1/decision/impact', {
    params:{field_id:'plot',extension_season_id:'s1'}, expectedAuthScope, signal:expect.anything(),
  });
  change(/سبب القرار/, '  أ ');
  expect(send).toBeDisabled();
  change(/سبب القرار/, '  السبب المسجل  ');
  fireEvent.click(send);
  await screen.findByText('إفادة محفوظة');
  const event_id = (post.mock.calls[0][1] as {event_id:string}).event_id;
  expect(post).toHaveBeenCalledExactlyOnceWith('/api/v1/observations', {
    field_id:'plot', season_id:'s1', expected_revision:3, event_id,
    extension:{kind:'response', task_id:row.pending_task_id, decision, reason:'السبب المسجل'},
  }, {expectedAuthScope, signal:expect.anything(), headers:{'Idempotency-Key':event_id}});
  expect(screen.queryByLabelText(/سبب القرار/)).toBeNull();
});

it('shows the pending scouting reason separately from the farmer response and clears it on read-back', async () => {
  const prompt = 'تحقّق من آثار الآفة قرب المصيدة';
  const {post} = open({...row, pending_task_type:'scouting', pending_task_stale:false, pending_scouting_reason:prompt},
    {...row, revision:4, pending_task_id:null, pending_task_type:null, pending_scouting_reason:null,
      farmer_decision:'accepted', decision_reason:'سأفحص الحقل'});
  expect(await screen.findByText('استكشاف')).toBeVisible();
  expect(screen.getByText(prompt)).toBeVisible();
  expect(screen.getByLabelText(/سبب القرار/)).toHaveValue('');
  change(/سبب القرار/, 'سأفحص الحقل');
  fireEvent.click(screen.getByText('قبول التوصية'));
  await screen.findByText('سأفحص الحقل');
  expect(screen.queryByText(prompt)).toBeNull();
  expect(post.mock.calls[0][1]).toEqual({
    field_id:'plot', season_id:'s1', expected_revision:3, event_id:expect.any(String),
    extension:{kind:'response', task_id:row.pending_task_id, decision:'accepted', reason:'سأفحص الحقل'},
  });
});

it.each([null, undefined])('omits a missing scouting reason (%s) without inventing one', async pending_scouting_reason => {
  open({...row, pending_task_type:'scouting', pending_scouting_reason});
  expect(await screen.findByText('استكشاف')).toBeVisible();
  expect(screen.queryByText(/سبب الاستكشاف/)).toBeNull();
});

it('blocks stale acceptance but permits a reasoned rejection without disclosing a scouting prompt', async () => {
  const {post} = open({...row, pending_task_stale:true, pending_task_type:'scouting', pending_scouting_reason:null},
    {...row, revision:4, pending_task_id:null, pending_task_type:null, pending_task_stale:false,
      farmer_decision:'rejected', decision_reason:'أحتاج أدلة محدثة'});
  expect(await screen.findByRole('alert')).toHaveTextContent('أدلة المهمة لم تعد محدثة');
  expect(screen.queryByText(/سبب الاستكشاف/)).toBeNull();
  change(/سبب القرار/, 'أحتاج أدلة محدثة');
  const accept = screen.getByText('قبول التوصية');
  expect(accept).toBeDisabled();
  fireEvent.click(accept);
  expect(post).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText('رفض التوصية'));
  await screen.findByText('أحتاج أدلة محدثة');
  expect(post).toHaveBeenCalledTimes(1);
  expect(post.mock.calls[0][1]).toMatchObject({
    extension:{kind:'response', task_id:row.pending_task_id, decision:'rejected', reason:'أحتاج أدلة محدثة'},
  });
  expect(screen.queryByRole('alert')).toBeNull();
});

it('keeps revocation available even when the pending task is stale', async () => {
  const stale = {...row, pending_task_stale:true};
  const {post} = open({...stale, consent_active:true, reviewer_id:'47', expires_at:new Date(Date.now()+86400000).toISOString()},
    {...stale, revision:4});
  fireEvent.click(await screen.findByText('سحب إذن المشاركة'));
  await screen.findByText('منح إذن المشاركة');
  expect(post.mock.calls[0][1]).toMatchObject({
    extension:{kind:'consent', reviewer_id:'47', purpose:'impact_review', grant:false},
  });
  expect(screen.getByText('قبول التوصية')).toBeDisabled();
});

it('grants time-limited review and revokes only the active reviewer returned by the server', async () => {
  const future = new Date(Date.now()+86400000).toISOString().slice(0,16);
  const expires_at = new Date(future).toISOString();
  const active = {...row,revision:4,reviewer_id:'47',consent_active:true,expires_at};
  const {get,post} = open(row, active);
  const grant = await screen.findByText('منح إذن المشاركة');
  expect(grant).toBeDisabled();
  change(/معرّف المراجع/,' 47 ');
  change(/انتهاء الإذن/,'2020-01-02T10:00');
  expect(grant).toBeDisabled();
  change(/انتهاء الإذن/,'2099-01-02T10:00');
  expect(grant).toBeDisabled();
  change(/انتهاء الإذن/,future);
  fireEvent.click(grant);
  const revoke = await screen.findByText('سحب إذن المشاركة');
  expect(post.mock.calls[0][1]).toMatchObject({expected_revision:3,
    extension:{kind:'consent', reviewer_id:'47', purpose:'impact_review', grant:true, expires_at}});
  expect(screen.queryByLabelText(/معرّف المراجع/)).toBeNull();
  get.mockResolvedValueOnce({data:{...row,revision:5}});
  post.mockImplementationOnce(async (_url, body: any) => ({data:{revision:5,event_id:body.event_id}}));
  fireEvent.click(revoke);
  await screen.findByText('منح إذن المشاركة');
  expect(post.mock.calls[1][1]).toEqual({
    event_id:expect.any(String), field_id:'plot', season_id:'s1', expected_revision:4,
    extension:{kind:'consent', reviewer_id:'47', purpose:'impact_review', grant:false},
  });
});

it.each([[false,7,true],[false,4,false],[true,7,false],[true,5,true]])(
  'a receipt further on than the page is for a withdrawal alone (grant=%s, receipt %i)', async (grant, revision, taken) => {
    const expires_at = new Date(Date.now()+86400000).toISOString();
    vi.spyOn(kongApi,'post').mockImplementation(async (_url, body: any) => ({data:{revision,event_id:body.event_id}}));
    const consent = {kind:'consent' as const, reviewer_id:'47', purpose:'impact_review' as const};
    const sent = submitExtension({fieldId:'plot',seasonId:'s1',expectedAuthScope:'x',signal:new AbortController().signal}, 4,
      grant ? {...consent,grant:true,expires_at} : {...consent,grant:false});
    if (taken) await expect(sent).resolves.toBeUndefined();
    else await expect(sent).rejects.toThrow('Missing extension receipt');
  });

const withdrawal = {kind:'consent', reviewer_id:'47', purpose:'impact_review', grant:false} as const;
const review = {kind:'review', verdict:'reviewed', reason:'فحصت الأدلة'} as const;
const response = {kind:'response', task_id:row.pending_task_id!, decision:'accepted', reason:'أوافق'} as const;
it.each([
  ['a review further on', review, {revision:7}], ['a decision further on', response, {revision:7}],
  ['a fraction', withdrawal, {revision:5.5}], ['a number written as text', withdrawal, {revision:'7'}],
  ['the receipt of another request', withdrawal, {revision:7, event_id:'another'}],
  ['the next revision of another request', review, {revision:5, event_id:'another'}],
])('refuses %s as the receipt', async (_name, extension, receipt) => {
  vi.spyOn(kongApi,'post').mockImplementation(async (_url, body: any) => ({data:{event_id:body.event_id, ...receipt}}));
  await expect(submitExtension({fieldId:'plot',seasonId:'s1',expectedAuthScope:'x',signal:new AbortController().signal},
    4, extension)).rejects.toThrow('Missing extension receipt');
});

it.each(['field','season','tenant'])('clears task and consent forms after a %s switch', async key => {
  const {view,get,post} = open();
  await screen.findByLabelText(/معرّف المراجع/);
  change(/معرّف المراجع/,'previous-reviewer');
  if (key === 'field') view.rerender(<ExtensionFarmerPanel fieldId="other" seasonId="s1" />);
  if (key === 'season') view.rerender(<ExtensionFarmerPanel fieldId="plot" seasonId="s2" />);
  if (key === 'tenant') login('worker','t2');
  expect(screen.queryByDisplayValue('previous-reviewer')).toBeNull();
  expect(screen.queryByText('قبول التوصية')).toBeNull();
  expect(get).toHaveBeenCalledTimes(1);
  expect(post).not.toHaveBeenCalled();
});

it.each([{season_id:'s2'}, {field_id:'other'}, {consent_active:true}, {pending_task_type:null},
  {pending_scouting_reason:'تفاصيل مهمة أخرى'}, {pending_task_type:'scouting', pending_scouting_reason:45},
  {pending_task_id:null, pending_task_type:null, pending_scouting_reason:'مهمة سابقة'},
  {pending_task_stale:'true'}, {pending_task_stale:null}, {pending_task_stale:true, pending_task_id:null, pending_task_type:null},
  {pending_task_stale:true, pending_task_type:'scouting', pending_scouting_reason:'سبب قديم'},
  {impact:{}}, {advisory_only:false}])('rejects inconsistent farmer evidence %#', async patch => {
  vi.spyOn(kongApi,'get').mockResolvedValue({data:{...row,...patch}});
  render(panel);
  inspect();
  await screen.findByRole('alert');
  expect(screen.queryByText('رفض التوصية')).toBeNull();
  expect(screen.queryByText('منح إذن المشاركة')).toBeNull();
});

it('a revision conflict hides the stale decision and never resubmits automatically', async () => {
  const {get,post} = open();
  post.mockRejectedValueOnce({response:{status:409}});
  await screen.findByLabelText(/سبب القرار/);
  change(/سبب القرار/,'تأجيل');
  fireEvent.click(screen.getByText('رفض التوصية'));
  expect(await screen.findByRole('alert')).toHaveTextContent('تغيّر السجل');
  expect(post).toHaveBeenCalledTimes(1);
  expect(get).toHaveBeenCalledTimes(1);
  expect(screen.queryByText('رفض التوصية')).toBeNull();
});
