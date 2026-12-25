import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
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
async function open({ role = 'owner', assets = [pump] as unknown[], one = detail as unknown, truncated = false, card = <FarmAssets equipment={equipment} /> } = {}) {
  signIn(role);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // `unreachable` holds the reads that fail; reread is what a reconnect does.
  const stored = { assets, one, unreachable: [] as string[], failure: new Error('network'), reread: () => act(() => client.invalidateQueries()) };
  const get = vi.spyOn(kongApi, 'get').mockImplementation(async url => {
    if (stored.unreachable.includes(url)) throw stored.failure;
    if (url === list.replace('north', 'south') + '?limit=500') return { data: { assets: [{ ...pump, asset_id: 's-1', name: 'بئر الجنوب' }], truncated: false } };
    if (url === list + '?limit=500') return { data: { assets: stored.assets, truncated } };
    if (url === list + '/a-1') return { data: stored.one };
    throw new Error('unexpected ' + url);
  });
  render(<QueryClientProvider client={client}>{card}</QueryClientProvider>);
  expect(get).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: /أصول المزرعة/ }));
  write('المزرعة', 'north');
  return stored;
}
const write = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const press = (name: string) => fireEvent.click(screen.getByRole('button', { name }));
const show = async () => fireEvent.click(await screen.findByRole('button', { name: pump.name }));
const refuse = (status: number, code: unknown) => Object.assign(new Error('refused'), { response: { status, data: { detail: code } } });
// What keeps a read from telling anything new: no answer, too many requests, a store that is down.
const FAILURES: [string, Error][] = [['lost', new Error('network')], ['limited', refuse(429, undefined)], ['503', refuse(503, 'x')]];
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
    expect(await screen.findByText(/تعذّر تأكيد الحفظ/)).toBeInTheDocument();
    expect(screen.getByLabelText('تعديل الأصل')).toBeInTheDocument();
  }
});

it('names a refusal and keeps what was typed', async () => {
  await open();
  vi.spyOn(kongApi, 'post').mockRejectedValue(refuse(409, 'asset_revision_conflict'));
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

it('does not send an edit over a change stored after it was opened', async () => {
  const stored = await open();
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: { ...detail, revision: 3 } });
  await edit();
  write('سبب التسجيل أو التعديل', 'اسم أوضح');
  stored.one = { ...detail, revision: 2, status: 'out_of_service', geometry: { type: 'Point', coordinates: [45, 16] } };
  await stored.reread();
  expect(await screen.findByRole('alert')).toHaveTextContent('تغيّر الأصل منذ فتح هذا التعديل');
  expect(screen.getByRole('button', { name: 'حفظ التعديل' })).toBeDisabled();
  await act(async () => { fireEvent.submit(screen.getByLabelText('تعديل الأصل')); });
  expect(post).not.toHaveBeenCalled();
  press('تعديل بيانات الأصل');
  press('تعديل بيانات الأصل');
  expect(screen.getByLabelText('الحالة')).toHaveValue('out_of_service');
  write('سبب التسجيل أو التعديل', 'اسم أوضح');
  press('حفظ التعديل');
  expect(await screen.findByText('حُفظ التعديل.')).toBeInTheDocument();
  expect(post.mock.calls[0][1]).toMatchObject({ expected_revision: 2, status: 'out_of_service', geometry: { coordinates: [45, 16] } });
});

it.each(FAILURES)('says a change was stored, and shows it, though the next read is %s', async (_name, failure) => {
  const stored = await open();
  stored.failure = failure;
  vi.spyOn(kongApi, 'post').mockImplementation(async () => {
    stored.unreachable = [list + '/a-1', list + '?limit=500'];
    return { data: { ...detail, revision: 2, geometry: { type: 'Point', coordinates: [45, 16] } } };
  });
  await edit();
  write('سبب التسجيل أو التعديل', 'قياس');
  press('حفظ التعديل');
  expect(await screen.findByText('حُفظ التعديل.')).toBeInTheDocument();
  expect(screen.getByText('الموقع: طول 45، عرض 16')).toBeInTheDocument();
  const failed = screen.getByText(/تعذّر تحديث بيانات الأصل/);
  expect(screen.getByText(/تعذّر تحديث قائمة الأصول/)).toBeInTheDocument();
  stored.unreachable = [];
  fireEvent.click(within(failed).getByRole('button', { name: 'إعادة الجلب' }));
  await waitFor(() => expect(screen.queryByText(/تعذّر تحديث بيانات الأصل/)).not.toBeInTheDocument());
});

it.each(FAILURES)('keeps the form when the answer is lost and the next read is %s, and knows its own change later', async (_name, failure) => {
  const stored = await open();
  stored.failure = failure;
  const post = vi.spyOn(kongApi, 'post').mockImplementation(async () => {
    stored.unreachable = [list + '/a-1', list + '?limit=500'];
    throw new Error('network');
  });
  await edit();
  write('سبب التسجيل أو التعديل', 'قياس');
  press('حفظ التعديل');
  expect(await screen.findByText(/تعذّر تأكيد الحفظ/)).toBeInTheDocument();
  expect(screen.getByLabelText('سبب التسجيل أو التعديل')).toHaveValue('قياس');
  await waitFor(() => expect(screen.getByRole('button', { name: 'حفظ التعديل' })).toBeEnabled());
  // It had been stored: sent again it is refused, and the register shows it as this person's.
  stored.unreachable = [];
  stored.one = { ...detail, revision: 2, revisions: [first, { ...first, revision: 2, reason: 'قياس' }] };
  post.mockRejectedValue(refuse(409, 'asset_revision_conflict'));
  press('حفظ التعديل');
  expect(await screen.findByText('حُفظ التعديل.')).toBeInTheDocument();
  expect(post.mock.calls.map(([, body]) => (body as { expected_revision: number }).expected_revision)).toEqual([1, 1]);
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});

it.each([
  [404, 'الحقل غير موجود ضمن هذا المستأجِر', 'الحقل غير موجود ضمن هذا المستأجِر'],
  [404, 'asset_not_found', 'الأصل غير موجود في هذه المزرعة.'],
  [409, 'changed_concurrently', 'فلم يُحفظ شيء'],
  [422, [{ msg: 'x' }], 'قيمة لا يقبلها السجل'],
  [429, undefined, 'طلبات كثيرة على الخادم الآن'],
  [418, 'something_new', 'رفض الخادم الطلب (418).'],
  [503, 'field_management_store_unavailable', 'تعذّر تأكيد الحفظ'],
  [500, undefined, 'تعذّر تأكيد الحفظ'],
  [408, 'timeout', 'تعذّر تأكيد الحفظ'],
])('tells an answer of %s (%s) as what it is', async (status, code, text) => {
  await open();
  vi.spyOn(kongApi, 'post').mockRejectedValue(refuse(status, code));
  await edit();
  write('سبب التسجيل أو التعديل', 'قياس');
  press('حفظ التعديل');
  expect(await screen.findByRole('alert')).toHaveTextContent(text);
});

it.each([['the list', list + '?limit=500', 'تعذّر جلب أصول المزرعة'], ['the asset', list + '/a-1', 'تعذّر جلب الأصل']])(
  'says that %s could not be read, and reads it again', async (_name, url, text) => {
    signIn('owner');
    let reads = 0;
    vi.spyOn(kongApi, 'get').mockImplementation(async at => {
      if (at === url && reads++ === 0) throw new Error('network');
      return { data: at === list + '/a-1' ? detail : { assets: [pump], truncated: false } };
    });
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><FarmAssets equipment={equipment} /></QueryClientProvider>);
    press('أصول المزرعة: الآبار والمضخات والرشاشات والخطوط والمباني');
    write('المزرعة', 'north');
    if (url.endsWith('a-1')) await show();
    expect(await screen.findByRole('alert')).toHaveTextContent(text);
    expect(screen.queryByText(/لا أصول مسجلة|جارٍ جلب/)).not.toBeInTheDocument();
    press('إعادة الجلب');
    if (!url.endsWith('a-1')) await show();
    expect(await screen.findByText('ما رُكّب يختلف عن التصميم.')).toBeInTheDocument();
  });

it('finds its own change when the asset is read again, but closes no form typed in since', async () => {
  const stored = await open();
  const post = vi.spyOn(kongApi, 'post').mockImplementation(async () => {
    stored.unreachable = [list + '/a-1'];
    throw new Error('network');
  });
  await edit();
  write('سبب التسجيل أو التعديل', 'قياس');
  press('حفظ التعديل');
  expect(await screen.findByText(/تعذّر تأكيد الحفظ/)).toBeInTheDocument();
  await waitFor(() => expect(screen.getByRole('button', { name: 'حفظ التعديل' })).toBeEnabled());
  write('سبب التسجيل أو التعديل', 'قياس ثانٍ');
  stored.unreachable = [];
  stored.one = { ...detail, revision: 2, revisions: [first, { ...first, revision: 2, reason: 'قياس' }] };
  press('إعادة الجلب');
  expect(await screen.findByText(/تغيّر الأصل منذ فتح هذا التعديل/)).toBeInTheDocument();
  expect(screen.getByLabelText('سبب التسجيل أو التعديل')).toHaveValue('قياس ثانٍ');
  write('سبب التسجيل أو التعديل', '');
  expect(screen.getByRole('form', { name: 'تعديل الأصل' })).toBeInTheDocument();
  write('سبب التسجيل أو التعديل', 'قياس');
  expect(await screen.findByText('حُفظ التعديل.')).toBeInTheDocument();
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  expect(screen.queryByRole('form', { name: 'تعديل الأصل' })).not.toBeInTheDocument();
  expect(post).toHaveBeenCalledOnce();
  press('تعديل بيانات الأصل');
  expect(screen.getByLabelText('سبب التسجيل أو التعديل')).toHaveValue('');
  expect(screen.queryByText('حُفظ التعديل.')).not.toBeInTheDocument();
});

it('an edit can be closed after somebody else retired the asset, and not opened again', async () => {
  const stored = await open();
  await edit();
  stored.one = { ...detail, revision: 2, status: 'retired' };
  await stored.reread();
  expect(await screen.findByRole('alert')).toHaveTextContent('تغيّر الأصل منذ فتح هذا التعديل');
  press('تعديل بيانات الأصل');
  expect(screen.queryByRole('form', { name: 'تعديل الأصل' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'تعديل بيانات الأصل' })).not.toBeInTheDocument();
});

it.each([401, 403, 404])('a register the service now refuses with %s is not shown any longer', async status => {
  const stored = await open();
  await show();
  await screen.findByText('ما رُكّب يختلف عن التصميم.');
  vi.spyOn(kongApi, 'get').mockRejectedValue(refuse(status, 'farm_access_denied'));
  await stored.reread();
  expect(await screen.findByRole('alert')).toHaveTextContent('تعذّر جلب أصول المزرعة. لا صلاحية لك على هذه المزرعة.');
  expect(screen.queryByRole('button', { name: pump.name })).not.toBeInTheDocument();
});

it('another farm shows its own assets and none of the form typed for the first', async () => {
  await open();
  await screen.findByRole('button', { name: pump.name });
  press('أصل جديد');
  write('الاسم', 'للشمال');
  write('المزرعة', 'south');
  expect(await screen.findByRole('button', { name: 'بئر الجنوب' })).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: pump.name })).not.toBeInTheDocument();
  expect(screen.queryByLabelText('تسجيل أصل')).not.toBeInTheDocument();
});

it('shows the newest record first, keeps the earlier ones and says where a list is cut', async () => {
  const design = (n: number) => ({ ...detail.designs[0], design: { specification_id: 'd-' + n }, source_reference: 'مخطط ' + n });
  const same = { ...installed, version: 2, difference_reason: null, design_comparison: { result: 'some_compared_match', measured: 2, compared: 1 },
    comparison: [{ key: 'flow_lps', status: 'matches', design: 12345678, as_built: 12345679, difference: 0.30000000000000004 }] };
  await open({ one: { ...detail, designs: [design(1), design(2)], designs_truncated: true, as_built: [installed, same], as_built_truncated: true, revisions_truncated: true } });
  await show();
  const newer = await screen.findByText('ما أمكنت مقارنته من الكميات مطابق، وبعض ما قيس لا يذكره التصميم.');
  const earlier = screen.getByText('ما رُكّب يختلف عن التصميم.');
  expect(newer.closest('details')).toBeNull();
  expect(earlier.closest('details')).toHaveTextContent('النسخ السابقة');
  expect(newer.closest('div')).toHaveTextContent(/12345678.*12345679.*0\.3(?!0)/);
  expect(screen.getByText(/الأحدث تسجيلًا/)).toHaveTextContent('مخطط 2');
  for (const said of [/أحدث مئة تصميم/, /أحدث مئة نسخة/, /أحدث مئة تعديل/]) expect(screen.getByText(said)).toBeInTheDocument();
});

it.each([
  ['no_design', 'سُجّل بلا تصميم محفوظ، فلم يُقارَن بشيء.'],
  ['nothing_compared', 'لا شيء مما قيس مذكور في التصميم، فلم تُقارَن أي كمية.'],
  ['all_compared_match', 'كل الكميات المقيسة مطابقة للتصميم.'],
  ['a_new_result', 'نتيجة المقارنة غير معروفة.'],
])('says %s in its own words, and a missing value is a dash', async (result, text) => {
  await open({ one: { ...detail, as_built: [{ ...installed, design_comparison: { result, measured: 1, compared: 0 },
    comparison: [{ key: 'flow_lps', status: 'design_unknown', design: null, as_built: 17 }] }] } });
  await show();
  expect(await screen.findByText(text)).toBeInTheDocument();
  expect(screen.getByRole('rowheader', { name: 'التدفق (ل/ث)' }).closest('tr')).toHaveTextContent(/—.*17.*التصميم لا يذكر قيمته/);
});

it('sends a change and a registration once while the answer is awaited, and warns before retiring', async () => {
  await open();
  let answer: (value: unknown) => void = () => {};
  const post = vi.spyOn(kongApi, 'post').mockImplementation(() => new Promise(resolve => { answer = resolve as typeof answer; }));
  await edit();
  expect(screen.queryByText(/لا يعود إلى الخدمة/)).not.toBeInTheDocument();
  write('الحالة', 'retired');
  expect(screen.getByText(/لا يعود إلى الخدمة/)).toBeInTheDocument();
  write('سبب التسجيل أو التعديل', 'تلف');
  press('حفظ التعديل');
  await waitFor(() => expect(screen.getByRole('button', { name: 'حفظ التعديل' })).toBeDisabled());
  press('حفظ التعديل');
  await act(async () => { answer({ data: { ...detail, revision: 2 } }); });
  expect(post).toHaveBeenCalledOnce();
  await waitFor(() => expect(screen.queryByLabelText('تعديل الأصل')).not.toBeInTheDocument());
  press('أصل جديد');
  write('الاسم', 'مضخة ٢');
  write('سبب التسجيل أو التعديل', 'جديدة');
  press('تسجيل الأصل');
  await waitFor(() => expect(screen.getByRole('button', { name: 'تسجيل الأصل' })).toBeDisabled());
  press('تسجيل الأصل');
  await act(async () => { answer({ data: { ...detail, name: 'مضخة ٢' } }); });
  expect(post).toHaveBeenCalledTimes(2);
  expect(await screen.findByText('سُجّل الأصل: مضخة ٢.')).toBeInTheDocument();
});

it('links a record of the irrigation register only by an id that register can hold', async () => {
  await open({ assets: [] });
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: detail });
  await screen.findByText('لا أصول مسجلة لهذه المزرعة.');
  press('أصل جديد');
  write('نوع الأصل', 'well');
  write('الاسم', 'بئر ١');
  write('سبب التسجيل أو التعديل', 'أول');
  const kinds = within(screen.getByLabelText('السجل الموجود لهذا الأصل')).getAllByRole('option').map(o => (o as HTMLOptionElement).value);
  expect(kinds).toEqual(['', 'well', 'hydraulic_node']);
  write('السجل الموجود لهذا الأصل', 'well');
  write('معرّف السجل', 'WELL-12');
  expect(screen.getByText(/ليس بصيغة سجل الري/)).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'تسجيل الأصل' })).toBeDisabled();
  const id = '3F2504E0-4f89-41d3-9a0c-0305e82c3301';
  fireEvent.change(screen.getByLabelText(/^معرّف السجل/), { target: { value: ` ${id} ` } });
  press('تسجيل الأصل');
  await waitFor(() => expect(post).toHaveBeenCalledOnce());
  expect(post.mock.calls[0][1]).toMatchObject({ kind: 'well', reference: { type: 'well', id } });
  await waitFor(() => expect(screen.queryByLabelText('تسجيل أصل')).not.toBeInTheDocument());
});

it.each([
  ['were not read yet', <FarmAssets />, 'جارٍ جلب المعدّات…'],
  ['could not be read', <FarmAssets equipmentFailed />, 'تعذّر جلب المعدّات'],
  ['are none', <FarmAssets equipment={[]} />, 'لا معدّات مسجلة'],
])('says when the equipment records %s', async (_name, card, text) => {
  await open({ card });
  await screen.findByRole('button', { name: pump.name });
  press('أصل جديد');
  write('السجل الموجود لهذا الأصل', 'equipment');
  expect(within(screen.getByLabelText('المعدّة')).getAllByRole('option').map(o => o.textContent)).toEqual([text]);
});
