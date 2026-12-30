// A list that was not read, or whose reading failed, is never shown as an empty one.
import { onlineManager, QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../../hooks/useAuth';
import { kongApi } from '../../services/api';
import DecisionInsightPanel from './DecisionInsightPanel';
import RecommendationsLifecyclePanel from './RecommendationsLifecyclePanel';

const EMPTY = [/لا قرارات مُدامة بعد/, /لا اقتراحات بعد/, /لا سجلّات تنفيذ بعد/, /لا محرّكات في السجلّ/];
const user = { role: 'owner', id: 17, tenant_id: 'A', email: 'user17@example.invalid' };

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><DecisionInsightPanel /><RecommendationsLifecyclePanel /></QueryClientProvider>);
  return client;
}
beforeEach(() => {
  sessionStorage.setItem('sahool_access_token', 'test-token');
  sessionStorage.setItem('sahool_tenant_id', 'A');
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({ user, tenantId: 'A', isAuthenticated: true, token: 'test-token', isDemoMode: false });
});
afterEach(() => { cleanup(); onlineManager.setOnline(true); vi.restoreAllMocks(); sessionStorage.clear(); });

it('names each list that was not read without a connection', async () => {
  const read = vi.spyOn(kongApi, 'get').mockResolvedValue({ data: {} });
  onlineManager.setOnline(false);
  show();
  for (const what of ['القرارات المُدامة', 'اقتراحات التعلُّم', 'سجلّات الأثر', 'محرّكات التوصيات', 'طبقات القدرة']) {
    expect(await screen.findByText(new RegExp(`^لم تُقرأ ${what}\\. تحقّق من الاتصال`))).toBeInTheDocument();
  }
  fireEvent.change(screen.getByPlaceholderText(/معرّف القرار — أو اختر/), { target: { value: 'dec-1' } });
  expect(await screen.findByText(/^لم تُقرأ سلسلة الشرح\. تحقّق من الاتصال/)).toBeInTheDocument();
  for (const text of EMPTY) expect(screen.queryByText(text)).toBeNull();
  expect(read).not.toHaveBeenCalled();
});

it('says that a reading failed, and reads it again on request', async () => {
  const read = vi.spyOn(kongApi, 'get').mockRejectedValue({ response: { status: 503 }, message: 'unavailable' });
  show();
  for (const title of ['تعذّر تحميل سجلّ القرارات', 'تعذّر تحميل اقتراحات التعلُّم', 'تعذّر تحميل الأثر المُحقَّق']) {
    expect(await screen.findByText(title)).toBeInTheDocument();
  }
  for (const text of EMPTY) expect(screen.queryByText(text)).toBeNull();
  expect(await screen.findAllByText(/^تعذّرت القراءة —/)).toHaveLength(2);
  const urls = ['/api/v1/decision/records', '/api/v1/decision/learning', '/api/v1/decision/impact'];
  for (const [i, url] of urls.entries()) {
    const before = read.mock.calls.length;
    fireEvent.click(screen.getAllByRole('button', { name: /إعادة/ })[i]);
    await vi.waitFor(() => expect(read.mock.calls.slice(before).map(([asked]) => asked)).toEqual([url]));
    await vi.waitFor(() => expect(screen.getAllByRole('button', { name: /إعادة/ })).toHaveLength(3));
  }
});

it('shows no earlier count above a reading that failed', async () => {
  const good = { decisions: [], suggestions: [], engines: [], effective_enabled: [], tiers: [], count: 7, total_decisions: 0 };
  const read = vi.spyOn(kongApi, 'get').mockResolvedValue({ data: good });
  const client = show();
  expect(await screen.findByText('· 7')).toBeInTheDocument();
  expect(await screen.findByText('· فعّال 0 من 0')).toBeInTheDocument();
  read.mockRejectedValue({ response: { status: 503 }, message: 'unavailable' });
  await act(() => client.invalidateQueries());
  expect(await screen.findByText('تعذّر تحميل سجلّ القرارات')).toBeInTheDocument();
  expect(await screen.findByText('· فعّال — من —')).toBeInTheDocument();
  expect(screen.queryByText('· 7')).toBeNull();
});

it('calls a list empty once it was read', async () => {
  vi.spyOn(kongApi, 'get').mockResolvedValue({
    data: { decisions: [], suggestions: [], engines: [], tiers: [], count: 0, total_decisions: 0 },
  });
  show();
  for (const text of EMPTY) expect(await screen.findByText(text)).toBeInTheDocument();
  expect(screen.queryByText(/^لم تُقرأ|^تعذّر/)).toBeNull();
});
