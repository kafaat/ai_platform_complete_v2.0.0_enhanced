import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../../hooks/useAuth';
import DispatchReviewPanel from './DispatchReviewPanel';

const ctx = vi.hoisted(() => ({ fieldId: vi.fn(() => 'f1'), post: vi.fn() }));
const seasonData = vi.hoisted(() => vi.fn(() => ({ data: [] as object[] })));
vi.mock('../../hooks/useApi', async original => ({
  ...(await original<Record<string, unknown>>()), useSeasons: seasonData,
}));
vi.mock('../../hooks/useSelectedField', () => ({ useSelectedField: () => ({ fieldId: ctx.fieldId() }) }));
vi.mock('../../services/api', async original => ({
  ...(await original<Record<string, unknown>>()), kongApi: { post: ctx.post },
}));
const user = { role: 'owner', id: 17, tenant_id: 'A', email: 'user17@example.invalid' };
// As the login does: a preview is sent only for the session that is also in storage.
beforeEach(() => {
  sessionStorage.setItem('sahool_access_token', 'test-token');
  sessionStorage.setItem('sahool_tenant_id', 'A');
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({ user, tenantId: 'A', isAuthenticated: true, token: 'test-token', isDemoMode: false });
});
afterEach(() => { cleanup(); ctx.post.mockReset(); ctx.fieldId.mockReset(); sessionStorage.clear(); });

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
  ctx.fieldId.mockReturnValue('f2');
  refresh();
  expect(screen.queryByRole('link')).toBeNull();
  expect((screen.getByLabelText('معرّف التوصية') as HTMLInputElement).value).toBe('');
  expect(ctx.post).toHaveBeenCalledTimes(1);
});

it.each(['pending_approval', 'blocked'])('E03 retired preview cannot post %s', async state => {
  ctx.post.mockResolvedValueOnce({ data: { dry_run: true, state } });
  start();
  await screen.findByText(/أُوقف الطابور القديم/);
  expect(screen.queryByText('سجّل التقييم فقط')).toBeNull();
  expect(ctx.post.mock.calls).toHaveLength(1);
  expect(ctx.post.mock.calls[0][0]).toBe('/api/v1/decision/dispatch/evaluate');
  fireEvent.change(screen.getByLabelText('درجة الخطر'), { target: { value: 'HIGH' } });
  expect(screen.queryByText(/أُوقف الطابور القديم/)).toBeNull();
});

it('links the authorized workspace with the confirmed field season and no action payload', async () => {
  ctx.post.mockResolvedValueOnce({ data: { dry_run: true, state: 'ready' } });
  seasonData.mockReturnValueOnce({ data: [{ field_id: 'f1', season_id: 's/1', status: 'active' }] });
  start();
  expect((await screen.findByRole('link')).getAttribute('href'))
    .toBe('/fields/f1/workspace?tab=irrigation&season_id=s%2F1');
});
