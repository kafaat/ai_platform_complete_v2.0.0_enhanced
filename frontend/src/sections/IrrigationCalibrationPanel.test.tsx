import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { useFieldContextStore } from '../hooks/useFieldContext';
import { STORAGE_KEYS } from '../lib/authStorage';
import { kongApi } from '../services/api/client';
import CalibrationPage from './CalibrationPage';

const season = {
  tenant_id: 'A', field_id: 'field-1', season_id: 'summer', crops: ['wheat'], status: 'active',
  sowing_date: '2026-01-01', irrigation_type: 'drip', cultivar: null,
};
let rows = [season];
vi.mock('../hooks/useApi', () => ({
  useCalibration: () => ({ isError: true, refetch: vi.fn() }),
  useFields: () => ({data: {fields: [{field_id: 'field-1', name: 'الأول'}, {field_id: 'other', name: 'الثاني'}]}}),
  useSeasons: () => ({data: rows}),
}));

const localDate = '2099-03-05T08:35';
const until = new Date(localDate).toISOString();
const endpoint = '/api/v1/calibration/fields/field-1/irrigation-raw';
const evidence = {evidence_ref: 'trial-7', evidence_sha256: 'f'.repeat(64)};
const change = {action: 'activate', ...evidence, raw_fraction: 0.46, valid_until: until};
const preview = {
  ...season, actor_id: '17', mode: 'preview', action: 'activate', stage: 'initial', region: 'ibb', farm_id: 'farm',
  crop: 'wheat', current_fraction: null, current_until: null, raw_fraction: 0.46, valid_until: until, unchanged: false,
  effect: {takes_effect: null, reason: 'no_water_ledger'}, scope_digest: 'a'.repeat(64), internal_notes: 'PRIVATE',
};
const confirm = {...preview, mode: 'confirmed', version: '1'};
const login = (role = 'owner', tenant = 'A', id = 17) => {
  const user = { id, email: 'user'+id+'@example.test', role, tenant_id: tenant };
  sessionStorage.setItem(STORAGE_KEYS.accessToken, 'sample');
  sessionStorage.setItem(STORAGE_KEYS.tenantId, tenant);
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  useAuthStore.setState({ user, tenantId:tenant, token:'sample', isAuthenticated:true, isDemoMode:false });
};
beforeEach(() => { login(); rows = [season]; });
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  useFieldContextStore.setState(useFieldContextStore.getInitialState());
  sessionStorage.clear();
});
const edit = (name: RegExp, value: string) => fireEvent.change(screen.getByLabelText(name), {target:{value}});
function open() {
  const view = render(<CalibrationPage/>);
  fireEvent.click(screen.getByRole('button', {name: /معايرة عتبة/}));
  edit(/حقل المعايرة/, season.field_id);
  return view;
}
function prepare(mode = 'evidence') {
  const view = open();
  edit(/الإجراء/, mode);
  if (mode !== 'review') {
    edit(/مرجع الدليل/, evidence.evidence_ref);
    edit(/بصمة الدليل/, evidence.evidence_sha256);
  }
  if (mode !== 'revoke') edit(/انتهاء التفعيل/, localDate);
  if (mode === 'evidence') edit(/كسر الماء/, '٠٫٤٦');
  return view;
}
const request = () => fireEvent.click(screen.getByRole('button', {name: /معاينة دون حفظ/}));
async function submitConfirm() {
  const button = await screen.findByRole('button', {name:/تأكيد التفعيل|تأكيد الإلغاء/});
  expect(button).toBeDisabled();
  fireEvent.click(screen.getByRole('checkbox'));
  fireEvent.click(button);
}

it('U16 previews without a regional report or balance, then submits only a scoped explicit confirmation', async () => {
  const post = vi.spyOn(kongApi, 'post').mockResolvedValueOnce({status:200, data:preview})
    .mockResolvedValueOnce({status:200, data:confirm});
  prepare();
  expect(post).not.toHaveBeenCalled();
  request();
  expect(await screen.findByText(/لا يوجد رصيد مائي/)).toBeVisible();
  expect(screen.getByText('initial')).toBeVisible();
  expect(screen.queryByText('PRIVATE')).toBeNull();
  expect(post).toHaveBeenCalledTimes(1);
  const body = {change, expected_season_id:season.season_id};
  const config = expect.objectContaining({expectedAuthScope:JSON.stringify(['A','17']), signal:expect.any(AbortSignal)});
  expect(post).toHaveBeenNthCalledWith(1,endpoint,{action:'preview', ...body}, config);
  await submitConfirm();
  expect(await screen.findByText(/سُجّل التغيير/)).toBeVisible();
  expect(post).toHaveBeenNthCalledWith(2,endpoint,{action:'confirm', ...body, expected_scope_digest:preview.scope_digest},config);
  expect(screen.queryByRole('checkbox')).toBeNull();
});

it('checks Arabic ratio bounds, SHA-256 and future validity, invalidates approval on edit', async () => {
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce({status:200,data:preview});
  prepare();
  const button = screen.getByRole('button',{name:/معاينة دون حفظ/});
  edit(/كسر الماء/,'٠٫٨');
  expect(button).toBeDisabled();
  edit(/كسر الماء/,'0.46');
  edit(/بصمة الدليل/,'a');
  expect(button).toBeDisabled();
  edit(/بصمة الدليل/,evidence.evidence_sha256);
  edit(/انتهاء التفعيل/,'2000-03-03T08:40');
  expect(button).toBeDisabled();
  edit(/انتهاء التفعيل/,localDate);
  request();
  fireEvent.click(await screen.findByRole('checkbox'));
  edit(/مرجع الدليل/,'another-trial');
  expect(screen.queryByRole('checkbox')).toBeNull();
  expect(post).toHaveBeenCalledTimes(1);
});

it('uses the consumed review alone, never a client-guessed fraction', async () => {
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce({status:200,data:preview});
  login('agronomist');
  prepare('review');
  const id = 'aaaa1234-5678-40a0-9501-123456789012';
  edit(/معرّف المراجعة/, id);
  request();
  expect(await screen.findByText('0.46')).toBeVisible();
  expect(post.mock.calls[0][1]).toEqual({action:'preview',expected_season_id:season.season_id,
    change:{action:'activate',review_id:id,valid_until:until}});
});

it('requires review of the current fraction before revocation and omits activation-only inputs', async () => {
  const revoke = {...preview, action:'revoke',current_fraction:0.4,current_until:until,
    raw_fraction:null,valid_until:null,effect:{takes_effect:false,reason:'revoked'}};
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce({status:200,data:revoke})
    .mockResolvedValueOnce({status:200,data:{...revoke,mode:'confirmed',version:'2'}});
  login('manager');
  prepare('revoke');
  request();
  expect(await screen.findByText('0.4')).toBeVisible();
  await submitConfirm();
  expect(await screen.findByText(/سُجّل التغيير/)).toBeVisible();
  expect(post.mock.calls[1][1]).toEqual({action:'confirm',expected_season_id:'summer',
    expected_scope_digest:preview.scope_digest,change:{action:'revoke',...evidence}});
});

it.each(['worker','viewer','platform_admin'])('does not expose calibration to %s', role => {
  login(role);
  render(<CalibrationPage/>);
  expect(screen.queryByText(/معايرة عتبة/)).toBeNull();
});
it.each([
  {rows:[]}, {rows:[season,season]}, {rows:[{...season,tenant_id:'B'}]},
  {rows:[{...season,crops:['wheat','rice']}]}, {rows:[{...season,field_id:'other'}]},
])('requires exactly one verified active field season and crop %#', value => {
  rows = value.rows;
  open();
  expect(screen.queryByLabelText(/الإجراء/)).toBeNull();
});

it.each([
  {tenant_id:'B'}, {actor_id:'18'}, {field_id:'other'}, {season_id:'past'}, {stage:''},
  {mode:'confirmed'}, {scope_digest:''}, {raw_fraction:0.44}, {sowing_date:'2026-01-02'},
])('rejects an unverified preview %#', async mismatch => {
  vi.spyOn(kongApi,'post').mockResolvedValueOnce({status:200,data:{...preview,...mismatch}});
  prepare();
  request();
  expect(await screen.findByText(/تعذّر التحقق من الردّ/)).toBeVisible();
  expect(screen.queryByRole('checkbox')).toBeNull();
});

it.each([
  {delta:{unchanged:true}, message:/مسجّل مسبقاً/},
  {delta:{effect:{takes_effect:false,reason:'rainfed_field'}},message:/الحقل بعليّ/},
])('prevents duplicate or inapplicable confirmations %#', async ({delta,message}) => {
  vi.spyOn(kongApi,'post').mockResolvedValueOnce({status:200,data:{...preview,...delta}});
  prepare();
  request();
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.queryByRole('checkbox')).toBeNull();
});

it.each([
  {status:409, data:{}, message:/تعذّرت مطابقة/},
  {status:403, data:{}, message:/صلاحية المعايرة/},
  {status:200, data:{...confirm,scope_digest:'c'.repeat(64)}, message:/تعذّر التحقق من الردّ/},
  {status:503, data:{}, message:/تعذّر التحقق من الردّ/},
])('drops the reviewed target and never auto-retries an unsuccessful confirmation %#', async ({status,data,message}) => {
  const post = vi.spyOn(kongApi,'post').mockResolvedValueOnce({status:200,data:preview})
    .mockResolvedValueOnce({status,data});
  prepare();
  request();
  await submitConfirm();
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.queryByRole('checkbox')).toBeNull();
  expect(post).toHaveBeenCalledTimes(2);
});

it.each(['tenant','field','season'])('discards pending previews across a %s switch and return', async switchOn => {
  let resolve!: (value: unknown) => void;
  const post = vi.spyOn(kongApi,'post').mockImplementationOnce(() => new Promise(r => { resolve = r; }));
  const view = prepare();
  request();
  const signal = post.mock.calls[0][2]?.signal;
  if (switchOn === 'tenant') {
    act(() => {login('owner','B');login();});
  } else if (switchOn === 'field') {
    act(() => {
      useFieldContextStore.getState().setSelectedField('other');
      useFieldContextStore.getState().setSelectedField(season.field_id);
    });
  } else {
    rows = [{...season,season_id:'other'}];
    view.rerender(<CalibrationPage/>);
    rows = [season];
    view.rerender(<CalibrationPage/>);
  }
  expect(signal?.aborted).toBe(true);
  await act(async () => resolve({status:200,data:preview}));
  expect(screen.queryByRole('checkbox')).toBeNull();
  expect(post).toHaveBeenCalledTimes(1);
});
