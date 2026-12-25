import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import type { Equipment } from '../services/api';
import { useAuthStore } from '../hooks/useAuth';
import { FarmAssets } from './FarmAssets';

vi.mock('../hooks/useApi', () => ({
  useFarms: () => ({ isError: false, data: [{ farm_id: 'north', name: 'الشمال' }, { farm_id: 'south', name: 'الجنوب' }] }),
}));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  act(() => useAuthStore.setState({ token: null, tenantId: null, user: null, isAuthenticated: false, isDemoMode: false }));
});

const list = '/api/v1/field-tasks/farms/north/assets';
const scope = { expectedAuthScope: JSON.stringify(['tenant', '6']) };
const at = '2026-12-10T00:00:00Z';
const spot = { type: 'Point', coordinates: [44.2, 15.3] };
const state = { name: 'مضخة ١', status: 'in_service', parent_asset_id: null as string | null, geometry: spot as unknown };
const pump = { ...state, asset_id: 'a-1', kind: 'pump', revision: 1, as_built_version: 1 as number | null };
const first = { ...state, revision: 1, reason: 'تسجيل أول', recorded_by: '6', recorded_at: at };
const installed = {
  version: 1, difference_reason: 'مضخة بديلة' as string | null, design_specification_id: 'd-1' as string | null,
  design_relation: 'same_field', newer_design_exists: false, recorded_by: '6', recorded_at: at,
  measurements: { flow_lps: { unit: null }, vibration: { unit: 'mm/s' } } as Record<string, { unit: string | null }>,
  design_comparison: { result: 'differs', measured: 3, compared: 1 },
  comparison: [
    { key: 'flow_lps', status: 'differs', design: 20, as_built: 17, difference: -3, difference_pct: -15 },
    { key: 'pressure_bar', status: 'as_built_unknown', design: 4 },
    { key: 'vibration', status: 'not_in_design', as_built: 2 },
    { key: 'geometry', status: 'differs', offset_m: 12.5 },
  ],
};
const detail = {
  ...state, asset_id: 'a-1', kind: 'pump', revision: 1, revisions: [first], revisions_truncated: false,
  reference: { type: 'equipment', id: 'e-1', current: { name: 'Grundfos' } as unknown },
  designs: [{ design: { specification_id: 'd-1' }, quantities: { flow_lps: 20 }, source_reference: 'مخطط ٧', observed_at: at }],
  designs_truncated: false, as_built: [installed], as_built_truncated: false,
};
const equipment = [{ equipment_id: 'e-1', name: 'Grundfos' }] as Equipment[];

function signIn(role: string) {
  const user = { id: '6', email: 'a@example.test', role, tenant_id: 'tenant', full_name: 'A' } as never;
  sessionStorage.setItem('sahool_access_token', 'fixture-token');
  sessionStorage.setItem('sahool_tenant_id', 'tenant');
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  act(() => useAuthStore.setState({ token: 'fixture-token', tenantId: 'tenant', isAuthenticated: true, isDemoMode: false, user }));
}

/** Opens the card on the northern farm; `stored` is what the service holds and a test may change it. */
async function open({ role = 'owner', assets = [pump] as unknown[], one = detail as unknown, truncated = false } = {}) {
  signIn(role);
  const stored = { assets, one };
  const get = vi.spyOn(kongApi, 'get').mockImplementation(async url => {
    if (url === list + '?limit=500') return { data: { assets: stored.assets, truncated } };
    if (url === list + '/a-1') return { data: stored.one };
    throw new Error('unexpected ' + url);
  });
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <FarmAssets equipment={equipment} /></QueryClientProvider>);
  expect(get).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: /أصول المزرعة/ }));
  write('المزرعة', 'north');
  return stored;
}
const write = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const press = (name: string) => fireEvent.click(screen.getByRole('button', { name }));
const show = async () => fireEvent.click(await screen.findByRole('button', { name: pump.name }));
const refuse = (code: unknown) => Object.assign(new Error('refused'), { response: { data: { detail: code } } });
const edit = async () => {
  await show();
  fireEvent.click(await screen.findByRole('button', { name: 'تعديل بيانات الأصل' }));
};

it('lists the farm’s assets and says which have no as-built record, and that the list is cut', async () => {
  await open({ assets: [pump, { ...pump, asset_id: 'a-2', name: 'بئر ٢', kind: 'well', as_built_version: null }], truncated: true });
  expect((await screen.findByRole('button', { name: 'بئر ٢' })).closest('li')).toHaveTextContent('لم يُسجَّل ما رُكّب');
  expect(screen.getByRole('button', { name: pump.name }).closest('li')).toHaveTextContent('سُجّل ما رُكّب (نسخة 1)');
  expect(screen.getByRole('status')).toHaveTextContent('أول 500 أصل فقط');
});

it('shows design beside what was installed, and never calls a quantity nobody measured a match', async () => {
  await open();
  await show();
  expect(await screen.findByText('ما رُكّب يختلف عن التصميم.')).toBeInTheDocument();
  const row = (name: string) => screen.getByRole('rowheader', { name }).closest('tr');
  expect(row('التدفق (ل/ث)')).toHaveTextContent(/20.*17.*مختلف.*-3.*-15\.0%/);
  expect(row('الضغط (بار)')).toHaveTextContent('لم يُقَس');
  expect(row('الضغط (بار)')).not.toHaveTextContent('مطابق');
  expect(row('vibration (mm/s)')).toHaveTextContent('ليس في التصميم');
  expect(row('الموقع')).toHaveTextContent('يبعد 12.5 م عن الموقع المسجل');
  expect(screen.getByText('سبب الاختلاف: مضخة بديلة')).toBeInTheDocument();
  expect(screen.getByText(/مرتبط بـمعدّة: Grundfos/)).toBeInTheDocument();
});

it('says that nothing was recorded, that a linked record is gone and that a newer design exists', async () => {
  const stored = await open({ one: { ...detail, as_built: [], designs: [], geometry: null, reference: { ...detail.reference, current: null } } });
  await show();
  expect(await screen.findByText('لم يُسجَّل ما رُكّب بعد.')).toBeInTheDocument();
  expect(screen.getByText('لا تصميم محفوظًا لهذا الأصل.')).toBeInTheDocument();
  expect(screen.getByText('الموقع: غير معروف')).toBeInTheDocument();
  expect(screen.getByText(/سجل لم يعد موجودًا/)).toBeInTheDocument();
  press(pump.name);
  stored.one = { ...detail, as_built: [{ ...installed, newer_design_exists: true, design_relation: 'not_checkable' }] };
  press(pump.name);
  expect(await screen.findByText('سُجّل تصميم أحدث بعد هذه المقارنة.')).toBeInTheDocument();
  expect(screen.getByText('لا سجل يثبت أن التصميم لحقل هذا الأصل.')).toBeInTheDocument();
});

it('sends a change with the revision it was made on, and only when it is complete', async () => {
  const stored = await open();
  const post = vi.spyOn(kongApi, 'post').mockImplementation(async (_url, body) => {
    const { expected_revision: _seen, ...change } = body as Record<string, unknown>;
    stored.one = { ...detail, ...change, revision: 2 };
    return { data: stored.one };
  });
  await edit();
  const save = screen.getByRole('button', { name: 'حفظ التعديل' });
  expect(save).toBeDisabled();
  write('سبب التسجيل أو التعديل', ' قياس جديد ');
  write('خط الطول', '٤٤٫٢٥');
  write('خط العرض', '');
  expect(save).toBeDisabled();
  expect(screen.getByRole('alert')).toHaveTextContent('اكتب الخطين معًا');
  write('خط العرض', '95');
  expect(save).toBeDisabled();
  write('خط العرض', '15.31');
  fireEvent.click(save);
  await waitFor(() => expect(screen.queryByLabelText('تعديل الأصل')).not.toBeInTheDocument());
  expect(post).toHaveBeenCalledExactlyOnceWith(list + '/a-1/revisions', {
    name: pump.name, status: 'in_service', parent_asset_id: null, reason: 'قياس جديد',
    geometry: { type: 'Point', coordinates: [44.25, 15.31] }, expected_revision: 1,
  }, scope);
});

it('keeps a drawn line as it is when its name is changed', async () => {
  const line = { type: 'LineString', coordinates: [[44, 15], [44.1, 15.1]] };
  await open({ assets: [{ ...pump, kind: 'main_line' }], one: { ...detail, kind: 'main_line', geometry: line } });
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: detail });
  await edit();
  expect(screen.getByText(/خط من 2 نقطة\. لا يُعدَّل من هذه الشاشة/)).toBeInTheDocument();
  write('سبب التسجيل أو التعديل', 'اسم أوضح');
  press('حفظ التعديل');
  await waitFor(() => expect(post).toHaveBeenCalledOnce());
  expect(post.mock.calls[0][1]).toMatchObject({ geometry: line });
  await waitFor(() => expect(screen.queryByLabelText('تعديل الأصل')).not.toBeInTheDocument());
});

it.each([
  ['the same change is stored', {}, true],
  ['someone else stored it', { recorded_by: '9' }, false],
  ['another reason is stored', { reason: 'غيره' }, false],
])('after a lost answer, when %s', async (_name, other, recognised) => {
  const stored = await open();
  vi.spyOn(kongApi, 'post').mockImplementation(async () => {
    stored.one = { ...detail, revision: 2, revisions: [first, { ...first, revision: 2, reason: 'قياس', ...other }] };
    throw new Error('lost');
  });
  await edit();
  write('سبب التسجيل أو التعديل', 'قياس');
  press('حفظ التعديل');
  if (recognised) {
    await waitFor(() => expect(screen.queryByLabelText('تعديل الأصل')).not.toBeInTheDocument());
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  } else {
    expect(await screen.findByRole('alert')).toHaveTextContent('تعذّر تأكيد الحفظ');
    expect(screen.getByLabelText('تعديل الأصل')).toBeInTheDocument();
  }
});

it('names a refusal and keeps what was typed', async () => {
  await open();
  vi.spyOn(kongApi, 'post').mockRejectedValue(refuse('asset_revision_conflict'));
  await edit();
  write('سبب التسجيل أو التعديل', 'قياس');
  press('حفظ التعديل');
  expect(await screen.findByRole('alert')).toHaveTextContent('تغيّر الأصل منذ فتحه');
  expect(screen.getByLabelText('سبب التسجيل أو التعديل')).toHaveValue('قياس');
});

it('registers with one id per request as written, also after the form was closed', async () => {
  const stored = await open({ assets: [] });
  const post = vi.spyOn(kongApi, 'post').mockRejectedValueOnce(new Error('lost'));
  const fill = () => {
    press('أصل جديد');
    write('الاسم', 'مضخة ١');
    write('سبب التسجيل أو التعديل', 'تسجيل أول');
    write('السجل الموجود لهذا الأصل', 'equipment');
    expect(screen.getByRole('button', { name: 'تسجيل الأصل' })).toBeDisabled();
    write('المعدّة', 'e-1');
    press('تسجيل الأصل');
  };
  expect(await screen.findByText('لا أصول مسجلة لهذه المزرعة.')).toBeInTheDocument();
  fill();
  expect(await screen.findByRole('alert')).toHaveTextContent('تعذّر تأكيد الحفظ');
  press('أصل جديد');
  post.mockImplementation(async () => { stored.assets = [pump]; return { data: detail }; });
  fill();
  expect(await screen.findByText('ما رُكّب يختلف عن التصميم.')).toBeInTheDocument();
  const [one, two] = post.mock.calls.map(([, body]) => body as Record<string, unknown>);
  expect(two).toEqual(one);
  expect(one).toEqual({
    name: 'مضخة ١', status: 'in_service', parent_asset_id: null, geometry: null, reason: 'تسجيل أول', kind: 'pump',
    reference: { type: 'equipment', id: 'e-1' }, client_operation_id: one.client_operation_id,
  });
  press('أصل جديد');
  write('الاسم', 'مضخة ٢');
  write('سبب التسجيل أو التعديل', 'تسجيل أول');
  press('تسجيل الأصل');
  await waitFor(() => expect(post).toHaveBeenCalledTimes(3));
  expect((post.mock.calls[2][1] as Record<string, unknown>).client_operation_id).not.toBe(one.client_operation_id);
  await waitFor(() => expect(screen.queryByLabelText('تسجيل أصل')).not.toBeInTheDocument());
});

it.each([
  ['a reader', { role: 'agronomist' }, false],
  ['a manager on a retired asset', { role: 'manager', one: { ...detail, status: 'retired' } }, true],
])('offers no change to %s', async (_name, options, registers) => {
  await open(options);
  await show();
  await screen.findByText('ما رُكّب يختلف عن التصميم.');
  expect(screen.queryByRole('button', { name: 'تعديل بيانات الأصل' })).not.toBeInTheDocument();
  expect(!!screen.queryByRole('button', { name: 'أصل جديد' })).toBe(registers);
});
