import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { useFieldContextStore } from '../hooks/useFieldContext';
import { STORAGE_KEYS } from '../lib/authStorage';
import { kongApi } from '../services/api/client';
import IrrigationWaterPage from './IrrigationWaterPage';

vi.mock('../hooks/useApi', () => ({
  useWaterAnalysis: () => ({mutate: vi.fn(), isPending: false}),
  useFields: () => ({data:{fields:[{field_id:'f1',name:'North'}, {field_id:'f2',name:'South'}]}}),
}));

const source = {
  water_source_id: '99d78141-ef0e-445d-9ca9-38812f61dd2e', name: 'Well 17', source_type: 'well',
  project_farm_id: 'farm-A', maximum_allowed_ec_ds_m: '3.0', scope_digest: 'a'.repeat(64),
  affected_fields: [{field_id:'f1', name:'North', farm_id:'farm-A'}, {field_id:'f2', name:'South', farm_id:'farm-B'}],
};
const options = {tenant_id:'tenant', actor_id:'17', field_id:'f1', sources:[source]};
const at = '2024-02-11T08:55';
const sample = {quality:'measured', sampled_at:new Date(at).toISOString(), ec_ds_m:'4.2', ph:'0'};
const body = {field_id:'f1', expected_scope_digest:source.scope_digest, ec_unit:'dS/m', above_limit:true, sample};
const receipt = {
  sample_id:'13fbee85-ed71-4d3a-ba70-84ac2e1f641a', field_id:'f1', water_source_id:source.water_source_id,
  scope_digest:source.scope_digest, above_limit:true, decision_grade:false, pending_second_approval:false,
  quality:sample.quality, sampled_at:sample.sampled_at, observed:['ec_ds_m','ph'],
};
const auth = JSON.stringify(['tenant','17']);
const login = (role='manager', tenant = 'tenant', id=17) => {
  const user = {id, email:'u@example.com', role, tenant_id:tenant};
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  sessionStorage.setItem(STORAGE_KEYS.accessToken, 'sample');
  sessionStorage.setItem(STORAGE_KEYS.tenantId, tenant);
  useAuthStore.setState({user,tenantId:tenant,token:'sample',isAuthenticated:true,isDemoMode:false});
};
beforeEach(() => {login();});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  useFieldContextStore.setState(useFieldContextStore.getInitialState());
  sessionStorage.clear();
});

const change = (name: RegExp, value: string) => fireEvent.change(screen.getByLabelText(name), {target:{value}});
const button = (name: RegExp) => screen.getByRole('button', {name});
const review = () => fireEvent.click(button(/مراجعة العينة/));
const submit = () => {
  fireEvent.click(screen.getByRole('checkbox'));
  fireEvent.click(button(/تأكيد تسجيل/));
};
const field = /حقل مصدر العينة/;
const sourceLabel = /مصدر الري المرتبط/;
const ec = /التوصيلية EC/;
function open() {
  render(<IrrigationWaterPage/>);
  fireEvent.click(button(/تسجيل قياس أولي/));
  change(field, 'f1');
}
async function prepare() {
  open();
  await screen.findByLabelText(sourceLabel);
  change(sourceLabel, source.water_source_id);
  change(/وقت أخذ العينة/, at);
  change(ec, '٤٫٢');
  change(/الأس الهيدروجيني pH/, '٠');
}

it('reviews a shared source, warns before a preventive stop, preserves zero and retries the same keyed request', async () => {
  const get = vi.spyOn(kongApi,'get').mockResolvedValueOnce({status:200, data:options});
  const post = vi.spyOn(kongApi,'post').mockRejectedValueOnce(new Error('timeout'))
    .mockResolvedValueOnce({status:201, data:receipt});
  await prepare();
  expect(get).toHaveBeenCalledWith('/api/v1/fields/f1/water-ledger', expect.objectContaining({
    params:{view:'measurement_sources'}, expectedAuthScope:auth, signal:expect.any(AbortSignal),
  }));
  expect(screen.getByText('farm-B')).toBeVisible();
  review();
  expect(screen.getByText(/تتجاوز التوصيلية/)).toBeVisible();
  expect(button(/تأكيد تسجيل/)).toBeDisabled();
  expect(post).not.toHaveBeenCalled();
  submit();
  fireEvent.click(await screen.findByRole('button', {name:/إعادة الطلب نفسه/}));
  expect(await screen.findByText(receipt.sample_id)).toBeVisible();
  expect(post).toHaveBeenCalledTimes(2);
  const headers = post.mock.calls[0][2]?.headers;
  expect(headers?.['Idempotency-Key']).toMatch(/^[a-f\d-]{36}$/);
  for (const call of post.mock.calls) {
    expect(call).toEqual([`/api/v1/irrigation/water-sources/${source.water_source_id}/quality-samples`, body,
      expect.objectContaining({headers,expectedAuthScope:auth,signal:expect.any(AbortSignal)})]);
  }
  expect(screen.queryByRole('checkbox')).toBeNull();
});

it('edits remove confirmation and an absent EC is not sent as a zero', async () => {
  login('agronomist');
  vi.spyOn(kongApi,'get').mockResolvedValueOnce({status:200,data:options});
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce({status:201,
    data:{...receipt, above_limit:false, observed:['ph']}});
  await prepare();
  change(ec,'٤ mg/L');
  expect(button(/مراجعة العينة/)).toBeDisabled();
  change(ec,'٤');
  review();
  fireEvent.click(screen.getByRole('checkbox'));
  fireEvent.click(button(/تعديل القراءات/));
  change(ec,'');
  review();
  expect(screen.queryByText(/تتجاوز التوصيلية/)).toBeNull();
  expect(button(/تأكيد تسجيل/)).toBeDisabled();
  submit();
  expect(await screen.findByText(receipt.sample_id)).toBeVisible();
  expect(post.mock.calls[0][1]).toEqual({...body, above_limit:false,
    sample:{quality:'measured', sampled_at:sample.sampled_at, ph:'0'}});
});

it.each(['viewer', 'worker', 'unknown'])('does not mount the recorder for %s', role => {
  login(role);
  const get = vi.spyOn(kongApi, 'get');
  render(<IrrigationWaterPage/>);
  expect(screen.queryByText(/تسجيل قياس أولي/)).toBeNull();
  expect(get).not.toHaveBeenCalled();
});

it.each([
  {...options,actor_id:'18'}, {...options,tenant_id:'other'}, {...options,field_id:'f2'},
  {...options,sources:[source, source]}, {...options,sources:[{...source,affected_fields:[]}]},
  {...options,sources:[{...source,maximum_allowed_ec_ds_m:'NaN'}]},
  {...options,sources:[{...source,scope_digest:''}]}, {field_id:'f1',entries:[]},
])('rejects mismatched, ambiguous and legacy source lists %#', async data => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce({status:200,data});
  open();
  expect(await screen.findByText(/تعذّر التحقق من مصادر/)).toBeVisible();
  expect(screen.queryByLabelText(sourceLabel)).toBeNull();
});

it('abandons a late source list on field change without choosing a fallback', async () => {
  let settle!: (response: {status:number; data:typeof options}) => void;
  const get = vi.spyOn(kongApi,'get').mockImplementationOnce(() => new Promise(resolve => {settle=resolve;}))
    .mockResolvedValueOnce({status:200,data:{...options,field_id:'f2',sources:[]}});
  open();
  change(field,'f2');
  expect(await screen.findByText(/لا توجد مصادر/)).toBeVisible();
  expect(get.mock.calls[0][1]?.signal?.aborted).toBe(true);
  await act(async () => settle({status:200,data:options}));
  expect(screen.queryByLabelText(sourceLabel)).toBeNull();
});

it('prevents duplicate confirmation and suppresses late responses after an account switch', async () => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce({status:200,data:options});
  let settle!: (response: {status:number; data:typeof receipt}) => void;
  const post = vi.spyOn(kongApi,'post').mockImplementationOnce(() => new Promise(resolve => {settle=resolve;}));
  await prepare();
  review();
  submit();
  fireEvent.click(button(/تأكيد تسجيل/));
  expect(post).toHaveBeenCalledTimes(1);
  act(() => login('owner','other',22));
  expect(post.mock.calls[0][2]?.signal?.aborted).toBe(true);
  await act(async () => settle({status:201,data:receipt}));
  expect(screen.queryByText(receipt.sample_id)).toBeNull();
  expect(screen.queryByLabelText(sourceLabel)).toBeNull();
});

it.each([
  [409, null, /تغيّر نطاق/], [403, null, /صلاحية التسجيل/], [422, null, /رفض الخادم/],
  [201, {...receipt,decision_grade:true}, /تعذّر التأكد/],
  [201, {...receipt,above_limit:false}, /تعذّر التأكد/],
  [201, {...receipt,observed:['ec_ds_m']}, /تعذّر التأكد/],
  [201, {...receipt,scope_digest:'f'.repeat(64)}, /تعذّر التأكد/],
  [201, {...receipt,water_source_id:receipt.sample_id}, /تعذّر التأكد/],
] as const)('does not report a mismatching or refused receipt as saved %#', async (status,data,message) => {
  vi.spyOn(kongApi,'get').mockResolvedValueOnce({status:200,data:options});
  vi.spyOn(kongApi,'post').mockResolvedValueOnce({status,data});
  await prepare();
  review();
  submit();
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.queryByText(receipt.sample_id)).toBeNull();
  expect(screen.queryByRole('button',{name:/تأكيد تسجيل/})).toBeNull();
});
