import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { PropsWithChildren } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useFieldWaterEfficiency } from './useApi';
import { useAuthStore } from './useAuth';

function setSession(tenant: string, token: string, account = 17) {
  const user = { id: account, email: 'water@example.test', role: 'owner', tenant_id: tenant };
  sessionStorage.setItem('sahool_access_token', token);
  sessionStorage.setItem('sahool_tenant_id', tenant);
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({ tenantId: tenant, token, user, isAuthenticated: true, isDemoMode: false });
}

function setup() {
  setSession('tenant-a', 'test-credential-a');
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  return { wrapper, client, get: vi.spyOn(kongApi, 'get') };
}

function response(irrigation: number | null) {
  return { data: { field_id: 'shared-field', efficiency: { status: irrigation === null ? 'needs_irrigation_data' : 'ok', irrigation_mm_total: irrigation } } };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});

it('isolates water-ledger evidence by tenant, account and login; never reads while logged out', async () => {
  const { wrapper, client, get } = setup();
  get.mockResolvedValueOnce(response(25)).mockResolvedValueOnce(response(null))
    .mockResolvedValueOnce(response(0)).mockResolvedValueOnce(response(12));
  const { result } = renderHook(() => useFieldWaterEfficiency('shared-field'), { wrapper });
  await waitFor(() => expect(result.current.data?.efficiency.irrigation_mm_total).toBe(25));
  act(() => setSession('tenant-b', 'test-credential-a'));
  await waitFor(() => expect(result.current.data?.efficiency.irrigation_mm_total).toBeNull());
  act(() => setSession('tenant-b', 'test-credential-a', 18));
  await waitFor(() => expect(result.current.data?.efficiency.irrigation_mm_total).toBe(0));
  act(() => setSession('tenant-b', 'test-credential-b', 18));
  await waitFor(() => expect(result.current.data?.efficiency.irrigation_mm_total).toBe(12));
  expect(get).toHaveBeenCalledTimes(4);
  expect(JSON.stringify(client.getQueryCache().getAll().map(q => q.queryKey))).not.toContain('test-credential');
  act(() => {
    sessionStorage.clear();
    useAuthStore.setState(useAuthStore.getInitialState());
  });
  expect(result.current.data).toBeUndefined();
  expect(get).toHaveBeenCalledTimes(4);
});

it('aborts the prior water request and does not expose a late cross-tenant result', async () => {
  const { wrapper, client, get } = setup();
  let resolveFirst!: (value: ReturnType<typeof response>) => void;
  get.mockImplementationOnce(() => new Promise(resolve => { resolveFirst = resolve; }))
    .mockResolvedValueOnce(response(null));
  const { result } = renderHook(() => useFieldWaterEfficiency('shared-field'), { wrapper });
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  const config = get.mock.calls[0]?.[1];
  expect(config?.expectedAuthScope).toBe(JSON.stringify(['tenant-a', '17']));
  expect(config?.signal?.aborted).toBe(false);
  act(() => setSession('tenant-b', 'test-credential-b'));
  await waitFor(() => expect(result.current.data?.efficiency.irrigation_mm_total).toBeNull());
  expect(config?.signal?.aborted).toBe(true);
  expect(get.mock.calls[1]?.[1]?.expectedAuthScope).toBe(JSON.stringify(['tenant-b', '17']));
  await act(async () => { resolveFirst(response(25)); });
  expect(result.current.data?.efficiency.irrigation_mm_total).toBeNull();
  expect(client.getQueriesData({ queryKey: ['water-efficiency'] }).map(([, data]) => data))
    .not.toContainEqual(response(25).data);
});
