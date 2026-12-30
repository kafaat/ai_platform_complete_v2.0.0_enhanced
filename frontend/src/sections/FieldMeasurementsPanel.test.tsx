import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { STORAGE_KEYS } from '../lib/authStorage';
import { kongApi } from '../services/api/client';
import type { Definition, MeasurementCommand } from '../services/api/fieldMeasurements';
import FieldWorkspaceRouteShell from './FieldWorkspaceRouteShell';

vi.mock('../hooks/useSelectedField', () => ({useSelectedField: () => ({fieldId: 'not-the-route'})}));
vi.mock('./FieldWorkspaceMapCard', () => ({default: () => null}));
vi.mock('./FieldWorkspaceImageryPanel', () => ({default: () => null}));
vi.mock('./FieldWorkspaceIrrigationPanel', () => ({default: () => null}));
vi.mock('./FieldWorkspaceRecommendationsPanel', () => ({default: () => null}));

const temperature: Definition = {
  code: 'C1', name_ar: 'حرارة الهواء', unit: '°C', group: 'climate', usage: 'field',
  ground_truth: 'محطة معايرة', source: 'محطة', max_age_seconds: 86400, derived_from: null,
  components: [{key:'min', label_ar:'الصغرى', unit:'°C', kind:'number', min:-20, max:60},
    {key:'max', label_ar:'العظمى', unit:'°C', kind:'number', min:-20, max:60}],
};
const range: Definition = {...temperature, code:'C7', name_ar:'التباين الحراري', derived_from:'C1',
  components:[{key:'value', label_ar:'التباين',kind:'number',unit:'°C'}]};
const power: Definition = {...temperature, code:'I6', name_ar:'طاقة الري', unit:'category', group:'irrigation',
  components:[{key:'value',label_ar:'المصدر',unit:'category',kind:'choice',choices:[{value:'solar', label_ar:'شمسي'}]}]};
const missing = {mode:'auto', status:'missing', automatic_supported:true, automatic_status:'missing',
  source:null, source_ref:null, values:null, observed_at:null};
const facts = {C1:{...missing,automatic_status:'stale'}, C7:missing,
  I6:{...missing,automatic_status:'unsupported',automatic_supported:false}};
const workspace = {
  field_id:'f1', actor_id:'17', tenant_id:'tenant', season_id:'s1', scope_digest:'a'.repeat(64),
  can_configure:true, can_submit:true, can_review:true, reviewable_codes:['C1'],
  catalog:[temperature,range,power], stored:{}, facts,
};
const at = new Date(Date.now() - 240_000);
const local = new Date(at.getTime() - at.getTimezoneOffset() * 60000).toISOString().slice(0,16);
const reading = {
  id:'07601ef0-7488-4a00-8c5f-04e786fa7132', values:{min:0,max:25.5}, observed_at:new Date(local).toISOString(),
  evidence_ref:'محطة-٧', status:'pending', submitted_by:'17', reviewed_by:null, review_note:null,
};
function pending(user = '17') {
  const row = {...reading,submitted_by:user};
  return {C1:{mode:'auto',pending:row,approved:null,latest:row}};
}
const auth = JSON.stringify(['tenant', '17']);
const ok = (data: unknown) => ({status:200,data});
const receipt = async (_: string, body?: unknown) => {
  const {request_id,action,code} = (body as {measurement:MeasurementCommand}).measurement;
  return ok({request_id,action,code});
};

function login(id = 17) {
  const user = {id, email:'ops@example.org', tenant_id:'tenant',role:'manager'};
  sessionStorage.setItem(STORAGE_KEYS.user,JSON.stringify(user));
  sessionStorage.setItem(STORAGE_KEYS.accessToken,'test-token');
  sessionStorage.setItem(STORAGE_KEYS.tenantId,user.tenant_id);
  useAuthStore.setState({user,token:'test-token',tenantId:user.tenant_id,isAuthenticated:true,isDemoMode:false});
}
beforeEach(() => {login();});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});

const change = (name: RegExp, value: string) => fireEvent.change(screen.getByLabelText(name),{target:{value}});
const click = (name: RegExp) => fireEvent.click(screen.getByRole('button',{name}));
function Navigation() {
  const navigate = useNavigate();
  return <button onClick={() => navigate('/fields/f2/workspace?tab=measurements')}>field2</button>;
}
function mount(extra = '') {
  const client = new QueryClient();
  render(<QueryClientProvider client={client}>
    <MemoryRouter initialEntries={['/fields/f1/workspace?tab=measurements'+extra]}>
      <Navigation/>
      <Routes><Route path="/fields/:fieldId/workspace" element={<FieldWorkspaceRouteShell/>}/></Routes>
    </MemoryRouter>
  </QueryClientProvider>);
  return client;
}

it('opens the actual tab, sends a scoped manual fallback and retries a lost receipt with the same command', async () => {
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok(workspace))
    .mockResolvedValueOnce(ok({...workspace,stored:pending()}));
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce(ok({queued:true})).mockImplementationOnce(receipt);
  const client = mount();
  const key = ['field-recommendations','tenant','f1'];
  client.setQueryData(key,{});
  expect(screen.getByRole('button',{name:'القياسات الزراعية'})).toHaveAttribute('aria-current','page');
  expect(await screen.findByText(/انتهت صلاحية القراءة/)).toBeVisible();
  expect(get).toHaveBeenCalledWith('/api/v1/fields/f1/workspace',expect.objectContaining({
    params:{section:'measurements'}, expectedAuthScope:auth, signal:expect.any(AbortSignal),
  }));
  change(/الصغرى/,'٣٠');
  change(/العظمى/,'٢٥٫٥');
  change(/وقت القياس/ ,local);
  change(/مرجع القياس/,'محطة-٧');
  click(/إرسال للمراجعة/);
  expect(screen.getByText(/يجب ألّا تتجاوز/)).toBeVisible();
  expect(post).not.toHaveBeenCalled();
  change(/الصغرى/,'٠');
  click(/إرسال للمراجعة/);
  fireEvent.click(await screen.findByRole('button',{name:'إعادة الطلب نفسه'}));
  expect(await screen.findByText(/قراءة يدوية بانتظار المراجعة/)).toBeVisible();
  expect(screen.queryByRole('form',{name:'مراجعة مستقلة'})).toBeNull();
  expect(screen.queryByRole('form',{name:'إدخال يدوي'})).toBeNull();
  expect(client.getQueryState(key)?.isInvalidated).toBe(true);
  expect(post).toHaveBeenCalledTimes(2);
  expect(post.mock.calls[0][1]).toEqual(post.mock.calls[1][1]);
  expect(post.mock.calls[0]).toEqual(['/api/v1/observations',{measurement:{
    request_id:expect.stringMatching(/^[0-9a-f-]{36}$/),field_id:'f1',season_id:'s1',scope_digest:workspace.scope_digest,
    code:'C1',action:'submit',values:reading.values,evidence_ref:reading.evidence_ref,observed_at:reading.observed_at,
  }},expect.objectContaining({expectedAuthScope:auth,signal:expect.any(AbortSignal)})]);
});

it('changes mode independently and displays a disabled reading without accepting manual edits', async () => {
  const stored = {C1:{mode:'disabled',approved:null,pending:null,latest:null}};
  const next = {...workspace,stored,facts:{...facts,C1:{...missing,mode:'disabled',status:'disabled',automatic_status:'disabled'}}};
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok(workspace)).mockResolvedValueOnce(ok(next));
  const post = vi.spyOn(kongApi,'post').mockImplementationOnce(receipt);
  mount();
  await screen.findByLabelText(/طريقة الحصول/);
  change(/طريقة الحصول/,'disabled');
  click(/حفظ الإعداد/);
  expect(await screen.findByText(/حالة القياس · معطّل/)).toBeVisible();
  expect(post.mock.calls[0][1]).toMatchObject({measurement:{code:'C1',action:'configure',mode:'disabled'}});
  expect(screen.queryByRole('form',{name:'إدخال يدوي'})).toBeNull();
});

it('distinguishes calculated outputs, authoritative inputs and an unconnected tool with a typed choice', async () => {
  const info = {status:'available', automatic_status:'available', source:'auto',
    source_ref:'station:7',values:reading.values,observed_at:reading.observed_at};
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok({...workspace,facts:{...facts,
    C1:{...missing,...info}, C7:{...missing,...info,source:'derived',values:{value:25.5},source_ref:'C7:abc'},
  }}));
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce({status:409,data:{}});
  mount();
  expect(await screen.findByText('قراءة آلية')).toBeVisible();
  click(/C7/);
  expect(screen.getByText('C7:abc')).toBeVisible();
  expect(screen.queryByRole('form',{name:'إدخال يدوي'})).toBeNull();
  expect(screen.queryByRole('option',{name:'يدوي معتمد فقط'})).toBeNull();
  click(/انتقل إلى المدخل/);
  expect(screen.getByText('station:7')).toBeVisible();
  change(/بحث في القياسات/,'I6');
  expect(screen.getByText(/لا يوجد ربط آلي/)).toBeVisible();
  change(/^المصدر$/,'solar');
  change(/وقت القياس/,local);
  change(/مرجع القياس/,'X-123');
  click(/إرسال للمراجعة/);
  expect(await screen.findByText(/تغيّر الموسم أو سجل/)).toBeVisible();
  expect(post.mock.calls[0][1]).toMatchObject({measurement:{action:'submit',code:'I6',values:{value:'solar'}}});
  expect(screen.getByRole('button',{name:'إرسال للمراجعة'})).toBeDisabled();
});

it.each(['approved','rejected'])('binds independent review %s to the pending ID and requires a reason',async decision => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok({...workspace,stored:pending('19')}))
    .mockResolvedValueOnce(ok(workspace));
  const post = vi.spyOn(kongApi,'post').mockImplementationOnce(receipt);
  mount();
  await screen.findByRole('form',{name:'مراجعة مستقلة'});
  change(/تصفية القياسات/,'pending');
  expect(screen.queryByRole('button',{name:/C7/})).toBeNull();
  change(/القرار بعد التحقق/,decision);
  expect(screen.getByRole('button',{name:/تأكيد قرار/})).toBeDisabled();
  change(/سبب قرار/,'راجعنا جهاز المحطة');
  click(/تأكيد قرار/);
  expect(await screen.findByText(/سُجّل قرار/)).toBeVisible();
  expect(post.mock.calls[0][1]).toMatchObject({measurement:{
    action:'review',code:'C1',reading_id:reading.id,decision,review_note:'راجعنا جهاز المحطة',
  }});
});

it('keeps valid tools when another fact is malformed and enforces read and specialty restrictions',async () => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok({...workspace,can_configure:false,can_submit:false,
    stored:pending('19'), reviewable_codes:['I6'], facts:{...facts,C7:{status:'available',values:null}}}));
  mount();
  expect(await screen.findByText(/تعذّر التحقق من بعض القياسات/)).toBeVisible();
  expect(screen.getByText(/قراءة يدوية بانتظار المراجعة/)).toBeVisible();
  expect(screen.queryByRole('form')).toBeNull();
  click(/I6/);
  expect(screen.queryByRole('form')).toBeNull();
});

it('requires the live active season and validates tenant, actor and field before showing controls',async () => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok(workspace)).mockResolvedValueOnce(ok({...workspace,season_id:null}))
    .mockResolvedValueOnce(ok({...workspace,field_id:'f2',tenant_id:'other'}));
  mount('&season_id=old');
  const link = await screen.findByRole('link',{name:/فتح قياسات الموسم/});
  expect(link.getAttribute('href')).toBe('/fields/f1/workspace?tab=measurements&season_id=s1');
  expect(screen.queryByRole('form')).toBeNull();
  fireEvent.click(link);
  expect(await screen.findByText(/يلزم موسم نشط/)).toBeVisible();
  click(/field2/);
  expect(await screen.findByText(/تعذّر التحقق من قياسات الحقل/)).toBeVisible();
  expect(screen.queryByRole('form')).toBeNull();
});

it('drops unsent values on a field switch and a late old-login response after a role or actor switch',async () => {
  let finish: (r: ReturnType<typeof ok>) => void = () => undefined;
  const late = new Promise<ReturnType<typeof ok>>(resolve => {finish = resolve;});
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok(workspace))
    .mockReturnValueOnce(late).mockResolvedValueOnce(ok({...workspace,field_id:'f2',actor_id:'18'}));
  mount();
  await screen.findByLabelText(/الصغرى/);
  change(/مرجع القياس/,'private-1');
  click(/field2/);
  await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
  expect(screen.queryByDisplayValue('private-1')).toBeNull();
  act(() => login(18));
  await screen.findByLabelText(/الصغرى/);
  expect(get.mock.calls[1][1]?.signal?.aborted).toBe(true);
  await act(async () => finish(ok({...workspace,field_id:'f2',stored:pending('other')})));
  expect(screen.queryByRole('form',{name:'مراجعة مستقلة'})).toBeNull();
  expect(screen.getByLabelText(/مرجع القياس/)).toHaveValue('');
});

it.each([
  ['auto',null], ['manual',null], ['manual','auto'], ['auto','auto'],
])('manual-only channel with fact mode %s and stored mode %s displays no automatic option', async (mode, storedMode) => {
  const stored = storedMode ? {I6:{mode:storedMode,approved:null,pending:null,latest:null}} : {};
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok({...workspace,stored,facts:{...facts,I6:{...facts.I6,mode}}}));
  mount('&measurement=I6');
  expect(await screen.findByText(/الإعداد الحالي · يدوي معتمد فقط/)).toBeVisible();
  const field = screen.getByLabelText(/طريقة الحصول/) as HTMLSelectElement;
  expect(field.value).toBe('manual');
  expect(Array.from(field.options, o => o.value)).toEqual(['manual','disabled']);
  expect(screen.getByText(/لا يوجد ربط آلي لهذا القياس.*إدخال يدوي موثّق/)).toBeVisible();
  expect(screen.queryByText(/للقياس الآلي الصالح الأولوية/)).toBeNull();
  expect(screen.getByRole('form',{name:'إدخال يدوي'})).toBeVisible();
});

it('manual-only channel can be re-enabled from disabled without an unsupported auto request', async () => {
  const stored = {I6:{mode:'disabled',approved:null,pending:null,latest:null}};
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok({...workspace,stored,
    facts:{...facts,I6:{...facts.I6,mode:'disabled',status:'disabled'}}})).mockResolvedValueOnce(ok(workspace));
  const post = vi.spyOn(kongApi,'post').mockImplementationOnce(receipt);
  mount('&measurement=I6');
  expect(await screen.findByText(/الإعداد الحالي · معطّل/)).toBeVisible();
  expect(screen.queryByRole('form',{name:'إدخال يدوي'})).toBeNull();
  change(/طريقة الحصول/,'manual');
  click(/حفظ الإعداد/);
  expect(await screen.findByText(/الإعداد الحالي · يدوي معتمد فقط/)).toBeVisible();
  expect(post.mock.calls[0][1]).toMatchObject({measurement:{code:'I6',action:'configure',mode:'manual'}});
});

it('manual-only channel cannot present an unsupported automatic reading as verified', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce(ok({...workspace,facts:{...facts,
    I6:{...facts.I6,source:'auto',status:'available',source_ref:'false-auto',observed_at:reading.observed_at,values:{value:'solar'}}}}));
  mount();
  expect(await screen.findByText(/تعذّر التحقق من بعض القياسات/)).toBeVisible();
  expect(screen.queryByRole('button',{name:/I6/})).toBeNull();
  expect(screen.getByRole('button',{name:/C1/})).toBeVisible();
});
