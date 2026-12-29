import { act, cleanup, render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { PriorityQueuePanel } from './PriorityQueuePanel';
import FieldWorkspacePriorityPanel from '../FieldWorkspacePriorityPanel';

const ctx = vi.hoisted(() => ({ get: vi.fn(), account: 'u1' }));
vi.mock('../../services/api/client', () => ({ kongApi: { get: ctx.get } }));
vi.mock('../../hooks/useAuth', () => ({ useAuthSessionQueryIdentity: () => ['t', ctx.account, 1] }));
vi.mock('../../lib/authStorage', () => ({ getAuthScope: () => JSON.stringify(['t', ctx.account]) }));
function selectAccount(account: string) { ctx.account = account; }
afterEach(() => { cleanup(); ctx.get.mockReset(); selectAccount('u1'); });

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
  selectAccount('u2');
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
