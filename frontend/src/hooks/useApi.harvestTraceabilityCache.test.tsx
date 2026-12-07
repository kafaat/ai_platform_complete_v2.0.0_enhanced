import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { PropsWithChildren } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useHarvestLots, useLotTraceability, useFieldInputTraceability } from './useApi';
import { useAuthStore } from './useAuth';

function setSession(tenant: string, token: string, account = 17) {
  const user = { id: account, email: 'harvest@example.test', role: 'owner', tenant_id: tenant };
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

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});

const hooks = [
  ['harvest-lots', () => useHarvestLots('shared-field')],
  ['lot-traceability', () => useLotTraceability('shared-lot')],
  ['input-traceability', () => useFieldInputTraceability('shared-field', 'wheat-2026')],
] as const;

for (const [name, hook] of hooks) {
  it(name + ': isolates tenant/account/login, and withholds after logout', async () => {
    const { wrapper, client, get } = setup();
    get.mockResolvedValueOnce({ data: { marker: 'a' } })
      .mockResolvedValueOnce({ data: { marker: 'b' } })
      .mockResolvedValueOnce({ data: { marker: 'c' } })
      .mockResolvedValueOnce({ data: { marker: 'd' } });
    const { result } = renderHook(() => hook().data as unknown, { wrapper });
    await waitFor(() => expect(result.current).toEqual({ marker: 'a' }));
    act(() => setSession('tenant-b', 'test-credential-a'));
    await waitFor(() => expect(result.current).toEqual({ marker: 'b' }));
    act(() => setSession('tenant-b', 'test-credential-a', 18));
    await waitFor(() => expect(result.current).toEqual({ marker: 'c' }));
    act(() => setSession('tenant-b', 'test-credential-b', 18));
    await waitFor(() => expect(result.current).toEqual({ marker: 'd' }));
    expect(get).toHaveBeenCalledTimes(4);
    expect(JSON.stringify(client.getQueryCache().getAll().map(q => q.queryKey))).not.toContain('test-credential');
    act(() => { sessionStorage.clear(); useAuthStore.setState(useAuthStore.getInitialState()); });
    expect(result.current).toBeUndefined();
    expect(get).toHaveBeenCalledTimes(4);
  });

  it(name + ': aborts old request on tenant switch and ignores late evidence', async () => {
    const { wrapper, get } = setup();
    let resolveFirst!: (value: { data: { marker: string } }) => void;
    get.mockImplementationOnce(() => new Promise(resolve => { resolveFirst = resolve; }))
      .mockResolvedValueOnce({ data: { marker: 'b' } });
    const { result } = renderHook(() => hook().data as unknown, { wrapper });
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    const config = get.mock.calls[0]?.[1];
    expect(config?.expectedAuthScope).toBe(JSON.stringify(['tenant-a', '17']));
    expect(config?.signal?.aborted).toBe(false);
    act(() => setSession('tenant-b', 'test-credential-b'));
    await waitFor(() => expect(result.current).toEqual({ marker: 'b' }));
    expect(config?.signal?.aborted).toBe(true);
    expect(get.mock.calls[1]?.[1]?.expectedAuthScope).toBe(JSON.stringify(['tenant-b', '17']));
    await act(async () => { resolveFirst({ data: { marker: 'late-a' } }); });
    expect(result.current).toEqual({ marker: 'b' });
  });
}

it('does not request disabled lots/ledger or a missing lot', () => {
  const { wrapper, get } = setup();
  renderHook(() => {
    useHarvestLots('shared-field', false);
    useFieldInputTraceability('shared-field', 'wheat-2026', false);
    useLotTraceability(null);
  }, { wrapper });
  expect(get).not.toHaveBeenCalled();
});
