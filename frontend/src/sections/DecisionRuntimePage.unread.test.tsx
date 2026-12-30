import { onlineManager, QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useAuthStore } from '../hooks/useAuth';
import { kongApi } from '../services/api';
import DecisionRuntimePage from './DecisionRuntimePage';

vi.mock('../components/decision/DecisionInsightPanel', () => ({ default: () => null }));
vi.mock('../components/decision/DecisionDeepPanel', () => ({ default: () => null }));
vi.mock('../components/decision/RecommendationsLifecyclePanel', () => ({ default: () => null }));
vi.mock('../components/decision/DispatchReviewPanel', () => ({ default: () => null }));

const EMPTY = [/لا قرارات توزيع/, /لا توجد إشعارات معلّقة/, /لا نتائج تنفيذ/, /لا سياسات مُعرَّفة/];
const user = { role: 'owner', id: 17, tenant_id: 'A', email: 'user17@example.invalid' };

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><DecisionRuntimePage /></QueryClientProvider>);
}
beforeEach(() => {
  sessionStorage.setItem('sahool_access_token', 'test-token');
  sessionStorage.setItem('sahool_tenant_id', 'A');
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({ user, tenantId: 'A', isAuthenticated: true, token: 'test-token', isDemoMode: false });
});
afterEach(() => { onlineManager.setOnline(true); vi.restoreAllMocks(); sessionStorage.clear(); });

it('says that the session was not verified, and calls no list empty, when another tenant is stored', async () => {
  const read = vi.spyOn(kongApi, 'get').mockResolvedValue({ data: {} });
  sessionStorage.setItem('sahool_tenant_id', 'B');
  show();
  expect(await screen.findByText(/تعذّر التحقق من جلسة قراءة القرارات/)).toBeInTheDocument();
  for (const text of EMPTY) expect(screen.queryByText(text)).toBeNull();
  expect(read).not.toHaveBeenCalled();
});

it('never calls an unread list empty without a connection', async () => {
  const read = vi.spyOn(kongApi, 'get').mockResolvedValue({ data: {} });
  onlineManager.setOnline(false);
  show();
  expect(await screen.findAllByText(/^لم تُقرأ/)).toHaveLength(4);
  for (const text of EMPTY) expect(screen.queryByText(text)).toBeNull();
  for (const what of ['القرارات', 'سجلات الطابور', 'نتائج التنفيذ', 'سياسات القرار']) {
    expect(screen.getByText(new RegExp(`^لم تُقرأ ${what}\\. تحقّق من الاتصال`))).toBeInTheDocument();
  }
  expect(document.body.textContent).not.toMatch(/· 0/);
  expect(read).not.toHaveBeenCalled();
});

it('shows the first read as loading, not as unread', async () => {
  const read = vi.spyOn(kongApi, 'get').mockReturnValue(new Promise(() => {}));
  show();
  expect(await screen.findAllByText('جارٍ القراءة…')).toHaveLength(2);
  expect(read).toHaveBeenCalled();
  expect(screen.queryByText(/^لم تُقرأ/)).toBeNull();
});

it('calls a list empty once it was read', async () => {
  vi.spyOn(kongApi, 'get').mockResolvedValue({ data: { queued: [], decisions: [], ledger: [], policies: [], count: 0 } });
  show();
  for (const text of EMPTY) expect(await screen.findByText(text)).toBeInTheDocument();
  expect(screen.queryByText(/^لم تُقرأ/)).toBeNull();
});
