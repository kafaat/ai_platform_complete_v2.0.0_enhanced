import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useAuthStore } from '../hooks/useAuth';
import { AsBuiltEntry } from './AsBuiltEntry';

vi.mock('../hooks/useApi', () => ({
  useFarms: () => ({ isError: false, data: [{ farm_id: 'north', name: 'الشمال' }, { farm_id: 'south', name: 'الجنوب' }] }),
}));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  act(() => useAuthStore.setState({ token: null, tenantId: null, user: null, isAuthenticated: false, isDemoMode: false }));
});

const at = '2026-12-20T08:00:00Z';
const list = '/api/v1/field-tasks/farms/north/assets';
const task = '/api/v1/field-tasks/fields/wheat/tasks/t1/handoff';
const pump = { asset_id: 'a-1', name: 'مضخة ١', kind: 'pump', status: 'in_service', parent_asset_id: null, geometry: null, revision: 1, as_built_version: null };
const digest = (n: number) => String(n).repeat(64);
const design = (id: number, quantities: object) => ({
  design: { specification_id: 'd-' + id, digest: digest(id) }, quantities, source_reference: 'مخطط ' + id, observed_at: at,
});
const detail = {
  ...pump, revisions: [], revisions_truncated: false, reference: null, designs_truncated: false, as_built_truncated: false,
  designs: [design(1, { power_kw: 30 }), design(2, { flow_lps: 20, pressure_bar: null })], as_built: [] as unknown[],
};
const version = (n: number, result = 'all_compared_match') => ({
  version: n, comparison: [{ key: 'flow_lps', status: 'matches', design: 20, as_built: 20 }], difference_reason: null,
  design_specification_id: 'd-2', design_relation: 'same_field', newer_design_exists: false, measurements: {},
  recorded_by: '6', recorded_at: at, design_comparison: { result, measured: 1, compared: 1 },
});
const evidence = { field_id: 'wheat', task_id: 't1', version: 3 };
const approved = { evidence_approved: true, approved_evidence: { version: 3 } };

function signIn(role: string) {
  const user = { id: '6', email: 'a@example.test', role, tenant_id: 'tenant', full_name: 'A' } as never;
  sessionStorage.setItem('sahool_access_token', 'fixture-token');
  sessionStorage.setItem('sahool_tenant_id', 'tenant');
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  act(() => useAuthStore.setState({ token: 'fixture-token', tenantId: 'tenant', isAuthenticated: true, isDemoMode: false, user }));
}
const write = (label: string | RegExp, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const save = () => screen.getByRole('button', { name: 'تسجيل ما رُكّب' });
const refuse = (status: number, body: unknown) => Object.assign(new Error('refused'), { response: { status, data: { detail: body } } });

// What keeps a read from telling anything new: no answer, too many requests, a store that is down.
const FAILURES: [string, Error][] = [['lost', new Error('network')], ['limited', refuse(429, undefined)], ['503', refuse(503, 'x')]];

/** Opens the card and chooses the farm; `stored.one` is what the service holds for the asset. */
async function open({ role = 'agronomist', handoff = approved as unknown, assets = [pump] as unknown[], one = detail as unknown } = {}) {
  signIn(role);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const stored = { one, handoff, truncated: false, unreachable: [] as string[], failure: new Error('network'), reread: () => act(() => client.invalidateQueries()) };
  const get = vi.spyOn(kongApi, 'get').mockImplementation(async url => {
    if (stored.unreachable.includes(url)) throw stored.failure;
    if (url === task) return { data: stored.handoff };
    if (url === list + '?limit=500') return { data: { assets, truncated: stored.truncated } };
    if (url === list + '/a-2') return { data: { ...detail, asset_id: 'a-2', designs: [design(5, { depth_m: 90 })] } };
    if (url === list.replace('north', 'south') + '?limit=500') return { data: { assets: [{ ...pump, asset_id: 's-1', name: 'بئر الجنوب' }], truncated: false } };
    if (url === list + '/a-1') return { data: stored.one };
    throw new Error('unexpected ' + url);
  });
  render(<QueryClientProvider client={client}>
    <AsBuiltEntry fieldId="wheat" taskId="t1" /></QueryClientProvider>);
  expect(get).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'تسجيل ما رُكّب من هذا التفتيش' }));
  await screen.findByText(/نتيجة تفتيش معتمدة|مزرعة الأصل/);
  return stored;
}
async function choose() {
  write('مزرعة الأصل', 'north');
  fireEvent.change(await screen.findByLabelText('الأصل المفتَّش'), { target: { value: 'a-1' } });
  await screen.findByRole('form', { name: 'تسجيل ما رُكّب' });
}

it.each([[{ evidence_approved: false, approved_evidence: { version: 3 } }], [{ evidence_approved: true, approved_evidence: null }]])(
  'records nothing from an inspection nobody approved', async handoff => {
    await open({ handoff });
    expect(screen.getByText('لا يُسجَّل ما رُكّب إلا من نتيجة تفتيش معتمدة.')).toBeInTheDocument();
    expect(screen.queryByLabelText('مزرعة الأصل')).not.toBeInTheDocument();
  });

it.each(['worker', 'viewer'])('is not shown to a %s', role => {
  signIn(role);
  const { container } = render(<QueryClientProvider client={new QueryClient()}><AsBuiltEntry fieldId="wheat" taskId="t1" /></QueryClientProvider>);
  expect(container).toBeEmptyDOMElement();
});

it('sends only what was measured, against the newest design, and shows the comparison', async () => {
  const stored = await open({ assets: [pump, { ...pump, asset_id: 'a-9', name: 'قديمة', status: 'retired' }] });
  const post = vi.spyOn(kongApi, 'post').mockImplementation(async () => {
    stored.one = { ...detail, as_built: [version(1)] };
    return { data: stored.one };
  });
  await choose();
  expect(screen.queryByRole('option', { name: /قديمة/ })).not.toBeInTheDocument();
  expect(save()).toBeDisabled();
  write(/^التدفق/, '١٩٫٥');
  write(/^الضغط/, '3');
  write(/^القدرة/, '28');
  write('خط الطول المقيس', '44.25');
  expect(save()).toBeDisabled();
  write('خط العرض المقيس', '15.31');
  write(/سبب الاختلاف/, ' مضخة بديلة ');
  fireEvent.click(save());
  expect(await screen.findByText('سُجّل ما رُكّب.')).toBeInTheDocument();
  expect(screen.getByText('كل الكميات المقيسة مطابقة للتصميم.')).toBeInTheDocument();
  expect(post).toHaveBeenCalledExactlyOnceWith(list + '/a-1/as-built', {
    design: { specification_id: 'd-2', digest: digest(2) }, expected_version: 0, evidence, difference_reason: 'مضخة بديلة',
    // The design fixes the unit of what it names, also where it leaves the value open.
    measurements: { flow_lps: { value: 19.5 }, pressure_bar: { value: 3 }, power_kw: { value: 28, unit: 'kW' } },
    geometry: { type: 'Point', coordinates: [44.25, 15.31] },
  }, { expectedAuthScope: JSON.stringify(['tenant', '6']) });
});

it('compares with the design chosen, or with none', async () => {
  await open();
  const post = vi.spyOn(kongApi, 'post').mockRejectedValue(refuse(409, 'design_reference_mismatch'));
  await choose();
  write(/^التدفق/, '20');
  write('التصميم الذي يُقارَن به', 'd-1');
  fireEvent.click(save());
  expect(await screen.findByRole('alert')).toHaveTextContent('تغيّر التصميم منذ فتحه');
  write('التصميم الذي يُقارَن به', '');
  await waitFor(() => expect(save()).toBeEnabled());
  fireEvent.click(save());
  await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
  const sent = post.mock.calls.map(call => call[1] as { design: unknown; measurements: unknown });
  expect(sent[0].design).toEqual({ specification_id: 'd-1', digest: digest(1) });
  expect(sent[1].design).toBeNull();
  expect(sent.map(s => s.measurements)).toEqual(Array(2).fill({ flow_lps: { value: 20, unit: 'L/s' } }));
  await waitFor(() => expect(save()).toBeEnabled());
});

it.each(['abc', '1e5', '12.1234567', '1234567890123'])('refuses %s as a measurement', async text => {
  await open();
  await choose();
  write(/^الضغط/, '3');
  write(/^التدفق/, text);
  expect(screen.getByRole('alert')).toHaveTextContent('اكتب رقمًا');
  expect(save()).toBeDisabled();
  write(/^التدفق/, '0');
  expect(save()).toBeEnabled();
});

it('names what differs and asks for the reason, and names a value the service does not take', async () => {
  await open();
  const post = vi.spyOn(kongApi, 'post')
    .mockRejectedValueOnce(refuse(422, { code: 'difference_reason_required', differences: [{ key: 'flow_lps' }, { key: 'geometry' }] }))
    .mockRejectedValueOnce(refuse(422, { code: 'measurement_unit', keys: ['pressure_bar'] }))
    .mockRejectedValueOnce(refuse(422, [{ loc: ['body'], msg: 'x' }]));
  await choose();
  write(/^التدفق/, '17');
  for (const said of ['يختلف عن التصميم: التدفق، الموقع. اكتب سبب الاختلاف.', 'وحدة القياس لا تطابق التصميم: الضغط.', 'لم يُحفظ: في النموذج قيمة لا يقبلها السجل.']) {
    await waitFor(() => expect(save()).toBeEnabled());
    fireEvent.click(save());
    expect(await screen.findByText(said)).toBeInTheDocument();
  }
  await waitFor(() => expect(save()).toBeEnabled());
  expect(post).toHaveBeenCalledTimes(3);
});

it('sends a record whose answer was lost again as the same request, and a changed one only after the first was seen', async () => {
  const stored = await open();
  const post = vi.spyOn(kongApi, 'post').mockImplementation(async () => {
    stored.one = { ...detail, as_built: [version(1)] };  // stored, and the answer never came
    throw new Error('network');
  });
  await choose();
  write(/^التدفق/, '20');
  fireEvent.click(save());
  expect(await screen.findByText(/تعذّر تأكيد الحفظ/)).toBeInTheDocument();
  expect(await screen.findByText(/آخر نسخة مسجلة: 1/)).toBeInTheDocument();
  await waitFor(() => expect(save()).toBeEnabled());
  write(/^التدفق/, '21');
  post.mockRejectedValueOnce(refuse(409, 'as_built_version_conflict'));
  fireEvent.click(save());
  expect(await screen.findByText(/سُجّلت نسخة أخرى منذ فتح الأصل/)).toBeInTheDocument();
  await waitFor(() => expect(save()).toBeEnabled());
  fireEvent.click(save());
  await waitFor(() => expect(post).toHaveBeenCalledTimes(3));
  await waitFor(() => expect(save()).toBeEnabled());
  write(/^التدفق/, '20');
  post.mockImplementation(async () => ({ data: stored.one }));
  fireEvent.click(save());
  expect(await screen.findByText('سُجّل ما رُكّب.')).toBeInTheDocument();
  expect(post.mock.calls.map(call => (call[1] as { expected_version: number }).expected_version)).toEqual([0, 0, 1, 0]);
});

it.each([['limited', 429, /طلبات كثيرة/], ['refused', 422, /قيمة لا يقبلها السجل/]])(
  'a resend that is %s says nothing of the save whose answer was lost, also in a form opened again', async (_name, status, said) => {
    const stored = await open();
    const post = vi.spyOn(kongApi, 'post').mockImplementationOnce(async () => {
      stored.one = { ...detail, as_built: [version(1)] };  // stored, and the answer never came
      throw new Error('network');
    }).mockRejectedValueOnce(refuse(status as number, [{ msg: 'x' }])).mockImplementation(async () => ({ data: stored.one }));
    await choose();
    write(/^التدفق/, '20');
    fireEvent.click(save());
    expect(await screen.findByText(/تعذّر تأكيد الحفظ/)).toBeInTheDocument();
    await waitFor(() => expect(save()).toBeEnabled());
    fireEvent.click(save());
    expect(await screen.findByText(said as RegExp)).toBeInTheDocument();
    await waitFor(() => expect(save()).toBeEnabled());
    write('الأصل المفتَّش', '');
    write('الأصل المفتَّش', 'a-1');
    expect(await screen.findByText(/آخر نسخة مسجلة: 1/)).toBeInTheDocument();
    write(/^التدفق/, '20');
    fireEvent.click(save());
    expect(await screen.findByText('سُجّل ما رُكّب.')).toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(3);
    expect(post.mock.calls[2][1]).toEqual(post.mock.calls[0][1]);
  });

it('after a refusal by name the same record is sent on the version seen now', async () => {
  const stored = await open();
  const post = vi.spyOn(kongApi, 'post').mockImplementation(async () => {
    stored.one = { ...detail, as_built: [version(1)] };
    throw refuse(409, 'as_built_version_conflict');
  });
  await choose();
  write(/^التدفق/, '0');
  fireEvent.click(save());
  expect(await screen.findByText(/سُجّلت نسخة أخرى منذ فتح الأصل/)).toBeInTheDocument();
  await screen.findByText(/آخر نسخة مسجلة: 1/);
  await waitFor(() => expect(save()).toBeEnabled());
  fireEvent.click(save());
  await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
  expect(post.mock.calls[1][1]).toMatchObject({ expected_version: 1, measurements: { flow_lps: { value: 0 } } });
  // Refused for its own content, the next one is still about the version that was seen.
  post.mockRejectedValueOnce(refuse(422, [{ msg: 'x' }]));
  await waitFor(() => expect(save()).toBeEnabled());
  fireEvent.click(save());
  expect(await screen.findByText(/قيمة لا يقبلها السجل/)).toBeInTheDocument();
  fireEvent.click(save());
  await waitFor(() => expect(post).toHaveBeenCalledTimes(4));
  expect((post.mock.calls[3][1] as { expected_version: number }).expected_version).toBe(1);
  await waitFor(() => expect(save()).toBeEnabled());
});

it('a line has no position to type', async () => {
  await open({ one: { ...detail, kind: 'main_line' } });
  await choose();
  expect(screen.queryByLabelText('خط الطول المقيس')).not.toBeInTheDocument();
});

it('a farm without assets says where they are registered', async () => {
  await open({ assets: [] });
  write('مزرعة الأصل', 'north');
  expect(await screen.findByText(/تُسجَّل الأصول من صفحة المعدّات/)).toBeInTheDocument();
});

it('a 503 may have stored the record: it is sent again as the same request', async () => {
  const stored = await open();
  const post = vi.spyOn(kongApi, 'post').mockImplementationOnce(async () => {
    stored.one = { ...detail, as_built: [version(1)] };
    throw refuse(503, 'field_management_store_unavailable');
  }).mockImplementation(async () => ({ data: stored.one }));
  await choose();
  write(/^التدفق/, '20');
  fireEvent.click(save());
  expect(await screen.findByText(/تعذّر تأكيد الحفظ/)).toBeInTheDocument();
  await screen.findByText(/آخر نسخة مسجلة: 1/);
  await waitFor(() => expect(save()).toBeEnabled());
  fireEvent.click(save());
  expect(await screen.findByText('سُجّل ما رُكّب.')).toBeInTheDocument();
  expect(post.mock.calls[1][1]).toEqual(post.mock.calls[0][1]);
});

it.each(FAILURES)('keeps saying what was stored when the read after it is %s', async (_name, failure) => {
  const stored = await open();
  stored.failure = failure;
  vi.spyOn(kongApi, 'post').mockImplementation(async () => {
    stored.unreachable = [list + '/a-1', list + '?limit=500'];
    return { data: { ...detail, as_built: [version(1)] } };
  });
  await choose();
  write(/^التدفق/, '20');
  fireEvent.click(save());
  expect(await screen.findByText('سُجّل ما رُكّب.')).toBeInTheDocument();
  expect(await screen.findByText(/تعذّر تحديث قائمة الأصول/)).toBeInTheDocument();
  expect(screen.getByText('كل الكميات المقيسة مطابقة للتصميم.')).toBeInTheDocument();
});

it.each(FAILURES)('keeps the form and its warning when the answer is lost and the next read is %s', async (_name, failure) => {
  const stored = await open();
  stored.failure = failure;
  vi.spyOn(kongApi, 'post').mockImplementation(async () => {
    stored.unreachable = [task, list + '/a-1', list + '?limit=500'];
    throw new Error('network');
  });
  await choose();
  write(/^التدفق/, '20');
  fireEvent.click(save());
  expect(await screen.findByText(/تعذّر تأكيد الحفظ/)).toBeInTheDocument();
  await stored.reread();
  expect(screen.getByLabelText(/^التدفق/)).toHaveValue('20');
  const failed = await screen.findByText(/تعذّر تحديث بيانات الأصل/);
  stored.unreachable.splice(0);
  fireEvent.click(within(failed).getByRole('button', { name: 'إعادة الجلب' }));
  await waitFor(() => expect(screen.queryByText(/تعذّر تحديث بيانات الأصل/)).not.toBeInTheDocument());
  expect(screen.getByLabelText(/^التدفق/)).toHaveValue('20');
});

it('what is read while the form is open does not change what the typed values are about', async () => {
  const stored = await open({ one: { ...detail, as_built: [version(1), version(2)] } });
  const post = vi.spyOn(kongApi, 'post').mockRejectedValue(refuse(422, [{ msg: 'x' }]));
  await choose();
  write(/^التدفق/, '20');
  stored.one = { ...detail, designs: [...detail.designs, design(3, { flow_lps: 25 })], as_built: [1, 2, 3].map(n => version(n)) };
  stored.handoff = { evidence_approved: true, approved_evidence: { version: 4 } };
  await stored.reread();
  expect(await screen.findByText(/سُجّل تصميم أحدث منذ فتح النموذج/)).toBeInTheDocument();
  await waitFor(() => expect(save()).toBeEnabled());
  fireEvent.click(save());
  await waitFor(() => expect(post).toHaveBeenCalledOnce());
  expect(post.mock.calls[0][1]).toMatchObject({ design: { specification_id: 'd-2' }, expected_version: 2, evidence });
  await waitFor(() => expect(save()).toBeEnabled());
  write('التصميم الذي يُقارَن به', 'd-3');
  expect(screen.queryByText(/سُجّل تصميم أحدث/)).not.toBeInTheDocument();
  // The list is cut at a hundred: a design chosen stays chosen when it is no longer in it.
  stored.one = { ...detail, designs_truncated: true };
  await stored.reread();
  expect(await screen.findByText(/أحدث مئة تصميم/)).toBeInTheDocument();
  expect(screen.getByLabelText('التصميم الذي يُقارَن به')).toHaveValue('d-3');
  expect(screen.queryByText(/لم يعد من تصاميم/)).not.toBeInTheDocument();
});

it('a design that left the asset is told as that, not as a newer one', async () => {
  const stored = await open();
  await choose();
  stored.one = { ...detail, designs: [detail.designs[0]] };
  await stored.reread();
  expect(await screen.findByText(/لم يعد من تصاميم هذا الأصل/)).toBeInTheDocument();
  expect(screen.queryByText(/سُجّل تصميم أحدث/)).not.toBeInTheDocument();
  for (const other of ['', 'd-1']) {
    write('التصميم الذي يُقارَن به', other);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByText(/سُجّل تصميم أحدث/)).not.toBeInTheDocument();
  }
});

it('sends once while the answer is awaited', async () => {
  await open();
  let answer: (value: unknown) => void = () => {};
  const post = vi.spyOn(kongApi, 'post').mockImplementation(() => new Promise(resolve => { answer = resolve as typeof answer; }));
  await choose();
  write(/^التدفق/, '20');
  fireEvent.click(save());
  await waitFor(() => expect(save()).toBeDisabled());
  fireEvent.click(save());
  await act(async () => { answer({ data: { ...detail, as_built: [version(1)] } }); });
  expect(post).toHaveBeenCalledOnce();
  expect(await screen.findByText('سُجّل ما رُكّب.')).toBeInTheDocument();
});

it('another asset or farm starts with an empty form of its own', async () => {
  const stored = await open({ assets: [pump, { ...pump, asset_id: 'a-2', name: 'بئر ٢', kind: 'well' }] });
  stored.truncated = true;
  await choose();
  expect(screen.getByText('تظهر أول 500 أصل فقط.')).toBeInTheDocument();
  write(/^التدفق/, '20');
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: { ...detail, as_built: [version(1)] } });
  fireEvent.click(save());
  expect(await screen.findByText('سُجّل ما رُكّب.')).toBeInTheDocument();
  expect(post).toHaveBeenCalledOnce();
  write('الأصل المفتَّش', 'a-2');
  // Nothing of the first asset stands under the second while that is read.
  expect(screen.queryByText('سُجّل ما رُكّب.')).not.toBeInTheDocument();
  expect(screen.queryByRole('form')).not.toBeInTheDocument();
  expect(await screen.findByRole('option', { name: /مخطط 5/ })).toBeInTheDocument();
  expect(screen.getByLabelText(/^التدفق/)).toHaveValue('');
  write('مزرعة الأصل', 'south');
  expect(await screen.findByRole('option', { name: /بئر الجنوب/ })).toBeInTheDocument();
  expect(screen.queryByRole('option', { name: /بئر ٢/ })).not.toBeInTheDocument();
  expect(vi.mocked(kongApi.get).mock.calls.filter(([url]) => /south.*a-2/.test(url))).toEqual([]);
  expect(screen.queryByRole('form')).not.toBeInTheDocument();
});

it.each([
  ['the inspection', task, 'تعذّر جلب نتيجة التفتيش'], ['the assets', list + '?limit=500', 'تعذّر جلب أصول المزرعة'],
  ['the asset', list + '/a-1', 'تعذّر جلب الأصل'],
])('says that %s could not be read, and reads it again', async (_name, failing, text) => {
  signIn('owner');
  let reads = 0;
  vi.spyOn(kongApi, 'get').mockImplementation(async url => {
    if (url === failing && reads++ === 0) throw new Error('network');
    return { data: url === task ? approved : url === list + '/a-1' ? detail : { assets: [pump], truncated: false } };
  });
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><AsBuiltEntry fieldId="wheat" taskId="t1" /></QueryClientProvider>);
  fireEvent.click(screen.getByRole('button', { name: 'تسجيل ما رُكّب من هذا التفتيش' }));
  if (failing !== task) fireEvent.change(await screen.findByLabelText('مزرعة الأصل'), { target: { value: 'north' } });
  if (failing.endsWith('a-1')) fireEvent.change(await screen.findByLabelText('الأصل المفتَّش'), { target: { value: 'a-1' } });
  expect(await screen.findByRole('alert')).toHaveTextContent(text);
  expect(screen.queryByText(/معتمدة|لا أصول|جارٍ/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'إعادة الجلب' }));
  await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
});

it('sends every quantity the design does not name in the unit the service keeps', async () => {
  await open({ one: { ...detail, designs: [] } });
  const post = vi.spyOn(kongApi, 'post').mockRejectedValue(new Error('network'));
  await choose();
  const labels = [/^التدفق/, /^الضغط/, /^القدرة/, /^الطول/, /^العمق/, /^القطر/, /^الحجم/, /^المساحة/, /^كفاءة/];
  labels.forEach(label => write(label, '1'));
  fireEvent.click(save());
  await waitFor(() => expect(post).toHaveBeenCalledOnce());
  const { measurements } = post.mock.calls[0][1] as { measurements: Record<string, { unit: string }> };
  expect(Object.values(measurements).map(m => m.unit)).toEqual(['L/s', 'bar', 'kW', 'm', 'm', 'mm', 'm3', 'ha', 'fraction']);
  await waitFor(() => expect(save()).toBeEnabled());
});
