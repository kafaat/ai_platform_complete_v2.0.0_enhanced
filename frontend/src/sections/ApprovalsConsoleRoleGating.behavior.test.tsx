// Role gating and identity binding in the approvals console.
// Each case names the surviving mutation from lab receipt 1790-v1 that it kills:
// C2 management decisions read for every role, C3 review queue read and shown for every
// role, C4 dispatch section shown for every role, C5 no remount on an identity change,
// Q3 the approvals query enabled without an authenticated identity.
import { onlineManager, QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { kongApi } from '../services/api';
import ApprovalsConsolePage from './ApprovalsConsolePage';

const dispatchPath = '/api/v1/decision/dispatch/decisions';
const reviewPath = '/api/v1/decisions/review-queue';
const pendingPath = '/api/ai-agronomist/approvals/pending';
const candidate = { decision_id: 'cand-1', decision_type: 'irrigation', candidate_lineage_id: 'lin-1' };

function session(role: string, tenant = 'A', id = 17, token: string | null = 'test-token') {
  const user = { role, id, tenant_id: tenant, email: `user${id}@example.invalid` };
  // As the login does: the request interceptor reads the same session from storage.
  sessionStorage.clear();
  if (token !== null) {
    sessionStorage.setItem('sahool_access_token', token);
    sessionStorage.setItem('sahool_tenant_id', tenant);
    sessionStorage.setItem('sahool_user', JSON.stringify(user));
  }
  useAuthStore.setState({ user, tenantId: tenant, isAuthenticated: token !== null, token, isDemoMode: false });
}
function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><MemoryRouter><ApprovalsConsolePage /></MemoryRouter></QueryClientProvider>);
  return client;
}
function network() {
  return vi.spyOn(kongApi, 'get').mockImplementation(async (path: string) => {
    if (path === reviewPath) return { data: { count: 1, items: [candidate] } };
    if (path === pendingPath) return { data: { pending: [], count: 0 } };
    return { data: { decisions: [] } };
  });
}
const paths = (spy: ReturnType<typeof network>) => spy.mock.calls.map(([path]) => path);

beforeEach(() => { Element.prototype.scrollIntoView = vi.fn(); });
afterEach(() => { vi.restoreAllMocks(); sessionStorage.clear(); });

describe('approvals console role gating', () => {
  it('reads and shows management queues for an owner', async () => {
    const read = network(); session('owner');
    show();
    await screen.findByText('مرشّحات القرار بانتظار المراجعة', { exact: false });
    expect(screen.getByText('قرارات التوزيع المنتظِرة موافقة', { exact: false })).toBeInTheDocument();
    await screen.findByLabelText('سبب مراجعة cand-1');
    expect(paths(read)).toEqual(expect.arrayContaining([dispatchPath, reviewPath, pendingPath]));
  });

  it('says that nothing was read without a connection, never that nothing is pending', async () => {
    const read = network(); session('owner');
    onlineManager.setOnline(false);
    try {
      show();
      expect(await screen.findAllByText(/^لم تُقرأ/)).toHaveLength(3);
      for (const empty of [/لا توجد مرشّحات/, /لا طلبات معلّقة/, /لا قرارات منتظِرة/]) expect(screen.queryByText(empty)).toBeNull();
      expect(screen.getByText('قرارات التوزيع المنتظِرة موافقة').textContent).toContain('· —');
      expect(read).not.toHaveBeenCalled();
    } finally {
      onlineManager.setOnline(true);
    }
  });

  it('neither reads nor shows management queues for an agent-tool reviewer without management rights', async () => {
    const read = network(); session('expert');
    show();
    await screen.findByText('طلبات وكيل الذكاء المعلّقة', { exact: false });
    await act(async () => { await Promise.resolve(); });
    expect(paths(read)).toContain(pendingPath);
    expect(paths(read)).not.toContain(dispatchPath);
    expect(paths(read)).not.toContain(reviewPath);
    expect(screen.queryByText('مرشّحات القرار بانتظار المراجعة', { exact: false })).not.toBeInTheDocument();
    expect(screen.queryByText('قرارات التوزيع المنتظِرة موافقة', { exact: false })).not.toBeInTheDocument();
  });

  it('starts from a clean console when the signed-in identity changes', async () => {
    network(); session('owner');
    show();
    const reason = await screen.findByLabelText('سبب مراجعة cand-1');
    fireEvent.change(reason, { target: { value: 'سبب الهوية الأولى' } });
    expect(screen.getByLabelText('سبب مراجعة cand-1')).toHaveValue('سبب الهوية الأولى');
    act(() => session('owner', 'B', 19));
    expect(await screen.findByLabelText('سبب مراجعة cand-1')).toHaveValue('');
  });

  it('does not read pending approvals before the session has an authenticated identity', async () => {
    const read = network(); session('owner', 'A', 17, null);
    show();
    await act(async () => { await Promise.resolve(); });
    expect(paths(read)).not.toContain(pendingPath);
  });
});
