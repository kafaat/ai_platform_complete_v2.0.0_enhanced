import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useAuthStore } from '../hooks/useAuth';
import { FarmAssets } from './FarmAssets';

vi.mock('../hooks/useApi', () => ({ useFarms: () => ({ isError: false, data: [{ farm_id: 'north', name: 'الشمال' }] }) }));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  act(() => useAuthStore.setState({ token: null, tenantId: null, user: null, isAuthenticated: false, isDemoMode: false }));
});

const list = '/api/v1/field-tasks/farms/north/assets';
const pump = { asset_id: 'a-1', kind: 'pump', name: 'مضخة ١', status: 'in_service', parent_asset_id: null, geometry: null, revision: 1, as_built_version: null };
const detail = { ...pump, reference: null, revisions: [], revisions_truncated: false, designs: [] as unknown[], designs_truncated: false, as_built: [], as_built_truncated: false };
const design = { design: { specification_id: 'd-1', digest: 'x' }, quantities: { flow_lps: 20 }, source_reference: 'مخطط ٧', observed_at: '2026-12-01T00:00:00Z' };
const north = { field_id: 'f-1', farm_id: 'north', name_ar: 'حقل القمح' };
const south = { field_id: 'f-9', farm_id: 'south', name_ar: 'حقل الجنوب' };

async function open({ role = 'agronomist', one = detail as unknown, fields = [north, south] as unknown } = {}) {
  const user = { id: '6', email: 'a@example.test', role, tenant_id: 'tenant', full_name: 'A' } as never;
  sessionStorage.setItem('sahool_access_token', 'fixture-token');
  sessionStorage.setItem('sahool_tenant_id', 'tenant');
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  act(() => useAuthStore.setState({ token: 'fixture-token', tenantId: 'tenant', isAuthenticated: true, isDemoMode: false, user }));
  const stored = { one };
  vi.spyOn(kongApi, 'get').mockImplementation(async url => {
    if (url === list + '?limit=500') return { data: { assets: [pump], truncated: false } };
    if (url === list + '/a-1') return { data: stored.one };
    if (url === '/api/v1/fields?include_geometry=false' && fields) return { data: fields };
    throw new Error('unexpected ' + url);
  });
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><FarmAssets equipment={[]} /></QueryClientProvider>);
  fireEvent.click(screen.getByRole('button', { name: /أصول المزرعة/ }));
  fireEvent.click(await screen.findByRole('button', { name: pump.name }));
  await screen.findByText('لم يُسجَّل ما رُكّب بعد.');
  return stored;
}
const write = (label: string, value: string) => fireEvent.change(screen.getByLabelText(new RegExp('^' + label.replace(/[()]/g, '\\$&'))), { target: { value } });
const save = () => screen.getByRole('button', { name: 'حفظ التصميم' });
async function fill() {
  fireEvent.click(screen.getByRole('button', { name: 'إدخال تصميم' }));
  await screen.findByLabelText('إدخال تصميم');
  write('المخطط أو الوثيقة', ' مخطط ٧ ');
  write('تاريخ إصدار المخطط', '2026-12-01');
  write('التدفق (ل/ث)', '٢٠٫٥');
}

it('sends what the drawing states, for the farm’s own field, and shows it with the asset', async () => {
  const stored = await open();
  const post = vi.spyOn(kongApi, 'post').mockImplementation(async () => {
    stored.one = { ...detail, designs: [design] };
    return { data: { newer_design_exists: false } };
  });
  await fill();
  expect(screen.queryByRole('option', { name: 'حقل الجنوب' })).not.toBeInTheDocument();
  fireEvent.click(save());
  expect(await screen.findByText('حُفظ التصميم.')).toBeInTheDocument();
  expect(await screen.findByText(/مخطط ٧ ·/)).toBeInTheDocument();
  expect(screen.queryByLabelText('إدخال تصميم')).not.toBeInTheDocument();
  expect(post).toHaveBeenCalledExactlyOnceWith('/api/v1/irrigation/engineering/commissioning/certificates', {
    record: 'asset_design', asset_id: 'a-1', field_id: 'f-1', quantities: { flow_lps: 20.5 },
    source_reference: 'مخطط ٧', observed_at: '2026-12-01T00:00:00Z',
  }, { expectedAuthScope: JSON.stringify(['tenant', '6']) });
});

it.each([
  ['no quantity', 'التدفق (ل/ث)', ''],
  ['zero', 'التدفق (ل/ث)', '0'],
  ['a negative quantity', 'الضغط (بار)', '-4'],
  ['words', 'الضغط (بار)', 'أربعة'],
  ['an efficiency in percent', 'كفاءة الإضافة (من 1)', '85'],
  ['no document', 'المخطط أو الوثيقة', ' ٧ '],
  ['no date', 'تاريخ إصدار المخطط', ''],
  ['a drawing of the future', 'تاريخ إصدار المخطط', '2999-01-01'],
])('does not send %s', async (_name, label, value) => {
  await open();
  const post = vi.spyOn(kongApi, 'post');
  await fill();
  expect(save()).toBeEnabled();
  write(label, value);
  expect(save()).toBeDisabled();
  await act(async () => { fireEvent.submit(screen.getByLabelText('إدخال تصميم')); });
  expect(post).not.toHaveBeenCalled();
});

it('asks which field when the farm has several', async () => {
  await open({ fields: [north, { ...north, field_id: 'f-2', name_ar: 'حقل البن' }] });
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: { newer_design_exists: false } });
  await fill();
  expect(save()).toBeDisabled();
  write('الحقل الذي يخدمه الأصل', 'f-2');
  fireEvent.click(save());
  expect(await screen.findByText('حُفظ التصميم.')).toBeInTheDocument();
  expect(post.mock.calls[0][1]).toMatchObject({ field_id: 'f-2' });
});

it('says that an earlier design sent again does not become the newest', async () => {
  await open();
  vi.spyOn(kongApi, 'post').mockResolvedValue({ data: { newer_design_exists: true } });
  await fill();
  fireEvent.click(save());
  expect(await screen.findByText(/محفوظ من قبل، وسُجّل بعده تصميم أحدث/)).toBeInTheDocument();
  expect(screen.queryByText('حُفظ التصميم.')).not.toBeInTheDocument();
});

it.each([
  ['a named refusal', { status: 422, data: { detail: { error: 'design_not_for_asset' } } }, 'يضع هذا الأصل في حقل آخر'],
  ['a refusal both services use', { status: 409, data: { detail: { error: 'asset_retired' } } }, 'الأصل متقاعد'],
  ['a refusal in plain text', { status: 404, data: { detail: 'field_not_found' } }, 'لم يُعثر على الحقل المختار'],
  ['a refusal in the service’s own Arabic', { status: 404, data: { detail: 'الحقل غير موجود ضمن هذا المستأجِر' } }, 'الحقل غير موجود ضمن هذا المستأجِر'],
  ['a failure of the service', { status: 503, data: { detail: 'field_not_found' } }, 'لا تكرّر التصميم'],
  ['a value the record does not take', { status: 422, data: { detail: [{ msg: 'x' }] } }, 'قيمة لا يقبلها السجل'],
  ['a lost answer', undefined, 'لا تكرّر التصميم'],
])('names %s and keeps what was typed', async (_name, response, text) => {
  await open();
  vi.spyOn(kongApi, 'post').mockRejectedValue(Object.assign(new Error('x'), { response }));
  await fill();
  fireEvent.click(save());
  expect(await screen.findByRole('alert')).toHaveTextContent(text);
  expect(screen.getByLabelText(/^التدفق/)).toHaveValue('٢٠٫٥');
  await waitFor(() => expect(save()).toBeEnabled());
});

it.each([
  ['a worker', { role: 'worker' }],
  ['a retired asset', { one: { ...detail, status: 'retired' } }],
  ['a road', { one: { ...detail, kind: 'road' } }],
  ['a building', { one: { ...detail, kind: 'building' } }],
])('offers no design for %s', async (_name, options) => {
  await open(options);
  expect(screen.queryByRole('button', { name: 'إدخال تصميم' })).not.toBeInTheDocument();
});

it.each([
  ['the fields cannot be read', null, 'تعذّر جلب حقول المزرعة'],
  ['the farm has no field', [south], 'لا حقول في هذه المزرعة'],
])('says so when %s', async (_name, fields, text) => {
  await open({ fields });
  fireEvent.click(screen.getByRole('button', { name: 'إدخال تصميم' }));
  expect(await screen.findByText(new RegExp(text))).toBeInTheDocument();
  expect(screen.queryByLabelText('إدخال تصميم')).not.toBeInTheDocument();
});

it('sends once while the answer is awaited, and says that nobody reviews a design', async () => {
  await open();
  let answer: (value: unknown) => void = () => {};
  const post = vi.spyOn(kongApi, 'post').mockImplementation(() => new Promise(resolve => { answer = resolve as typeof answer; }));
  await fill();
  expect(screen.getByText(/يُحفظ التصميم كما تُدخله دون مراجعة/)).toHaveTextContent('حفظه لا يُصدر شهادة تشغيل.');
  fireEvent.click(save());
  await waitFor(() => expect(save()).toBeDisabled());
  fireEvent.click(save());
  await act(async () => { answer({ data: { newer_design_exists: false } }); });
  expect(post).toHaveBeenCalledOnce();
  expect(await screen.findByText('حُفظ التصميم.')).toBeInTheDocument();
});

it('shows the day a drawing was issued, whatever the reader’s time zone', async () => {
  const day = (value: string) => new Date(value).toLocaleDateString('ar', { timeZone: 'UTC' });
  await open({ one: { ...detail, designs: [design] } });
  const shown = screen.getByText(/مخطط ٧ ·/).textContent ?? '';
  expect(shown).toContain('· ' + day(design.observed_at) + ' ·');
});
