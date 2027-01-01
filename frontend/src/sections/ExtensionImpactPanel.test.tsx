import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { STORAGE_KEYS } from '../lib/authStorage';
import { kongApi } from '../services/api/client';
import type { ExtensionReport } from '../services/api/extensionImpact';
import ExtensionImpactPanel from './ExtensionImpactPanel';

const metrics = {
  yield_kg_ha: 4000, withdrawal_m3_ha: 300, pumping_kwh_ha: 120, kg_per_m3: 13.33,
  kg_per_kwh: null, kwh_per_m3: 0.4, margin_per_ha: 510, pumping_kg_co2e_ha: null,
};
const report: ExtensionReport = {
  field_id: 'plot', season_id: 's1', revision: 3, advisory_only: true, consent_active: true,
  can_review: true, review_status: 'pending', impact_evidence_current: true,
  impact: {
    status: 'partial', evidence_status: 'reported', causal_claim: false, currency: 'YER',
    promotion_signal: false, matched_pairs: 1, trial_min_replications: 3,
    savings_claim: {status:'not_established'}, emissions_scope: 'estimated_grid_pumping_electricity_only',
    baseline: metrics, current: { ...metrics, withdrawal_m3_ha: 280 }, change: { ...metrics, withdrawal_m3_ha: -20 },
    control_baseline: metrics, control: metrics, control_change: { ...metrics, withdrawal_m3_ha: 0 },
    difference_in_differences: { ...metrics, withdrawal_m3_ha: -20 },
  },
  events: ['register', 'baseline', 'impact'].map((kind, i) => ({
    event_id: 'e-' + i, revision: i + 1, kind, recorded_at: '2026-03-20T12:00:00Z',
  })),
};
const panel = <ExtensionImpactPanel fieldId="plot" seasonId="s1" />;
const expectedAuthScope = JSON.stringify(['t1', '16']);
const inspect = () => fireEvent.click(screen.getByRole('button', {name:'عرض الأدلة'}));
const enter = (value: string) => fireEvent.change(screen.getByLabelText(/سبب الحكم/), {target:{value}});

function login(tenantId = 't1', id = 16, role = 'owner', token = 'fixture') {
  const user = { id, email: 'reviewer@example.invalid', role, tenant_id: tenantId };
  sessionStorage.setItem(STORAGE_KEYS.tenantId, tenantId);
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  sessionStorage.setItem(STORAGE_KEYS.accessToken, token);
  act(() => useAuthStore.setState({tenantId, user, token, isAuthenticated: true, isDemoMode: false}));
}

beforeEach(() => {
  vi.stubEnv('VITE_EXTENSION_EVIDENCE', 'true');
  login();
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  useAuthStore.setState({tenantId: null, user: null, token: null, isAuthenticated: false});
  sessionStorage.clear();
});

it('inspects only on demand and preserves zero, missing data and the server comparison', async () => {
  const get = vi.spyOn(kongApi, 'get').mockResolvedValue({data:report});
  const post = vi.spyOn(kongApi, 'post');
  render(panel);
  expect(get).not.toHaveBeenCalled();
  inspect();
  await screen.findByText(/بانتظار المراجعة/);
  expect(get).toHaveBeenCalledExactlyOnceWith('/api/v1/decision/impact', {
    params: {field_id:'plot', extension_season_id:'s1'}, expectedAuthScope, signal:expect.anything(),
  });
  expect(screen.getByText('إذن المشاركة ساري')).toBeInTheDocument();
  expect(screen.getByText(/تغطية القياسات جزئية/)).toBeInTheDocument();
  expect(screen.getByText('YER')).toBeInTheDocument();
  expect(screen.getByText(/e-2/)).toBeInTheDocument();
  const row = (label = /^المياه المسحوبة/) =>
    Array.from(screen.getByText(label).closest('tr')!.cells).slice(1).map(cell => cell.textContent);
  expect(row()).toEqual(['300','280','-20']);
  expect(row(/^إنتاجية الطاقة/)).toEqual(['—','—','—']);
  fireEvent.click(screen.getByRole('button',{name:'الحقل الضابط'}));
  expect(row()).toEqual(['300','300','0']);
  fireEvent.click(screen.getByRole('button',{name:'مقارنة التغيّر'}));
  expect(row()).toEqual(['-20','0','-20']);
  expect(post).not.toHaveBeenCalled();
});

it.each([undefined, 'false'])('shows nothing at all while the programme is switched off (%s)', flag => {
  vi.stubEnv('VITE_EXTENSION_EVIDENCE', flag);
  const get = vi.spyOn(kongApi, 'get');
  const view = render(panel);
  expect(view.container).toBeEmptyDOMElement();
  view.rerender(<ExtensionImpactPanel fieldId="plot" />);
  expect(view.container).toBeEmptyDOMElement();
  expect(get).not.toHaveBeenCalled();
});

it('keeps showing a finished comparison after its records changed, and says so', async () => {
  const get = vi.spyOn(kongApi, 'get').mockResolvedValueOnce({data:report})
    .mockResolvedValue({data:{...report, impact_evidence_current:false, can_review:false}});
  render(panel);
  inspect();
  await screen.findByRole('table');
  expect(screen.queryByRole('note')).toBeNull();
  fireEvent.click(screen.getByText('تحديث الأدلة'));
  expect(await screen.findByRole('note')).toHaveTextContent('تُعرض كما سُجّلت');
  expect(screen.getByRole('table')).toBeInTheDocument();
  expect(screen.queryByLabelText(/سبب الحكم/)).toBeNull();
  expect(get).toHaveBeenCalledTimes(2);
});

it('withholds the inspection action without a season or eligible authenticated session', () => {
  const get = vi.spyOn(kongApi, 'get');
  const view = render(<ExtensionImpactPanel fieldId="plot" />);
  expect(screen.queryByRole('button')).toBeNull();
  login('t1',16,'viewer');
  view.rerender(panel);
  expect(screen.queryByRole('button')).toBeNull();
  login();
  act(() => useAuthStore.setState({isDemoMode:true}));
  expect(screen.queryByRole('button')).toBeNull();
  expect(get).not.toHaveBeenCalled();
});

it.each(['field', 'season', 'tenant', 'account', 'role', 'login'])('clears evidence and drafts after %s change', async key => {
  const get = vi.spyOn(kongApi,'get').mockResolvedValue({data:report});
  const view = render(panel);
  inspect();
  await screen.findByLabelText(/سبب الحكم/);
  enter('تعليق محلي');
  if (key === 'field') view.rerender(<ExtensionImpactPanel fieldId="other" seasonId="s1" />);
  if (key === 'season') view.rerender(<ExtensionImpactPanel fieldId="plot" seasonId="s2" />);
  if (key === 'tenant') login('t2');
  if (key === 'account') login('t1',17);
  if (key === 'role') login('t1',16,'manager');
  if (key === 'login') login('t1',16,'owner','renewed');
  expect(screen.queryByText('280')).toBeNull();
  expect(screen.queryByDisplayValue('تعليق محلي')).toBeNull();
  expect(get).toHaveBeenCalledTimes(1);
});

it.each([{field_id:'wrong'}, {season_id:'wrong'}, {advisory_only:false}, {impact:{...report.impact,causal_claim:true}},
  {impact_evidence_current:undefined}, {impact_evidence_current:null}, {impact:{...report.impact,savings_claim:{status:'saved'}}}, {impact:{...report.impact,currency:null}},
  {impact:{...report.impact,current:{...metrics,withdrawal_m3_ha:'0'}}}, {events:undefined}])(
  'rejects malformed or mismatched evidence %#', async patch => {
    vi.spyOn(kongApi,'get').mockResolvedValue({data:{...report,...patch}});
    render(panel);
    inspect();
    expect(await screen.findByRole('alert')).toHaveTextContent('تعذّر التحقق');
    expect(screen.queryByRole('table')).toBeNull();
  },
);

it.each([403,404,503])('hides the old report when refresh fails with %i', async status => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce({data:report}).mockRejectedValue({response:{status}});
  render(panel);
  inspect();
  fireEvent.click(await screen.findByText('تحديث الأدلة'));
  await screen.findByRole('alert');
  expect(screen.queryByRole('table')).toBeNull();
});

it.each(['reviewed', 'disputed'])('binds %s to the exact displayed revision and reloads the server result', async verdict => {
  const review = { revision:4, kind:'review', event_id:'e-3', recorded_at:'2026-03-21T12:00:00Z' };
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce({data:report})
    .mockResolvedValue({data:{...report, revision:4, review_status:verdict, can_review:false, events:[...report.events,review]}});
  const post = vi.spyOn(kongApi,'post').mockImplementation(async (_url, body: any) => ({
    data: {event_id:body.event_id, revision:4, replayed:false},
  }));
  render(panel);
  inspect();
  const submit = await screen.findByText(verdict === 'reviewed' ? 'تسجيل إتمام المراجعة' : 'تسجيل اعتراض');
  enter('  أ ');
  expect(submit).toBeDisabled();
  enter('  قارنت القياسات  ');
  fireEvent.click(submit);
  await screen.findByText(/الإصدار 4/);
  const event_id = (post.mock.calls[0][1] as {event_id:string}).event_id;
  expect(event_id).toMatch(/^[a-f0-9-]{36}$/);
  expect(post).toHaveBeenCalledExactlyOnceWith('/api/v1/observations', {
    field_id:'plot', season_id:'s1', expected_revision:3, event_id,
    extension:{kind:'review', verdict, reason:'قارنت القياسات'},
  }, {expectedAuthScope, signal:expect.anything(), headers:{'Idempotency-Key':event_id}});
  expect(get).toHaveBeenCalledTimes(2);
  expect(screen.queryByLabelText(/سبب الحكم/)).toBeNull();
});

it('requires explicit server permission to review and never fills in a missing study', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce({data:{...report,can_review:false}})
    .mockResolvedValue({data:{...report,field_id:'other',impact:null,impact_evidence_current:null,revision:2,events:report.events.slice(0,2)}});
  const view = render(panel);
  inspect();
  await screen.findByRole('table');
  expect(screen.queryByLabelText(/سبب الحكم/)).toBeNull();
  // An immutable journal cannot lose its impact/revision in the same scope.
  view.rerender(<ExtensionImpactPanel fieldId="other" seasonId="s1" />);
  inspect();
  await screen.findByText(/لا تتوفر مقارنة/);
  expect(screen.queryByRole('table')).toBeNull();
  expect(screen.queryByLabelText(/سبب الحكم/)).toBeNull();
});

it('requires another read after a version conflict and never reports optimistic success', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValue({data:report});
  vi.spyOn(kongApi,'post').mockRejectedValue({response:{status:409}});
  render(panel);
  inspect();
  await screen.findByLabelText(/سبب الحكم/);
  enter('القراءات مطابقة');
  fireEvent.click(screen.getByText('تسجيل إتمام المراجعة'));
  expect(await screen.findByRole('alert')).toHaveTextContent('تغيّر السجل');
  expect(screen.queryByText(/تمت المراجعة/)).toBeNull();
  expect(screen.queryByRole('table')).toBeNull();
});

it('hides review controls without live consent even if given an inconsistent permission', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValue({data:{...report,consent_active:false}});
  render(panel);
  inspect();
  await screen.findByText('إذن المشاركة غير ساري');
  expect(screen.queryByLabelText(/سبب الحكم/)).toBeNull();
});

it('cancels a delayed review and does not request the next account’s data', async () => {
  const get = vi.spyOn(kongApi,'get').mockResolvedValue({data:report});
  let release!: () => void;
  const post = vi.spyOn(kongApi,'post').mockImplementation((_url, body: any) => new Promise(resolve => {
    release = () => resolve({data:{event_id:body.event_id, revision:4}});
  }));
  render(panel);
  inspect();
  await screen.findByLabelText(/سبب الحكم/);
  enter('توجد فجوة');
  fireEvent.click(screen.getByText('تسجيل اعتراض'));
  login('t2');
  await act(async () => release());
  expect(post.mock.calls[0][2]?.signal?.aborted).toBe(true);
  expect(get).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole('table')).toBeNull();
});

const ownerConsentReport = {
  ...report, can_review:false, reviewer_id:'designated-reviewer', expires_at:'2027-02-01T00:00:00Z',
};
const withdrawnConsentReport = {
  ...ownerConsentReport, revision:4, consent_active:false, reviewer_id:null, expires_at:null,
  events:[...report.events, {revision:4, event_id:'e-4', kind:'consent', recorded_at:'2026-03-21T12:00:00Z'}],
};
const withdrawName = 'سحب إذن المشاركة نيابةً عن المزارع';

it('allows only the owner to withdraw the named reviewer consent, then reads the new record', async () => {
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce({data:ownerConsentReport})
    .mockResolvedValue({data:withdrawnConsentReport});
  const post = vi.spyOn(kongApi,'post').mockImplementation(async (_url, body: any) => ({
    data:{event_id:body.event_id,revision:4,replayed:false},
  }));
  render(panel);
  inspect();
  fireEvent.click(await screen.findByRole('button',{name:withdrawName}));
  await screen.findByText('إذن المشاركة غير ساري');
  const event_id = (post.mock.calls[0][1] as {event_id:string}).event_id;
  expect(post).toHaveBeenCalledExactlyOnceWith('/api/v1/observations', {
    field_id:'plot',season_id:'s1',expected_revision:3,event_id,
    extension:{kind:'consent',reviewer_id:'designated-reviewer',purpose:'impact_review',grant:false},
  }, {expectedAuthScope,signal:expect.anything(),headers:{'Idempotency-Key':event_id}});
  expect(get).toHaveBeenCalledTimes(2);
  expect(screen.queryByRole('button',{name:withdrawName})).toBeNull();
});

it.each(['manager','agronomist'])('does not offer owner withdrawal to %s even with reviewer metadata', async role => {
  login('t1',16,role);
  vi.spyOn(kongApi,'get').mockResolvedValue({data:ownerConsentReport});
  const post = vi.spyOn(kongApi,'post');
  render(panel);
  inspect();
  await screen.findByText('إذن المشاركة ساري');
  expect(screen.queryByRole('button',{name:withdrawName})).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

it.each([
  {reviewer_id:'', expires_at:'2027-02-01T00:00:00Z'},
  {reviewer_id:'designated-reviewer', expires_at:'not-a-date'},
  {reviewer_id:'designated-reviewer', expires_at:null},
  {reviewer_id:null, expires_at:'2027-02-01T00:00:00Z'},
  {consent_active:false},
])('never permits withdrawal from malformed consent metadata %#', async patch => {
  vi.spyOn(kongApi,'get').mockResolvedValue({data:{...ownerConsentReport,...patch}});
  render(panel);
  inspect();
  await screen.findByRole('alert');
  expect(screen.queryByRole('button',{name:withdrawName})).toBeNull();
});

it('requires a fresh read and never automatically repeats an uncertain owner withdrawal', async () => {
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce({data:ownerConsentReport})
    .mockResolvedValue({data:withdrawnConsentReport});
  const post = vi.spyOn(kongApi,'post').mockRejectedValue(new Error('lost receipt'));
  render(panel);
  inspect();
  fireEvent.click(await screen.findByRole('button',{name:withdrawName}));
  expect(await screen.findByRole('alert')).toHaveTextContent('تعذّر تأكيد حالة الإذن');
  expect(post).toHaveBeenCalledTimes(1);
  expect(get).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole('button',{name:withdrawName})).toBeNull();
  inspect();
  await screen.findByText('إذن المشاركة غير ساري');
  expect(post).toHaveBeenCalledTimes(1);
});

it.each([3,4])('does not trust an old reread at revision %i after receiving a later owner withdrawal receipt', async revision => {
  const old = {...ownerConsentReport, revision, events:revision === 3 ? report.events : [...report.events, {revision:4,event_id:'older',kind:'consent',recorded_at:'2026-03-21T12:00:00Z'}]};
  vi.spyOn(kongApi,'get').mockResolvedValueOnce({data:ownerConsentReport}).mockResolvedValue({data:old});
  vi.spyOn(kongApi,'post').mockImplementation(async (_url, body: any) => ({
    data:{event_id:body.event_id,revision:5},
  }));
  render(panel);
  inspect();
  fireEvent.click(await screen.findByRole('button',{name:withdrawName}));
  expect(await screen.findByRole('alert')).toHaveTextContent('تعذّر تأكيد حالة الإذن');
  expect(screen.queryByRole('button',{name:withdrawName})).toBeNull();
});

it('preserves the receipt floor on manual rereads until the authoritative record arrives', async () => {
  const stale = {...ownerConsentReport, revision:4, events:[...report.events,
    {revision:4,event_id:'older',kind:'consent',recorded_at:'2026-03-21T12:00:00Z'}]};
  const fresh = {...withdrawnConsentReport, revision:5, events:[...stale.events,
    {revision:5,event_id:'withdrawal',kind:'consent',recorded_at:'2026-03-21T12:01:00Z'}]};
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce({data:ownerConsentReport})
    .mockResolvedValueOnce({data:stale}).mockResolvedValueOnce({data:stale})
    .mockResolvedValueOnce({data:fresh}).mockResolvedValueOnce({data:stale});
  const post = vi.spyOn(kongApi,'post').mockImplementation(async (_url, body: any) => ({
    data:{event_id:body.event_id,revision:5},
  }));
  render(panel);
  inspect();
  fireEvent.click(await screen.findByRole('button',{name:withdrawName}));
  await screen.findByRole('alert');
  expect(screen.queryByRole('button',{name:withdrawName})).toBeNull();
  inspect();
  expect(await screen.findByRole('alert')).toHaveTextContent('تعذّر التحقق');
  expect(screen.queryByRole('button',{name:withdrawName})).toBeNull();
  inspect();
  await screen.findByText('إذن المشاركة غير ساري');
  fireEvent.click(screen.getByRole('button',{name:'تحديث الأدلة'}));
  await screen.findByRole('alert');
  expect(screen.queryByRole('button',{name:withdrawName})).toBeNull();
  expect(get).toHaveBeenCalledTimes(5);
  expect(post).toHaveBeenCalledTimes(1);
});

it('resets the revision floor when the exact inspection scope changes', async () => {
  const stale = {...withdrawnConsentReport, field_id:'other'};
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce({data:ownerConsentReport})
    .mockResolvedValueOnce({data:ownerConsentReport}).mockResolvedValueOnce({data:stale});
  vi.spyOn(kongApi,'post').mockImplementation(async (_url, body: any) => ({
    data:{event_id:body.event_id,revision:5},
  }));
  const view = render(panel);
  inspect();
  fireEvent.click(await screen.findByRole('button',{name:withdrawName}));
  await screen.findByRole('alert');
  view.rerender(<ExtensionImpactPanel fieldId="other" seasonId="s1" />);
  inspect();
  await screen.findByText('إذن المشاركة غير ساري');
  expect(get).toHaveBeenCalledTimes(3);
});

it('cancels a delayed owner withdrawal on account change and does not read the next tenant', async () => {
  const get = vi.spyOn(kongApi,'get').mockResolvedValue({data:ownerConsentReport});
  let release!: () => void;
  const post = vi.spyOn(kongApi,'post').mockImplementation((_url, body: any) => new Promise(resolve => {
    release = () => resolve({data:{event_id:body.event_id,revision:4}});
  }));
  render(panel);
  inspect();
  fireEvent.click(await screen.findByRole('button',{name:withdrawName}));
  login('t2');
  await act(async () => release());
  expect(post.mock.calls[0][2]?.signal?.aborted).toBe(true);
  expect(get).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole('button',{name:withdrawName})).toBeNull();
});

const economics = {
  causal_attribution: false,
  pump_registry: {revision:'pump-v2',matched_readings:4,sha256:'a'.repeat(64)},
  task_bookings: [
    {currency:'YER',income:'9007199254740993.11',cost:'9007199254740993.11',booked_margin:'0.00',entries_sha256:'b'.repeat(64)},
    {currency:'USD',income:null,cost:'8.20',booked_margin:null,entries_sha256:'c'.repeat(64)},
  ],
};
const balance = {
  assumptions:{nutrient_basis:'N',supply_reference:'sample-7',fertilizer_grade_pct:46},
  product_kg_ha:25, uptake_curve:{stages:[
    {stage:'initial',budget_product_kg_ha:5}, {stage:'development',budget_product_kg_ha:20},
  ]},
};
const plan = {
  crop:'wheat',target_yield_t_ha:5,evidence_ids:{pH:'lab-17'},balances:[balance],
  advisory_only:true,requires_agronomist_review:true,
};
const cohort = {
  group_id:'farm180',
  network:{
    farmer_count:6,lead_count:1,member_count:5,lead_fields:[{field_id:'demo-12',season_id:'spring'}],
    registered_fields:6,recommended_fields:6,accepted_fields:6,observed_fields:6,adoption_rate:1,
  },
  comparison:{
    status:'partial',assignment:'declared',reason:null,causal_claim:false,promotion_signal:false,
    min_replications:3,matched_pairs:{B:3,C:3},currency:null,
    metrics:Object.fromEntries(Object.keys(metrics).map(key => [key, key === 'yield_kg_ha'
      ? {B_minus_A:-10,C_minus_A:5,C_minus_B:15} : null])),
  },
};
const emissions = {basis:'recorded_activities_only',matched_activities:2,sha256:'f'.repeat(64),
  diesel_kg_co2e:3,fertilizer_kg_co2e:4,grid_kg_co2e:null,covered_total_kg_co2e:7};
const sensitivity = Object.fromEntries(Object.keys(metrics).map(key => [key, key === 'yield_kg_ha'
  ? {B_sd:1,C_sd:2,C_minus_B_min:10,C_minus_B_max:17} : null]));
const ownerView = {...report, can_review:false, impact:{...report.impact,owner_economics:economics}, cohort, seasonal_plan:plan};

it('shows owner contrasts, seasonal stage amounts and separate ledger currencies without rounding', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValue({data:ownerView});
  render(panel);
  inspect();
  await screen.findByText('farm180');
  expect(screen.getByText('demo-12')).toBeInTheDocument();
  expect(screen.getByText('100%')).toBeInTheDocument();
  const contrasts = screen.getByRole('table',{name:/متوسط الفروق/});
  expect(contrasts).toHaveTextContent('المقارنة وصفية');
  expect(screen.getByText(/لم يُتحقّق من استخدام الأجهزة/)).toBeVisible();
  expect(Array.from(contrasts.querySelectorAll('tbody tr:first-child td'), cell => cell.textContent)).toEqual(['-10','5','15']);
  expect(screen.getByText(/تتطلب مراجعة المهندس/)).toBeInTheDocument();
  expect(screen.getByText(/البداية · 5 كجم/)).toBeInTheDocument();
  expect(screen.getByText('lab-17')).toBeInTheDocument();
  expect(screen.getByText('pump-v2')).toBeInTheDocument();
  const rows = screen.getByRole('table',{name:/الهامش الدفتري/}).querySelectorAll('tbody tr');
  expect(Array.from(rows[0].children, cell => cell.textContent)).toEqual(['YER','9007199254740993.11','9007199254740993.11','0.00']);
  expect(Array.from(rows[1].children, cell => cell.textContent)).toEqual(['USD','—','8.20','—']);
});

it('explains a blocked cohort without claiming an effect or inventing a rate', async () => {
  const network = {...cohort.network,recommended_fields:0,accepted_fields:0,observed_fields:0,adoption_rate:null};
  const comparison = {...cohort.comparison,status:'blocked',reason:'insufficient_replication',matched_pairs:{B:0,C:0},metrics:{}};
  vi.spyOn(kongApi,'get').mockResolvedValue({data:{...report,cohort:{...cohort,network,comparison}}});
  render(panel);
  inspect();
  expect(await screen.findByText(/المقارنة معلّقة/)).toHaveTextContent('لم يكتمل الحد الأدنى');
  expect(screen.getByText(/نسبة التنفيذ/)).toHaveTextContent('—');
  expect(screen.queryByText('C − B')).toBeNull();
});

it.each(['manager','agronomist'])('hides owner data for %s even if present in the response', async role => {
  login('t1',16,role);
  vi.spyOn(kongApi,'get').mockResolvedValue({data:ownerView});
  render(panel);
  inspect();
  await screen.findByRole('table');
  for (const label of ['farm180','lab-17','pump-v2','USD']) expect(screen.queryByText(label)).toBeNull();
});

it.each([
  {cohort:{...cohort,comparison:{...cohort.comparison,causal_claim:true}}},
  {cohort:{...cohort,comparison:{...cohort.comparison,sensitivity}}},
  {cohort:{...cohort,comparison:{...cohort.comparison,exposure_status:'attested',sensitivity:{}}}},
  {impact:{...report.impact,owner_economics:{...economics,emissions:{...emissions,covered_total_kg_co2e:8}}}},
  {impact:{...report.impact,owner_economics:{...economics,task_bookings:[{...economics.task_bookings[1],booked_return_on_cost_pct:'12.0000'}]}}},
  {cohort:{...cohort,comparison:{...cohort.comparison,matched_pairs:{B:3,C:2}}}},
  {cohort:{...cohort,network:{...cohort.network,adoption_rate:0.5}}},
  {seasonal_plan:{...plan,requires_agronomist_review:false}},
  {seasonal_plan:{...plan,balances:[{...balance,product_kg_ha:99}]}},
  {impact:{...report.impact,owner_economics:{...economics,causal_attribution:true}}},
  {impact:{...report.impact,owner_economics:{...economics,task_bookings:[{...economics.task_bookings[1],booked_margin:'0'}]}}},
])('rejects inconsistent owner evidence %#', async patch => {
  vi.spyOn(kongApi,'get').mockResolvedValue({data:{...ownerView,...patch}});
  render(panel);
  inspect();
  await screen.findByRole('alert');
  expect(screen.queryByRole('table')).toBeNull();
});

it('shows attested sensitivity and attributed emissions separately from field totals', async () => {
  const comparison = {...cohort.comparison,exposure_status:'attested',sensitivity};
  const evidence = {...economics,emissions,task_bookings:[{...economics.task_bookings[0],booked_return_on_cost_pct:'0.0000'}]};
  vi.spyOn(kongApi,'get').mockResolvedValue({data:{...ownerView,cohort:{...cohort,comparison},
    impact:{...report.impact,owner_economics:evidence}}});
  render(panel);
  inspect();
  fireEvent.click(await screen.findByText(/تحليل الحساسية/));
  expect(screen.getByText(/10 … 17/)).toBeVisible();
  expect(screen.getByText(/YER 0.0000%/)).toBeVisible();
  expect(screen.getByText(/المجموع التقديري للمصادر المسجّلة 7/)).toBeVisible();
});

it('binds a voluntary exposure reference to the eligible arm', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce({data:{...report,reviewable_arm:'C'}})
    .mockResolvedValue({data:{...report,revision:4,review_status:'reviewed',can_review:false,
      events:[...report.events,{revision:4,kind:'review',event_id:'e-3',recorded_at:'2026-03-21T12:00:00Z'}]}});
  const post = vi.spyOn(kongApi,'post').mockImplementation(async (_url, body: any) => ({
    data:{event_id:body.event_id,revision:4,replayed:false},
  }));
  render(panel);
  inspect();
  fireEvent.change(await screen.findByLabelText(/مرجع شهادة/),{target:{value:' receipt '}});
  enter('تم التحقق');
  fireEvent.click(screen.getByText('تسجيل إتمام المراجعة'));
  await screen.findByText(/الإصدار 4/);
  expect(post.mock.calls[0][1]).toMatchObject({extension:{exposure_arm:'C',exposure_ref:'receipt'}});
});

it('distinguishes a measured zero on the grid from unreported diesel and fertilizer', async () => {
  const gridOnly = {...emissions,diesel_kg_co2e:null,fertilizer_kg_co2e:null,grid_kg_co2e:0,
    matched_activities:0,covered_total_kg_co2e:0};
  vi.spyOn(kongApi,'get').mockResolvedValue({data:{...ownerView,
    impact:{...report.impact,owner_economics:{...economics,emissions:gridOnly}}}});
  render(panel);
  inspect();
  expect(await screen.findByText(/الديزل — · الأسمدة — · كهرباء الضخ 0/)).toBeVisible();
});
