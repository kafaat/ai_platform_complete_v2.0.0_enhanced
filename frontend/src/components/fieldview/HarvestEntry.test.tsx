import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../../hooks/useAuth';
import { kongApi } from '../../services/api/client';
import HarvestTraceabilityCard from './HarvestTraceabilityCard';

const scope = { field_id: 'f1', season_id: 's1' };
const path = '/api/v1/fields/f1/seasons/s1/harvest-reconciliation';
const reviewPath = '/api/v1/harvest-lots?field_id=f1&season_id=s1&review=true';
const lot = { harvest_lot_id: 'lot-A', crop: 'wheat', harvest_date: '2024-06-05', quantity_kg: 4000,
  weighed: true, harvest_events: 1, status: 'harvested' };
const sale = { harvest_lot_id: 'lot-A', custody_event_id: 73, quantity_kg: 100,
  occurred_at: '2024-06-06T09:30:00+00:00', status: 'unpriced', receipt_line: null };
const adoptionDigest = 'f07a'.repeat(16);
const state = { ...scope, status: 'active', crops: ['wheat'], sowing_date: '2024-01-01', season_end: null,
  area_ha: 3, sealed: false, harvested_area_ha: null, ledger_enabled: true, lots: [lot], sales: [sale] };
const result = { ...scope, crop: 'wheat', quantity_kg: 4000, sold_quantity_kg: 100, harvested_area_ha: 2,
  actual_yield_t_ha: 2, actual_yield_kg_ha: 2000, harvest_digest: 'a'.repeat(64), replayed: false,
  posted_sales: [73], reversed_sales: [], economics: { available: false, reason: 'incomplete_costs' } };
const at = '2024-06-05T13:15';
const iso = new Date(at).toISOString();
const auth = { expectedAuthScope: JSON.stringify(['t1', '17']) };
const openLabel = 'تسجيل الحصاد والبيع';
const click = async (name: string) => {
  const button = await screen.findByRole('button', { name });
  await act(async () => { fireEvent.click(button); });
};
const fill = (name: RegExp, value: string) => fireEvent.change(screen.getByLabelText(name), { target: { value } });
const review = () => click('مراجعة العملية');
const confirm = () => click('تأكيد التسجيل');

function setup(changes: Record<string, unknown> = {}, role = 'owner') {
  const user = { id: 17, email: 'harvest@example.test', role, tenant_id: 't1' };
  const token = 'session-fixture';
  sessionStorage.setItem('sahool_access_token', token);
  sessionStorage.setItem('sahool_tenant_id', 't1');
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({ tenantId: 't1', token, user, isAuthenticated: true, isDemoMode: false });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const get = vi.spyOn(kongApi, 'get').mockImplementation(async url => {
    if (url === reviewPath) return { data: { ...state, ...changes } };
    if (url.endsWith('/seasons')) return { data: [state, { ...state, season_id: 's2', status: 'closed' }] };
    if (url.endsWith('/input-traceability')) return { data: { ...scope, state: 'no_inputs' } };
    return { data: [] };
  });
  const post = vi.spyOn(kongApi, 'post').mockRejectedValue(new Error('unexpected write'));
  render(<QueryClientProvider client={client}><HarvestTraceabilityCard fieldId="f1" seasonId="s1" /></QueryClientProvider>);
  return { get, post, client };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  sessionStorage.clear();
  useAuthStore.setState(useAuthStore.getInitialState());
});

it.each(['viewer', 'worker', 'agronomist', 'unexpected'])('withholds finance and custody writes for %s', async role => {
  const { get } = setup({}, role);
  await screen.findByText('لا دفعات حصاد مسجّلة للنطاق الحالي.');
  expect(screen.queryByText(openLabel)).toBeNull();
  expect(get.mock.calls.map(([url]) => url)).not.toContain(reviewPath);
});

it('creates the lot and matching custody only after review, retrying just the missing stage', async () => {
  const { get, post } = setup({ lots: [], sales: [] }, 'manager');
  post.mockResolvedValueOnce({ data: { ...scope, ...lot } })
    .mockRejectedValueOnce(new Error('lost response'))
    .mockResolvedValueOnce({ data: { ...lot, event_type: 'harvest', occurred_at: iso, custody_event_id: 18 } });
  await click(openLabel);
  await click('دفعة حصاد جديدة');
  expect(get).toHaveBeenCalledWith(reviewPath, expect.objectContaining(auth));
  fill(/تاريخ الحصاد/, lot.harvest_date);
  fill(/وزن الدفعة/, '٤٠٠٠');
  fill(/وقت الوزن/, at);
  await review();
  expect(post).not.toHaveBeenCalled();
  await confirm();
  await click('إعادة المحاولة بنفس البيانات');
  await screen.findByText(/تم تسجيل الوزن/);
  expect(post).toHaveBeenCalledTimes(3);
  const [[url, body, config], second, retry] = post.mock.calls;
  expect(url).toBe('/api/v1/harvest-lots');
  expect(body).toEqual({ ...scope, crop: 'wheat', quantity_kg: 4000, harvest_date: lot.harvest_date });
  expect(config).toMatchObject(auth);
  expect(second[0]).toBe('/api/v1/harvest-lots/lot-A/custody-events');
  expect(second[1]).toEqual({ event_type: 'harvest', quantity_kg: 4000, occurred_at: iso });
  expect(second[2]).toMatchObject(auth);
  expect(config?.headers?.['Idempotency-Key']).toMatch(/^[a-f0-9-]{36}$/);
  expect(second[2]?.headers?.['Idempotency-Key']).not.toEqual(config?.headers?.['Idempotency-Key']);
  expect(retry).toEqual(second);
});

it('never creates another lot after a lost lot response, and rejects a different owner receipt', async () => {
  const { post } = setup({ lots: [], sales: [] });
  post.mockRejectedValueOnce(new Error('timeout')).mockResolvedValueOnce({ data: { ...scope, ...lot, field_id: 'other' } });
  await click(openLabel);
  await click('دفعة حصاد جديدة');
  fill(/تاريخ الحصاد/, lot.harvest_date);
  fill(/وزن الدفعة/, '4000');
  fill(/وقت الوزن/, at);
  await review();
  await confirm();
  await click('إعادة المحاولة بنفس البيانات');
  await screen.findByRole('alert');
  expect(post.mock.calls[0]).toEqual(post.mock.calls[1]);
  expect(post).toHaveBeenCalledTimes(2);
});

it('resumes an unweighed lot and blocks the final seal until weighed', async () => {
  const { post } = setup({ lots: [{ ...lot, weighed: false, harvest_events: 0 }], sales: [] });
  await click(openLabel);
  await click('استكمال الوزن');
  expect(screen.queryByText('تثبيت الحصاد')).toBeNull();
  fill(/وقت الوزن/, at);
  await review();
  await confirm();
  await screen.findByRole('alert');
  expect(post.mock.calls[0][0]).toBe('/api/v1/harvest-lots/lot-A/custody-events');
  expect(post.mock.calls[0][1]).toEqual({ event_type: 'harvest', quantity_kg: 4000, occurred_at: iso });
});

it('allows a physical sale without a ledger, validates the balance, and reuses the event key', async () => {
  const { post } = setup({ ledger_enabled: false, sales: [{ ...sale, status: null, receipt_line: null }] });
  const sold = '2024-06-07T08:30';
  const event = { event_type: 'sales', quantity_kg: 3900, occurred_at: new Date(sold).toISOString() };
  post.mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce({
    data: { ...event, harvest_lot_id: 'lot-A', custody_event_id: 80 },
  });
  await click(openLabel);
  await click('تسجيل بيع');
  expect(screen.queryByText('إضافة إيصال')).toBeNull();
  fill(/وقت البيع/, sold);
  for (const invalid of ['3900.01', '0.001', '1e3', '-4', '0']) {
    fill(/الوزن المباع/, invalid);
    await review();
    expect(screen.queryByText('تأكيد التسجيل')).toBeNull();
  }
  fill(/الوزن المباع/, '3900');
  await review();
  expect(post).not.toHaveBeenCalled();
  await confirm();
  await click('إعادة المحاولة بنفس البيانات');
  await screen.findByText(/تم تسجيل البيع في الحيازة/);
  expect(post.mock.calls[0]).toEqual(post.mock.calls[1]);
  expect(post.mock.calls[0][1]).toEqual(event);
  expect(post).toHaveBeenCalledTimes(2);
});

it('posts a receipt for the selected event with the full lot set and exact decimals, never a second sale', async () => {
  const { post } = setup({ lots: [lot, { ...lot, harvest_lot_id: 'lot-B', quantity_kg: 4400 }] });
  post.mockRejectedValueOnce(new Error('timeout')).mockResolvedValueOnce({ data: { ...result, quantity_kg: 8400,
    actual_yield_t_ha: 4.2, actual_yield_kg_ha: 4200, posted_sales: [], replayed: true } });
  await click(openLabel);
  await click('إضافة إيصال');
  fill(/المساحة المحصودة/, '2');
  fill(/مرجع سطر الإيصال/, 'INV-42:1');
  fill(/سعر الكيلوغرام/, '12.0012345');
  fill(/رمز العملة/, 'yer');
  await review();
  expect(screen.queryByText('تأكيد التسجيل')).toBeNull();
  fill(/سعر الكيلوغرام/, '12.001234');
  await review();
  expect(screen.getByText(/يتعذر إضافة دفعات/)).toBeInTheDocument();
  expect(post).not.toHaveBeenCalled();
  await confirm();
  await click('إعادة المحاولة بنفس البيانات');
  await screen.findByText(/4.2 طن/);
  expect(screen.getByText(/سبق تسجيل/)).toBeInTheDocument();
  expect(post.mock.calls[0]).toEqual([path, { lot_ids: ['lot-A', 'lot-B'], harvested_area_ha: '2',
    sales: [{ custody_event_id: 73, receipt_line: 'INV-42:1', currency: 'YER', unit_price: '12.001234' }] },
    expect.objectContaining(auth)]);
  expect(post.mock.calls[0]).toEqual(post.mock.calls[1]);
  expect(post).toHaveBeenCalledTimes(2);
});

it('reverses an existing receipt with a new reference and a reason and keeps the sealed area', async () => {
  const { post } = setup({ sealed: true, harvested_area_ha: 2, sales: [{ ...sale, status: 'posted', receipt_line: 'old' }] });
  post.mockResolvedValueOnce({ data: { ...result, reversed_sales: [73], posted_sales: [] } });
  await click(openLabel);
  await click('عكس الإيراد');
  expect(screen.queryByLabelText(/المساحة المحصودة/)).toBeNull();
  expect(screen.queryByText('دفعة حصاد جديدة')).toBeNull();
  fill(/مرجع سطر الإيصال/, 'old');
  fill(/سبب العكس/, 'رد المبلغ');
  await review();
  expect(screen.queryByText('تأكيد التسجيل')).toBeNull();
  fill(/مرجع سطر الإيصال/, 'new');
  await review();
  expect(screen.getByText(/لا يعيد/)).toBeInTheDocument();
  await confirm();
  await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  expect(post.mock.calls[0][1]).toEqual({ lot_ids: ['lot-A'], harvested_area_ha: '2',
    reversals: [{ custody_event_id: 73, receipt_line: 'new', posted_receipt_line: 'old', reason: 'رد المبلغ' }] });
});

it('posts a reversed sale again under a new receipt', async () => {
  const { post } = setup({ sealed: true, harvested_area_ha: 2, sales: [{ ...sale, status: 'reversed', receipt_line: 'old' }] });
  post.mockResolvedValueOnce({ data: result });
  await click(openLabel);
  await click('تصحيح الإيصال');
  fill(/سعر/, '13');
  fill(/العملة/, 'yer');
  fill(/مرجع سطر الإيصال/, 'new');
  await review();
  await confirm();
  await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  expect(post.mock.calls[0][1]).toEqual({ lot_ids: ['lot-A'], harvested_area_ha: '2',
    sales: [{ custody_event_id: 73, receipt_line: 'new', currency: 'YER', unit_price: '13',
      replaces_receipt_line: 'old' }] });
});

it.each([{ season_id: 'wrong' }, { crops: ['wheat', 'maize'] }, { field_id: 'wrong' },
  { sales: [{ ...sale, harvest_lot_id: 'other' }] }, { lots: [lot, lot] }])('refuses invalid review data %j', async changes => {
  const { post } = setup(changes);
  await click(openLabel);
  await screen.findByRole('alert');
  expect(screen.queryByText('دفعة حصاد جديدة')).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

it('discards a pending review on a session change', async () => {
  const { post } = setup();
  await click(openLabel);
  await click('تثبيت الحصاد');
  fill(/المساحة المحصودة/, '2');
  await review();
  expect(screen.getByText('تأكيد التسجيل')).toBeInTheDocument();
  act(() => useAuthStore.setState({ token: 'new-session' }));
  expect(screen.queryByText('تأكيد التسجيل')).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

it('seals only the explicitly selected closed season and refreshes the ledger after confirmation', async () => {
  const { get, post, client } = setup();
  const refresh = vi.spyOn(client, 'invalidateQueries');
  await click(openLabel);
  await screen.findByText('تثبيت الحصاد');
  const latePath = reviewPath.replace('season_id=s1', 'season_id=s2');
  get.mockResolvedValueOnce({ data: { ...state, status: 'closed', season_id: 's2', season_end: '2024-07-12' } });
  post.mockResolvedValueOnce({ data: { ...result, season_id: 's2', posted_sales: [] } });
  fireEvent.change(screen.getByLabelText('موسم التسجيل'), { target: { value: 's2' } });
  await click('تثبيت الحصاد');
  expect(get).toHaveBeenCalledWith(latePath, expect.objectContaining(auth));
  expect(screen.getByLabelText('موسم التسجيل')).toBeDisabled();
  fill(/المساحة المحصودة/, '3.01');
  await review();
  expect(screen.queryByText('تأكيد التسجيل')).toBeNull();
  fill(/المساحة المحصودة/, '٢');
  await review();
  expect(post).not.toHaveBeenCalled();
  await confirm();
  await screen.findByText(/تم تثبيت الحصاد/);
  expect(post.mock.calls).toEqual([[path.replace('/s1/', '/s2/'), { lot_ids: ['lot-A'], harvested_area_ha: '2' }, auth]]);
  expect(refresh).toHaveBeenCalledWith({ queryKey: ['season-profitability'] });
  expect(refresh).toHaveBeenCalledWith({ queryKey: ['seasons'] });
});

it.each([403, 404])('stops after losing access to the farm (%i)', async status => {
  const { post } = setup();
  post.mockRejectedValueOnce({ isAxiosError: true, response: { status } });
  await click(openLabel);
  await click('تثبيت الحصاد');
  fill(/المساحة المحصودة/, '2');
  await review();
  await confirm();
  expect(await screen.findByRole('alert')).toHaveTextContent('المزرعة والموسم والصلاحية');
  expect(post).toHaveBeenCalledTimes(1);
  expect(screen.queryByText(/طن\/هكتار/)).toBeNull();
});

async function submitNew() {
  await click(openLabel);
  await click('دفعة حصاد جديدة');
  fill(/تاريخ الحصاد/, lot.harvest_date);
  fill(/وزن الدفعة/, '4000');
  fill(/وقت الوزن/, at);
  await review();
  await confirm();
}

it('does not send custody after the session changed during lot creation', async () => {
  const { post } = setup({ lots: [], sales: [] });
  let resolve!: (value: { data: typeof lot & typeof scope }) => void;
  post.mockReturnValueOnce(new Promise(r => { resolve = r; }));
  await submitNew();
  await act(async () => {
    useAuthStore.setState({ token: 'another-login' });
    resolve({ data: { ...lot, ...scope } });
  });
  expect(post).toHaveBeenCalledTimes(1);
  expect(screen.queryByText(/تم تسجيل الوزن/)).toBeNull();
});

it('surfaces a pre-harvest interval refusal without attempting an override or weight', async () => {
  const { post } = setup({ lots: [], sales: [] });
  post.mockRejectedValueOnce({ isAxiosError: true, response: { status: 409, data: { detail: { code: 'phi_not_elapsed' } } } });
  await submitNew();
  expect(await screen.findByRole('alert')).toHaveTextContent('فترة الأمان');
  expect(post.mock.calls).toHaveLength(1);
  expect(post.mock.calls[0][1]).not.toHaveProperty('phi_override');
});

it('reports missing spray evidence, and refuses false confirmation for an unsafe custody ID', async () => {
  const { post } = setup({ lots: [], sales: [] });
  post.mockResolvedValueOnce({ data: { ...scope, ...lot, phi_check: { limitations: ['phi_unknown'] } } })
    .mockResolvedValueOnce({ data: { ...lot, event_type: 'harvest', occurred_at: iso, custody_event_id: 2 ** 53 } });
  await submitNew();
  await screen.findByRole('alert');
  expect(screen.getByText(/فحص فترة الأمان/)).toBeInTheDocument();
  expect(screen.queryByText(/تم تسجيل الوزن/)).toBeNull();
});

it.each([2 ** 53, -1, 0, '73', 1.1])('rejects a non-positive or unsafe event ID %j before offering receipt posting', async id => {
  const { post } = setup({ sales: [{ ...sale, custody_event_id: id }] });
  await click(openLabel);
  await screen.findByRole('alert');
  expect(screen.queryByText('إضافة إيصال')).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

it('rejects a receipt that claims to credit a different sale', async () => {
  const { post } = setup({ sealed: true, harvested_area_ha: 2 });
  post.mockResolvedValueOnce({ data: { ...result, posted_sales: [999] } });
  await click(openLabel);
  await click('إضافة إيصال');
  fill(/مرجع سطر الإيصال/, 'INV-42:1');
  fill(/سعر الكيلوغرام/, '12');
  fill(/رمز العملة/, 'YER');
  await review();
  await confirm();
  await screen.findByRole('alert');
  expect(screen.queryByText(/تم تسجيل الإيراد/)).toBeNull();
});

it('blocks sealing while a lot without a season has no weight', async () => {
  setup({ adoption_digest: adoptionDigest, unassigned_lots: [{ ...lot, harvest_lot_id: 'hl-untagged', weighed: false, harvest_events: 0 }] });
  await click(openLabel);
  expect(await screen.findByText(/hl-untagged/)).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'استكمال الوزن' })).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'تثبيت الحصاد' })).toBeNull();
});

it('adds a lot without a season to the harvest only after a person confirms it', async () => {
  const { post } = setup({ adoption_digest: adoptionDigest, unassigned_lots: [{ ...lot, harvest_lot_id: 'hl-untagged', quantity_kg: 1000 }] });
  post.mockResolvedValueOnce({ data: { ...result, quantity_kg: 5000, posted_sales: [] } });
  await click(openLabel);
  expect(screen.queryByRole('button', { name: 'إضافة إيصال' })).toBeNull();
  await click('تثبيت الحصاد');
  fill(/المساحة المحصودة/, '2');
  await review();
  expect(screen.getByRole('alert')).toHaveTextContent('أكّد أن الدفعات');
  fireEvent.click(screen.getByLabelText(/أؤكد أن الدفعات/));
  await review();
  expect(screen.getByText(/2 دفعة على 2 هكتار/)).toBeInTheDocument();
  await confirm();
  await screen.findByText(/تم تثبيت الحصاد/);
  expect(post.mock.calls[0][1]).toEqual({ harvested_area_ha: '2', lot_ids: ['lot-A', 'hl-untagged'], adoption_digest: adoptionDigest });
});

it('seals a confirmed lot that was recorded without a crop', async () => {
  setup({ adoption_digest: adoptionDigest, unassigned_lots: [{ ...lot, harvest_lot_id: 'hl-untagged', crop: null }] });
  await click(openLabel);
  expect(await screen.findByRole('button', { name: 'تثبيت الحصاد' })).toBeInTheDocument();
});

it('keeps receipts of a sealed season open when a lot without a season turns up later', async () => {
  const { post } = setup({ sealed: true, harvested_area_ha: 2,
    unassigned_lots: [{ ...lot, harvest_lot_id: 'hl-late', weighed: false, harvest_events: 0 }] });
  post.mockResolvedValueOnce({ data: { ...result, replayed: true } });
  await click(openLabel);
  expect(await screen.findByText(/وُجدت بعد تثبيت الحصاد/)).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'استكمال الوزن' })).toBeNull();
  await click('إضافة إيصال');
  fill(/مرجع سطر الإيصال/, 'INV-9:1');
  fill(/سعر الكيلوغرام/, '12');
  fill(/رمز العملة/, 'yer');
  await review();
  await confirm();
  expect(post.mock.calls[0][1]).toMatchObject({ lot_ids: ['lot-A'], sales: [{ receipt_line: 'INV-9:1' }] });
  expect(post.mock.calls[0][1]).not.toHaveProperty('adoption_digest');
});

it.each(['reversed','unpriced'])('binds %s corrections to one receipt or manual entry', async status => {
  const reversed = status === 'reversed';
  const { post } = setup({ sealed: true, harvested_area_ha: 2,
    sales: [{ ...sale, status, receipt_line: reversed ? 'old' : null }] });
  post.mockResolvedValueOnce({ data: { ...result, economics: { available: false,
    excluded_currencies: ['USD'], farm_book: { excluded: [{ category: 'other', currency: 'YER', amount: '9000' }] } } } });
  await click(openLabel);
  await click(reversed ? 'تصحيح الإيصال' : 'إضافة إيصال');
  if (!reversed) fill(/معرّف إيراد يدوي/, 'manual-a');
  fill(/مرجع سطر الإيصال/, 'INV-42:1');
  fill(/سعر الكيلوغرام/, '12');
  fill(/رمز العملة/, 'yer');
  await review();
  await confirm();
  expect(await screen.findByText(/9000 YER/)).toHaveTextContent('USD');
  expect(post.mock.calls[0][1]).toMatchObject({ sales: [{ custody_event_id: 73, receipt_line: 'INV-42:1',
    unit_price: '12', currency: 'YER', ...(reversed ? { replaces_receipt_line: 'old' } : { manual_revenue_id: 'manual-a' }) }] });
});

it('declares income typed by hand as another sale with its own receipt', async () => {
  const typed = { revenue_id: 'rev_straw', revenue_date: '2024-06-01', product_name: 'تبن', amount: 500, currency: 'YER',
    beside_receipt_line: 'INV-1' };
  const { post } = setup({ sealed: true, harvested_area_ha: 2, typed_income: [typed],
    sales: [{ ...sale, status: 'posted', receipt_line: 'INV-1' }] });
  post.mockResolvedValueOnce({ data: { ...result, posted_sales: [], declared_income: ['rev_straw'] } });
  await click(openLabel);
  await click('هذا بيع مستقل');
  fill(/مرجع سطر الإيصال/, 'INV-1');
  await review();
  expect(screen.getByRole('alert')).toHaveTextContent('مرجع سطر');
  fill(/مرجع سطر الإيصال/, 'STRAW-1');
  await review();
  await confirm();
  expect(await screen.findByRole('status')).toHaveTextContent('تم تسجيل الإيراد اليدوي بيعاً مستقلاً.');
  expect(post.mock.calls[0][1]).toEqual({ harvested_area_ha: '2', lot_ids: ['lot-A'],
    typed_income: [{ revenue_id: 'rev_straw', receipt_line: 'STRAW-1', distinct_from_receipt_line: 'INV-1' }] });
});

const unassigned = { ...lot, harvest_lot_id: 'lot-U', crop: null, quantity_kg: 4400 };
const adopting = { unassigned_lots: [unassigned], adoption_digest: adoptionDigest };
it.each([null, '', '   '])('confirms an unassigned crop %j with the exact review digest', async crop => {
  const { post } = setup({ ...adopting, lots: [], sales: [], unassigned_lots: [{ ...unassigned, crop }] });
  post.mockResolvedValueOnce({ data: { ...result, quantity_kg: 4400, actual_yield_t_ha: 2.2,
    actual_yield_kg_ha: 2200, sold_quantity_kg: 0, posted_sales: [] } });
  await click(openLabel);
  await click('تثبيت الحصاد');
  const box = screen.getByRole('checkbox', { name: /أؤكد أن الدفعات/ });
  expect(box).not.toBeChecked();
  expect(screen.getByText('lot-U')).toBeInTheDocument();
  expect(screen.getByText(/المحصول المقترح/)).toHaveTextContent('wheat');
  fill(/المساحة المحصودة/, '2');
  await review();
  expect(await screen.findByRole('alert')).toHaveTextContent('أكّد');
  expect(screen.queryByText('تأكيد التسجيل')).toBeNull();
  fireEvent.click(box);
  await review();
  expect(screen.getByText('lot-U')).toBeInTheDocument();
  expect(screen.getByText(/المحصول المقترح/)).toHaveTextContent('wheat');
  expect(post).not.toHaveBeenCalled();
  await confirm();
  await screen.findByText(/2.2 طن/);
  expect(post.mock.calls).toEqual([[path, { lot_ids: ['lot-U'], harvested_area_ha: '2',
    adoption_digest: adoptionDigest }, auth]]);
});

it.each([
  { unassigned_lots: [{ ...unassigned, crop: 'rice' }] },
  { unassigned_lots: [{ ...unassigned, crop: '\t' }] },
  { unassigned_lots: [{ ...unassigned, crop: undefined }] },
  { unassigned_lots: [unassigned, unassigned] },
  { sales: [{ ...sale, harvest_lot_id: 'lot-U' }] },
  { unassigned_lot_ids: ['other'] },
])('blocks inconsistent candidate data %j', async changes => {
  const { post } = setup({ ...adopting, ...changes });
  await click(openLabel);
  await screen.findByRole('alert');
  expect(screen.queryByText('تثبيت الحصاد')).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

it.each([undefined, null, '', 'a'.repeat(63), 'F'.repeat(64), 'x'.repeat(64), '0'.repeat(65), [adoptionDigest]])(
  'refuses a candidate set without a valid adoption digest %j', async digest => {
    const { post } = setup({ ...adopting, adoption_digest: digest });
    await click(openLabel);
    await screen.findByRole('alert');
    expect(screen.queryByText('تثبيت الحصاد')).toBeNull();
    expect(post).not.toHaveBeenCalled();
  },
);

it('discards stale adoption after a 409 and requires fresh consent for the new review', async () => {
  const { get, post } = setup(adopting);
  post.mockRejectedValueOnce({ isAxiosError: true, response: { status: 409 } });
  await click(openLabel);
  await click('تثبيت الحصاد');
  const consent = () => screen.getByRole('checkbox', { name: /أؤكد أن الدفعات/ });
  fill(/المساحة المحصودة/, '2');
  fireEvent.click(consent());
  await review();
  await confirm();
  expect(await screen.findByRole('alert')).toHaveTextContent('الإسناد');
  expect(screen.queryByText('إعادة المحاولة بنفس البيانات')).toBeNull();
  expect(post).toHaveBeenCalledTimes(1);
  const updated = '5'.repeat(64);
  get.mockResolvedValueOnce({ data: { ...state, ...adopting, adoption_digest: updated } });
  await click('تحديث السجل');
  await click('تثبيت الحصاد');
  expect(consent()).not.toBeChecked();
  fill(/المساحة المحصودة/, '2');
  fireEvent.click(consent());
  await review();
  await confirm();
  expect(post.mock.calls.map(args => args[1])).toEqual([adoptionDigest, updated].map(adoption_digest =>
    ({ harvested_area_ha: '2', lot_ids: ['lot-A', 'lot-U'], adoption_digest })));
});

it('does not send an adoption digest when all lots already belong to this season', async () => {
  const { post } = setup({ unassigned_lot_ids: [], unassigned_lots: [], adoption_digest: null });
  await click(openLabel);
  await click('تثبيت الحصاد');
  expect(screen.queryByRole('checkbox')).toBeNull();
  fill(/المساحة المحصودة/, '2');
  await review();
  await confirm();
  expect(post.mock.calls[0][1]).toEqual({ harvested_area_ha: '2', lot_ids: ['lot-A'] });
});
