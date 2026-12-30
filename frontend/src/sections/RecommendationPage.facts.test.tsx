import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { STORAGE_KEYS } from '../lib/authStorage';
import { kongApi } from '../services/api/client';
import FieldMeasurementsPanel from './FieldMeasurementsPanel';
import { UnifiedRecommendations } from './RecommendationPage';

const season = {field_id:'A', season_id:'s1', status:'active'};
const row = {source:'auto',unit:'%',values:{value:0},observed_at:'2026-01-01T00:00:00Z'};
const facts = {
  schema:'field_facts.v1',field_id:'A',season_id:'s1',facts_id:'a'.repeat(64),
  observed:{C6:row,O1:{...row,source:'owner'},C1:{...row,source:'manual'},C7:{...row,source:'derived'}},
  withheld:{C2:'stale'}, missing:['C2','S3','I3','L3','P1'], blocking:['S3','I3','L3'], context_only:['FK1'],
};
const recommendations = {
  field_id:'A',season_id:'s1',field_facts:facts,
  recommendations:[{category:'yield',priority:'low',title_ar:'استعدّ للحصاد',detail_ar:'راجع الحقل',source:'farm'}],
  engine_results:[{id:'disease',status:'missing_data',missing:['humidity_pct']}],
};
const definition = {name_ar:'الحرارة',code:'C1',group:'climate',usage:'field',source:'محطة',unit:'°C',
  ground_truth:'معايرة',max_age_seconds:86400,derived_from:null,
  components:[{key:'value',kind:'number',label_ar:'قراءة المحطة',unit:'°C'}]};
const missing = {mode:'auto',status:'missing',automatic_supported:true,automatic_status:'missing'};
const workspace = {
  field_id:'A',tenant_id:'tenant',actor_id:'17',season_id:'s1',scope_digest:'a'.repeat(64),
  can_submit:true,can_review:false,can_configure:false,reviewable_codes:[],stored:{},
  catalog:[definition,{...definition,name_ar:'الرطوبة النسبية',code:'C2',unit:'%'}],
  facts:{C1:missing,C2:missing},
};

beforeEach(() => {
  const user = {id:17,email:'user@example.com',tenant_id:'tenant',role:'owner'};
  sessionStorage.setItem(STORAGE_KEYS.accessToken,'login');
  sessionStorage.setItem(STORAGE_KEYS.tenantId,user.tenant_id);
  sessionStorage.setItem(STORAGE_KEYS.user,JSON.stringify(user));
  useAuthStore.setState({user,token:'login',tenantId:user.tenant_id,isAuthenticated:true,isDemoMode:false});
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  useAuthStore.setState(useAuthStore.getInitialState());
});
function mount(response: object) {
  const get = vi.spyOn(kongApi,'get').mockImplementation(async path => {
    if (path.endsWith('/seasons')) return {data:[season],status:200};
    if (path.endsWith('/workspace')) return {data:workspace,status:200};
    return response;
  });
  render(<QueryClientProvider client={new QueryClient()}>
    <MemoryRouter><Routes>
      <Route path="/" element={<UnifiedRecommendations fieldId="A"/>}/>
      <Route path="/fields/A/workspace" element={<FieldMeasurementsPanel fieldId="A" seasonId="s1"/>}/>
    </Routes></MemoryRouter>
  </QueryClientProvider>);
  return get;
}

it('summarizes the existing response and opens C2 directly without treating a safety record as a manual input',async () => {
  const get = mount({status:200,data:recommendations});
  expect(await screen.findByText('استعدّ للحصاد')).toBeVisible();
  expect(screen.getByText(/سجلات متخصصة 1 · آلية 1 · يدوية معتمدة 1 · محسوبة 1/)).toBeVisible();
  expect(screen.getByText(/مدخلات ناقصة 5 · للسياق فقط 1/)).toBeVisible();
  expect(screen.getByText(/ملوحة التربة.*S3.*ملوحة مياه الري.*I3.*فترة أمان المبيد.*L3/)).toBeVisible();
  expect(screen.getByText(/تستمر المحرّكات/)).toBeVisible();
  expect(get).toHaveBeenCalledTimes(2);
  const link = screen.getByRole('link',{name:/الرطوبة النسبية/});
  expect(link.getAttribute('href')).toBe('/fields/A/workspace?tab=measurements&season_id=s1&measurement=C2');
  fireEvent.click(link);
  const selected = await screen.findByRole('button',{name:/C2.*الرطوبة/});
  expect(selected).toHaveAttribute('aria-current','true');
});

it.each([{field_id:'B'},{season_id:'other'},{facts_id:'bad'},{observed:{C1:{...row,source:'invented'}}}])(
  'contains bad evidence %j without suppressing independent recommendations',async bad => {
    mount({status:200,data:{...recommendations,field_facts:{...facts,...bad}}});
    expect(await screen.findByText(/تعذّر التحقّق من ملخص/)).toBeVisible();
    expect(screen.getByText('استعدّ للحصاد')).toBeVisible();
    expect(screen.queryByRole('link')).toBeNull();
  },
);

it('drops summary and workspace link when the authenticated session ends',async () => {
  mount({status:200,data:{...recommendations,engine_results:[],recommendations:[]}});
  expect(await screen.findByText('مصادر بيانات التوصية')).toBeVisible();
  expect(screen.getByRole('link')).toHaveAttribute('href','/fields/A/workspace?tab=measurements&season_id=s1');
  act(() => useAuthStore.setState({isAuthenticated:false,token:null}));
  expect(screen.queryByText('مصادر بيانات التوصية')).toBeNull();
  expect(screen.queryByRole('link')).toBeNull();
});

it('provides a scoped link when no engine has sufficient inputs, without inventing counts',async () => {
  mount({status:503,data:{},headers:{'x-recommendation-reason':'insufficient_inputs'}});
  expect(await screen.findByRole('link',{name:'مراجعة قياسات الموسم النشط'})).toHaveAttribute(
    'href','/fields/A/workspace?tab=measurements&season_id=s1');
  expect(screen.queryByText('مصادر بيانات التوصية')).toBeNull();
});
