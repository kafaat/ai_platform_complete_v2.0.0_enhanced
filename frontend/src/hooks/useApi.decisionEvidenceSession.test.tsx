// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider, type UseQueryResult } from '@tanstack/react-query';
import type { PropsWithChildren } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useDecisionAgronomicEvidence, useDecisionReviewQueue } from './useApi';
import { useAuthStore } from './useAuth';

function setSession(tenant: string, token: string, account = 17, role = 'agronomist') {
  const user = { id: account, email: 'decision@example.test', role, tenant_id: tenant };
  sessionStorage.setItem('sahool_access_token', token);
  sessionStorage.setItem('sahool_tenant_id', tenant);
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({ tenantId: tenant, token, user, isAuthenticated: true, isDemoMode: false });
}

const clients: QueryClient[] = [];
function setup() {
  setSession('tenant-a', 'test-credential-a');
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  const get = vi.spyOn(kongApi, 'get').mockResolvedValue({ data: {} });
  return { wrapper, client, get };
}

afterEach(() => {
  cleanup();
  clients.splice(0).forEach(client => client.clear());
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});

const cases: { name: string; useRead: () => UseQueryResult<unknown, Error>; endpoint: string }[] = [
  { name: 'review queue', useRead: () => useDecisionReviewQueue(), endpoint: '/api/v1/decisions/review-queue' },
  { name: 'agronomic evidence', useRead: () => useDecisionAgronomicEvidence('decision-1'), endpoint: '/api/v1/decisions/decision-1/agronomic-evidence' },
];

it.each(cases)('scopes $name to tenant, account, role and login without retaining the previous result', async ({ useRead, endpoint }) => {
  const { wrapper, client, get } = setup();
  for (const marker of ['first', 'new-account', 'new-role', 'new-token', 'new-tenant']) {
    get.mockResolvedValueOnce({ data: { marker } });
  }
  const { result } = renderHook(useRead, { wrapper });
  await waitFor(() => expect(result.current.data).toEqual({ marker: 'first' }));

  act(() => setSession('tenant-a', 'test-credential-b', 18));
  await waitFor(() => expect(result.current.data).toEqual({ marker: 'new-account' }));
  act(() => setSession('tenant-a', 'test-credential-b', 18, 'owner'));
  await waitFor(() => expect(result.current.data).toEqual({ marker: 'new-role' }));
  act(() => setSession('tenant-a', 'test-credential-c', 18, 'owner'));
  await waitFor(() => expect(result.current.data).toEqual({ marker: 'new-token' }));
  act(() => setSession('tenant-b', 'test-credential-d', 18, 'owner'));
  await waitFor(() => expect(result.current.data).toEqual({ marker: 'new-tenant' }));

  expect(get.mock.calls.map(([url]) => url)).toEqual(Array(5).fill(endpoint));
  expect(JSON.stringify(client.getQueryCache().getAll().map(q => q.queryKey))).not.toContain('test-credential');
  act(() => {
    sessionStorage.clear();
    useAuthStore.setState(useAuthStore.getInitialState());
  });
  expect(result.current.data).toBeUndefined();
  expect(get).toHaveBeenCalledTimes(5);
});

it.each(cases)('cancels the old $name request on a same-tenant account switch', async ({ useRead }) => {
  const { wrapper, get } = setup();
  let resolveFirst!: (response: { data: { marker: string } }) => void;
  get.mockImplementationOnce(() => new Promise(resolve => { resolveFirst = resolve; }))
    .mockResolvedValueOnce({ data: { marker: 'new-account' } });
  const { result } = renderHook(useRead, { wrapper });
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  const signal = get.mock.calls[0]?.[1]?.signal;
  expect(signal?.aborted).toBe(false);
  act(() => setSession('tenant-a', 'test-credential-b', 18));
  await waitFor(() => expect(result.current.data).toEqual({ marker: 'new-account' }));
  expect(signal?.aborted).toBe(true);
  await act(async () => { resolveFirst({ data: { marker: 'previous-account' } }); });
  expect(result.current.data).toEqual({ marker: 'new-account' });
});

it.each(cases)('does not turn a $name owner error into empty evidence', async ({ useRead }) => {
  const { wrapper, get } = setup();
  get.mockRejectedValueOnce(new Error('503 owner unavailable'));
  const { result } = renderHook(useRead, { wrapper });
  await waitFor(() => expect(result.current.isError).toBe(true));
  expect(result.current.data).toBeUndefined();
});

it('does not fetch an unselected decision or a disabled review queue', () => {
  const { wrapper, get } = setup();
  const { result } = renderHook(() => [useDecisionAgronomicEvidence(null), useDecisionReviewQueue(false)], { wrapper });
  expect(result.current.map(q => q.fetchStatus)).toEqual(['idle', 'idle']);
  expect(get).not.toHaveBeenCalled();
});
