import { act, cleanup, render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { PriorityQueuePanel } from './PriorityQueuePanel';
import FieldWorkspacePriorityPanel from '../FieldWorkspacePriorityPanel';

const ctx = vi.hoisted(() => ({ get: vi.fn(), account: vi.fn(() => 'u1') }));
vi.mock('../../services/api/client', () => ({ kongApi: { get: ctx.get } }));
vi.mock('../../hooks/useAuth', () => ({ useAuthSessionQueryIdentity: () => ['t', ctx.account(), 1] }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: () => JSON.stringify(['t', ctx.account()]) }));
afterEach(() => { cleanup(); ctx.get.mockReset(); ctx.account.mockReset(); });

function mount(field: string) {
  const client = new QueryClient();
  const tree = (id: string, layers = true) => (
    <QueryClientProvider client={client}>
      <div data-testid="map">
        {layers && <><span>معدة</span><span>محور</span></>}
        <PriorityQueuePanel fieldId={id} />
      </div>
      <div data-testid="workspace"><FieldWorkspacePriorityPanel fieldId={id} /></div>
    </QueryClientProvider>
  );
  const { rerender } = render(tree(field));
  return (id: string, layers?: boolean) => rerender(tree(id, layers));
}
function response(field_id: string, titles: string[]) {
  return { data: { scope: 'field', field_id, items: titles.map((title_ar, i) => ({
    id: String(8 - i), field_id, type: i === 0 ? 'alert' : 'task', title_ar,
  })) } };
}

it('keeps equipment, pivots and changes to visible layers out of field tasks', async () => {
  ctx.get.mockResolvedValueOnce(response('a', []));
  const change = mount('a');
  expect(await screen.findAllByText('لا توجد أولويات محفوظة')).toHaveLength(2);
  change('a', false);
  expect(screen.getAllByText('العناصر المعروضة 0')).toHaveLength(2);
  expect(ctx.get).toHaveBeenCalledTimes(1);
});

it('shares one ordered response and ignores late delivery for another field', async () => {
  let finish!: (value: unknown) => void;
  ctx.get.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
    .mockResolvedValueOnce(response('b', ['تنبيه رش', 'مهمة ري']));
  const change = mount('a');
  change('b');
  await screen.findAllByText('تنبيه رش');
  await act(async () => finish(response('a', ['تنبيه الحقل السابق'])));
  expect(screen.queryByText('تنبيه الحقل السابق')).toBeNull();
  for (const id of ['map', 'workspace']) {
    const panel = within(screen.getByTestId(id));
    expect(panel.getAllByRole('listitem').map(el => el.dataset.priorityId)).toEqual(['8', '7']);
    expect(panel.getByText('العناصر المعروضة 2')).toBeTruthy();
  }
  expect(ctx.get.mock.calls.map(([url]) => url)).toEqual([
    '/api/v1/fields/a/priority-queue', '/api/v1/fields/b/priority-queue',
  ]);
});

it('rejects a mismatched field and never reuses data after a session change', async () => {
  ctx.get.mockResolvedValueOnce(response('a', ['معلومة خاصة']))
    .mockResolvedValueOnce(response('other', ['حقل غير مطابق']));
  const change = mount('a');
  await screen.findAllByText('معلومة خاصة');
  ctx.account.mockReturnValue('u2');
  change('a');
  expect(screen.queryByText('معلومة خاصة')).toBeNull();
  await screen.findAllByText('تعذّر تحميل أولوية الحقل');
  expect(screen.queryByText('حقل غير مطابق')).toBeNull();
});

it('does not claim an empty queue when the sources are degraded', async () => {
  ctx.get.mockResolvedValueOnce({ data: { ...response('a', []).data, degraded: true, warning_ar: 'مصدر ناقص' } });
  mount('a');
  expect(await screen.findAllByText('مصدر ناقص')).toHaveLength(2);
  expect(screen.queryByText('لا توجد أولويات محفوظة')).toBeNull();
});

it('restarts both views when priorities move across pages while a shared fetch is pending', async () => {
  const ids = Array.from({ length: 125 }, (_, i) => String(i));
  const updated = ['124', ...ids.slice(0, -1)];
  const page = (order: string[], offset: number, snapshot: string) => ({
    data: {
      scope: 'field', field_id: 'a', snapshot, next_offset: offset + 20 < order.length ? offset + 20 : null,
      items: order.slice(offset, offset + 20).map(id => ({
        id, field_id: 'a', type: 'task', title_ar: 'مهمة ' + id,
      })),
    },
  });
  let resolvePage!: (result: unknown) => void;
  ctx.get.mockResolvedValueOnce(page(ids, 0, 'before'))
    .mockReturnValueOnce(new Promise(resolve => { resolvePage = resolve; }))
    .mockImplementation((_url: string, options) => Promise.resolve(page(updated, options.params?.offset ?? 0, 'after')));
  mount('a');
  const more = () => screen.getAllByRole('button', { name: 'عرض المزيد من الأولويات' });
  expect(await screen.findAllByText('مهمة 0')).toHaveLength(2);
  const [map, workspace] = more();
  act(() => {
    map.click();
    workspace.click();
  });
  expect(ctx.get).toHaveBeenCalledTimes(2);
  await act(async () => resolvePage(page(updated, 20, 'after')));
  expect(await screen.findAllByText('مهمة 124')).toHaveLength(2);
  expect(screen.queryByText('مهمة 19')).toBeNull();
  for (let offset = 20; offset < updated.length; offset += 20) {
    act(() => more()[(offset / 20) % 2].click());
    const count = Math.min(offset + 20, updated.length);
    expect(await screen.findAllByText('العناصر المعروضة ' + count)).toHaveLength(2);
  }
  expect(screen.queryByText('عرض المزيد من الأولويات')).toBeNull();
  for (const id of ['map', 'workspace']) {
    const rows = screen.getByTestId(id).querySelectorAll<HTMLElement>('[data-priority-id]');
    expect(Array.from(rows, row => row.dataset.priorityId)).toEqual(updated);
  }
  expect(ctx.get.mock.calls.map(([, options]) => options.params?.offset ?? 0))
    .toEqual([0, 20, 0, 20, 40, 60, 80, 100, 120]);
});

it.each([502, 503, 504])('keeps confirmed priorities on a %i next-page failure and retries only the missing page', async (status) => {
  const page = (id: string, next: number | null) => ({
    data: { scope: 'field', field_id: 'a', snapshot: 'same', next_offset: next,
      items: [{ type: 'task', id, field_id: 'a', title_ar: 'مهمة ' + id }] },
  });
  ctx.get.mockResolvedValueOnce(page('1', 1))
    .mockRejectedValueOnce({ response: { status } })
    .mockResolvedValueOnce(page('2', null));
  mount('a');
  const more = await screen.findAllByRole('button', { name: 'عرض المزيد من الأولويات' });
  act(() => more[0].click());
  const retry = await screen.findAllByRole('button', { name: 'إعادة تحميل الصفحة التالية' });
  expect(screen.getAllByText('مهمة 1')).toHaveLength(2);
  expect(screen.getAllByText(/تعذّر تحميل المزيد/)).toHaveLength(2);
  act(() => retry[1].click());
  expect(await screen.findAllByText('مهمة 2')).toHaveLength(2);
  expect(screen.queryByText(/تعذّر تحميل المزيد/)).toBeNull();
  expect(ctx.get.mock.calls.map(([, request]) => request.params?.offset)).toEqual([undefined, 1, 1]);
});

it.each([401, 403])('hides previous rows when the next page responds with %i', async (status) => {
  ctx.get.mockResolvedValueOnce({ data: {
    ...response('a', ['مهمة سابقة']).data, snapshot: 'before', next_offset: 1,
  } }).mockRejectedValueOnce({ response: { status } });
  mount('a');
  const more = await screen.findAllByRole('button', { name: 'عرض المزيد من الأولويات' });
  act(() => more[0].click());
  await screen.findAllByText('لا تملك صلاحية عرض أولوية الحقل');
  expect(screen.queryByText('مهمة سابقة')).toBeNull();
  expect(screen.queryByText('إعادة تحميل الصفحة التالية')).toBeNull();
});
