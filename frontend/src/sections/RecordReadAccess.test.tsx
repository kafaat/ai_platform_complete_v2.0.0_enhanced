// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, renderHook, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { PropsWithChildren } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { useCreateDocument, useCreateMasterData } from '../hooks/useApi';
import { useAuthStore } from '../hooks/useAuth';
import { getAuthScope, STORAGE_KEYS } from '../lib/authStorage';
import { canAccess, canMutate } from '../lib/permissions';
import { authApi, kongApi } from '../services/api';
import DocumentsPage from './DocumentsPage';
import MasterDataPage from './MasterDataPage';

const tenant = 'field-records';
const clients: QueryClient[] = [];
function session(role: string, id = 15) {
  const token = `test-session-${id}`;
  const user = { role, id, tenant_id: tenant, email: `user-${id}@example.test` };
  sessionStorage.setItem(STORAGE_KEYS.accessToken, token);
  sessionStorage.setItem(STORAGE_KEYS.tenantId, tenant);
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  useAuthStore.setState({ user, token, tenantId: tenant, isAuthenticated: true, isDemoMode: false });
}

function setup(role: string) {
  session(role);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  const wrapper = ({ children }: PropsWithChildren) =>
    <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: {} });
  const get = vi.spyOn(kongApi, 'get').mockImplementation(async (path, options) => {
    const category = (options?.params as { category?: string } | undefined)?.category ?? 'contract';
    const account = useAuthStore.getState().user?.id;
    const title = `record-${account}-${category}`;
    if (path === '/api/v1/fields') return { data: [] }; // Only the writer's field selector.
    if (path === '/api/v1/documents') {
      return { data: [{ doc_id: 'd', title, version: 1, category, created_at: null }] };
    }
    if (path === '/api/v1/master-data') {
      return { data: [{ md_id: 'm', code: 'c', category, name_ar: title }] };
    }
    throw new Error(`Unexpected path ${path}`);
  });
  return { wrapper, post, get };
}

afterEach(() => {
  cleanup();
  clients.splice(0).forEach(c => c.clear());
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});

for (const role of ['worker', 'viewer']) {
  it(`record read ${role} filters documents without registering or submitting`, async () => {
    const { wrapper, post, get } = setup(role);
    render(<DocumentsPage />, { wrapper });
    expect(await screen.findByText('record-15-contract')).toBeInTheDocument();
    expect(screen.getByText('للقراءة فقط')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /تسجيل وثيقة/ })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'خريطة' }));
    expect(await screen.findByText('record-15-map')).toBeInTheDocument();
    expect(get).toHaveBeenLastCalledWith('/api/v1/documents',
      expect.objectContaining({ params: { category: 'map' }, expectedAuthScope: getAuthScope() }));
    expect(post).not.toHaveBeenCalled();
  });

  it(`record read ${role} can change categories but cannot create reference data`, async () => {
    const { wrapper, post, get } = setup(role);
    render(<MasterDataPage />, { wrapper });
    expect(await screen.findByText('record-15-crop')).toBeInTheDocument();
    expect(screen.getByText('للقراءة فقط')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /إضافة/ })).toBeNull();
    fireEvent.click(screen.getByRole('tab', { name: 'الأسمدة' }));
    expect(await screen.findByText('record-15-fertilizer')).toBeInTheDocument();
    expect(get).toHaveBeenLastCalledWith('/api/v1/master-data',
      expect.objectContaining({ params: { category: 'fertilizer' }, expectedAuthScope: getAuthScope() }));
    expect(post).not.toHaveBeenCalled();
  });
}

it('record read never reuses documents after an account change in the same tenant', async () => {
  const { wrapper, get } = setup('manager');
  render(<DocumentsPage />, { wrapper });
  expect(await screen.findByText('record-15-contract')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: /تسجيل وثيقة/ }));
  expect(screen.getByText('تسجيل الوثيقة')).toBeInTheDocument();
  act(() => session('worker', 16));
  expect(screen.queryByText('record-15-contract')).not.toBeInTheDocument();
  expect(screen.queryByText('تسجيل الوثيقة')).not.toBeInTheDocument();
  expect(await screen.findByText('record-16-contract')).toBeInTheDocument();
  const reads = get.mock.calls.filter(([path]) => path === '/api/v1/documents');
  expect(reads.map(([, options]) => options?.expectedAuthScope)).toEqual([
    JSON.stringify([tenant, '15']), JSON.stringify([tenant, '16']),
  ]);
  expect(get.mock.calls.filter(([path]) => path === '/api/v1/fields')).toHaveLength(1);
});

it('record read drops unsaved drafts even when switching between two writers', async () => {
  const { wrapper, post } = setup('manager');
  render(<><DocumentsPage /><MasterDataPage /></>, { wrapper });
  expect(await screen.findByText('record-15-crop')).toBeInTheDocument();
  fireEvent.change(screen.getByPlaceholderText('Durum wheat'), { target: { value: 'sensitive draft' } });
  fireEvent.click(screen.getByRole('button', { name: /تسجيل وثيقة/ }));
  fireEvent.change(screen.getByPlaceholderText('عنوان الوثيقة'), { target: { value: 'draft document' } });
  act(() => session('manager', 17));
  expect(await screen.findByText('record-17-crop')).toBeInTheDocument();
  expect(screen.getByPlaceholderText('Durum wheat')).toHaveValue('');
  expect(screen.queryByPlaceholderText('عنوان الوثيقة')).not.toBeInTheDocument();
  expect(post).not.toHaveBeenCalled();
});

it.each(['worker', 'viewer', 'platform_admin', 'unknown'])(
  'record read blocks both POST hooks for %s even when invoked outside the UI', async role => {
    const { wrapper, post } = setup(role);
    const { result } = renderHook(() => [useCreateDocument(), useCreateMasterData()] as const, { wrapper });
    await act(async () => {
      await expect(result.current[0].mutateAsync({ title: 'record', category: 'map' })).rejects.toThrow(/session/);
      await expect(result.current[1].mutateAsync({ code: 'c', category: 'crop', name_ar: 'قمح' })).rejects.toThrow(/session/);
    });
    expect(post).not.toHaveBeenCalled();
  },
);

it('record read preserves authorized agronomist registration with a scoped request', async () => {
  const { wrapper, post } = setup('agronomist');
  const { result } = renderHook(() => [useCreateDocument(), useCreateMasterData()] as const, { wrapper });
  const document = { title: 'record', category: 'map' } as const;
  const crop = { code: 'c', category: 'crop', name_ar: 'قمح' } as const;
  await act(async () => {
    await result.current[0].mutateAsync(document);
    await result.current[1].mutateAsync(crop);
  });
  const options = expect.objectContaining({ expectedAuthScope: getAuthScope(), signal: expect.anything() });
  expect(post).toHaveBeenCalledWith('/api/v1/documents', document, options);
  expect(post).toHaveBeenCalledWith('/api/v1/master-data', crop, options);
});

it.each(['login', 'signup', 'acceptInvite'] as const)(
  'record read never assigns a missing %s role to a real tenant role', async action => {
    vi.spyOn(authApi, 'post').mockResolvedValue({ data: { access_token: 'test-session', tenant_id: tenant, user_id: 17 } });
    const store = useAuthStore.getState();
    if (action === 'login') await store.login('member@example.test', 'test');
    if (action === 'signup') await store.signup({ email: 'member@example.test', full_name: 'Member', password: 'test' });
    if (action === 'acceptInvite') await store.acceptInvite({ token: 'test', full_name: 'Member', password: 'test' });
    const role = useAuthStore.getState().user?.role;
    expect(canAccess(role, 'documents')).toBe(false);
    expect(canAccess(role, 'master-data')).toBe(false);
    expect(canMutate(role)).toBe(false);
  },
);
