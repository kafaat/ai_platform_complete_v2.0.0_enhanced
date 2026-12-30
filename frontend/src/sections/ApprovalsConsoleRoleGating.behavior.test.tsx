// Role gating and identity binding in the approvals console.
// Each case names the surviving mutation from lab receipt 1790-v1 that it kills:
// C2 management decisions read for every role, C3 review queue read and shown for every
// role, C4 dispatch section shown for every role, C5 no remount on an identity change,
// Q3 the approvals query enabled without an authenticated identity.
import { onlineManager, QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { resetSession, session } from '../test/fixtures/decisionSession';
import { STORAGE_KEYS } from '../lib/authStorage';
import { kongApi } from '../services/api';
import ApprovalsConsolePage from './ApprovalsConsolePage';

const dispatchPath = '/api/v1/decision/dispatch/decisions';
const reviewPath = '/api/v1/decisions/review-queue';
const pendingPath = '/api/ai-agronomist/approvals/pending';
const candidate = { decision_id: 'cand-1', decision_type: 'irrigation', candidate_lineage_id: 'lin-1' };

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
afterEach(() => { cleanup(); vi.restoreAllMocks(); resetSession(); });

describe('approvals console role gating', () => {
  it('reads and shows management queues for an owner', async () => {
    const read = network(); session('owner');
    show();
    await screen.findByText('مرشّحات القرار بانتظار المراجعة', { exact: false });
    expect(screen.getByText('قرارات التوزيع المنتظِرة موافقة', { exact: false })).toBeInTheDocument();
    await screen.findByLabelText('سبب مراجعة cand-1');
    expect(paths(read)).toEqual(expect.arrayContaining([dispatchPath, reviewPath, pendingPath]));
    expect(screen.getByText('مراجعة طلبات تفعيل النماذج')).toBeInTheDocument();
    expect(screen.getByText('تفويض خطط التنفيذ المعتمدة')).toBeInTheDocument();
  });

  it('withholds dispatch and model controls when the stored identity has moved', async () => {
    const read = network(); session('owner');
    sessionStorage.setItem(STORAGE_KEYS.tenantId, 'other');
    show();
    await screen.findByText('طلبات وكيل الذكاء المعلّقة', { exact: false });
    expect(screen.getByText(/تعذّر التحقق من جلسة قراءة القرارات/)).toBeInTheDocument();
    expect(screen.queryByText(/لا قرارات منتظِرة/)).toBeNull();
    expect(paths(read)).not.toContain(dispatchPath);
    expect(read.mock.calls.some(([, config]) => typeof config?.params === 'object' && config.params !== null && 'workflow' in config.params)).toBe(false);
    expect(screen.queryByText('مراجعة طلبات تفعيل النماذج')).not.toBeInTheDocument();
  });

  it('says that nothing was read without a connection, never that nothing is pending', async () => {
    const read = network(); session('owner');
    onlineManager.setOnline(false);
    try {
      show();
      expect(await screen.findAllByText(/^لم تُقرأ/)).toHaveLength(2);
      expect(screen.getByText('قراءة القرارات معلّقة حتى عودة الاتصال.')).toBeInTheDocument();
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

  it('does not report an empty dispatch queue when the stored tenant does not match', async () => {
    const read = network(); session('owner');
    sessionStorage.setItem(STORAGE_KEYS.tenantId, 'B');
    show();
    await screen.findByText(/تعذّر التحقق من جلسة قراءة القرارات/);
    expect(paths(read)).not.toContain(dispatchPath);
    expect(screen.queryByText(/لا قرارات منتظِرة/)).toBeNull();
  });

  it('does not read pending approvals before the session has an authenticated identity', async () => {
    const read = network(); session('owner', 'A', 17, null);
    show();
    await act(async () => { await Promise.resolve(); });
    expect(paths(read)).not.toContain(pendingPath);
  });
});
