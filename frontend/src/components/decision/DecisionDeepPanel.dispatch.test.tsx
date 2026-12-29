import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import DispatchReviewPanel from './DispatchReviewPanel';

const ctx = vi.hoisted(() => ({ fieldId: 'f1', post: vi.fn() }));
const seasonData = vi.hoisted(() => vi.fn(() => ({ data: [] as object[] })));
vi.mock('../../hooks/useApi', async original => ({
  ...(await original<Record<string, unknown>>()), useSeasons: seasonData,
}));
vi.mock('../../hooks/useSelectedField', () => ({ useSelectedField: () => ({ fieldId: ctx.fieldId }) }));
vi.mock('../../services/api', async original => ({
  ...(await original<Record<string, unknown>>()), kongApi: { post: ctx.post },
}));
afterEach(() => { cleanup(); ctx.post.mockReset(); ctx.fieldId = 'f1'; });

function start() {
  const client = new QueryClient();
  const tree = () => <QueryClientProvider client={client}><DispatchReviewPanel /></QueryClientProvider>;
  const view = render(tree());
  fireEvent.change(screen.getByLabelText('معرّف التوصية'), { target: { value: 'rec' } });
  fireEvent.click(screen.getByText('عاين (بلا تنفيذ)'));
  return () => view.rerender(tree());
}

it.each([
  ['ميزة موزِّع القرار غير مُفعَّلة (اضبط SAHOOL_DECISION_DISPATCH).', /ميزة التوزيع غير مفعّلة/],
  ['field not found', /العثور على المورد/],
] as const)('distinguishes the saved 404 detail %s', async (detail, message) => {
  ctx.post.mockRejectedValueOnce({ response: { status: 404, data: { detail } } });
  start();
  await screen.findByText(message);
  expect(screen.queryByText('سجّل التقييم فقط')).toBeNull();
  expect(ctx.post.mock.calls[0][0]).toBe('/api/v1/decision/dispatch/evaluate');
});

it('requires a plan for READY and forgets the result on field change', async () => {
  ctx.post.mockResolvedValueOnce({ data: { dry_run: true, state: 'ready' } });
  const refresh = start();
  await screen.findByText(/يلزم تفويض الخادم/);
  expect(screen.getByRole('link').getAttribute('href')).toBe('/fields/f1/workspace?tab=irrigation');
  expect(screen.queryByText('سجّل التقييم فقط')).toBeNull();
  ctx.fieldId = 'f2';
  refresh();
  expect(screen.queryByRole('link')).toBeNull();
  expect((screen.getByLabelText('معرّف التوصية') as HTMLInputElement).value).toBe('');
  expect(ctx.post).toHaveBeenCalledTimes(1);
});

it('records pending once, then displays the 409 without claiming delivery', async () => {
  ctx.post.mockResolvedValueOnce({ data: { dry_run: true, state: 'pending_approval' } })
    .mockRejectedValueOnce({ response: { status: 409, data: { detail: {
      code: 'server_dispatch_authorization_required',
      required_path: '/v1/dispatch-authorizations/{dispatch_authorization_id}/execute',
    } } } });
  start();
  await screen.findByText(/بانتظار موافقة/);
  const save = screen.getByText('سجّل التقييم فقط');
  fireEvent.click(save);
  fireEvent.click(save);
  await screen.findByText(/يلزم تفويض الخادم/);
  expect(screen.queryByText(/أُدرج|سُجّل التقييم/)).toBeNull();
  expect(ctx.post.mock.calls).toHaveLength(2);
  expect(ctx.post.mock.calls[1]).toEqual(['/api/v1/decision/dispatch/execute', {
    recommendation_id: 'rec', field_id: 'f1', action_type: 'irrigation',
    risk_level: 'MEDIUM', has_governing_data: true,
  }]);
});

it('invalidates the previous preview after editing its inputs', async () => {
  ctx.post.mockResolvedValueOnce({ data: { dry_run: true, state: 'blocked' } });
  start();
  await screen.findByText('سجّل التقييم فقط');
  fireEvent.change(screen.getByLabelText('درجة الخطر'), { target: { value: 'HIGH' } });
  expect(screen.queryByText('سجّل التقييم فقط')).toBeNull();
});

it('links the authorized workspace with the confirmed field season and no action payload', async () => {
  ctx.post.mockResolvedValueOnce({ data: { dry_run: true, state: 'ready' } });
  seasonData.mockReturnValueOnce({ data: [{ field_id: 'f1', season_id: 's/1', status: 'active' }] });
  start();
  expect((await screen.findByRole('link')).getAttribute('href'))
    .toBe('/fields/f1/workspace?tab=irrigation&season_id=s%2F1');
});
