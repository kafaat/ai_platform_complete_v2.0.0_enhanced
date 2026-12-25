import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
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

/** Opens the card and chooses the farm; `stored.one` is what the service holds for the asset. */
async function open({ role = 'agronomist', handoff = approved as unknown, assets = [pump] as unknown[], one = detail as unknown } = {}) {
  signIn(role);
  const stored = { one };
  const get = vi.spyOn(kongApi, 'get').mockImplementation(async url => {
    if (url === task) return { data: handoff };
    if (url === list + '?limit=500') return { data: { assets, truncated: false } };
    if (url === list + '/a-1') return { data: stored.one };
    throw new Error('unexpected ' + url);
  });
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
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
  expect(screen.getByText('كل ما قيس مطابق للتصميم.')).toBeInTheDocument();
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
  for (const said of ['يختلف عن التصميم: التدفق، الموقع. اكتب سبب الاختلاف.', 'وحدة القياس لا تطابق التصميم: الضغط.', 'لم يُسجَّل: في النموذج قيمة لا يقبلها السجل.']) {
    await waitFor(() => expect(save()).toBeEnabled());
    fireEvent.click(save());
    expect(await screen.findByText(said)).toBeInTheDocument();
  }
  await waitFor(() => expect(save()).toBeEnabled());
  expect(post).toHaveBeenCalledTimes(3);
});

it('sends a record whose answer was lost again as the same request, and a changed one as a new version', async () => {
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
  fireEvent.click(save());
  await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(save()).toBeEnabled());
  write(/^التدفق/, '20');
  post.mockImplementation(async () => ({ data: stored.one }));
  fireEvent.click(save());
  expect(await screen.findByText('سُجّل ما رُكّب.')).toBeInTheDocument();
  expect(post.mock.calls.map(call => (call[1] as { expected_version: number }).expected_version)).toEqual([0, 1, 0]);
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
