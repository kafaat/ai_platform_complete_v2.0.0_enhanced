import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { PropsWithChildren } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useDailyAiBrief, useProductivityZones, useZoneSamplingPlan } from './useApi';
import { useAuthStore } from './useAuth';

function setSession(tenant: string, token: string, account = 17) {
  const user = { id: account, email: 'precision@example.test', role: 'owner', tenant_id: tenant };
  sessionStorage.setItem('sahool_access_token', token);
  sessionStorage.setItem('sahool_tenant_id', tenant);
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({ tenantId: tenant, token, user, isAuthenticated: true, isDemoMode: false });
}

function setup() {
  setSession('tenant-a', 'test-credential-a');
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: {} });
  return { wrapper, client, post };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});

it.each([
  { name: 'productivity zones', usePrecision: useProductivityZones, endpoint: 'productivity-zones' },
  { name: 'zone sampling plan', usePrecision: useZoneSamplingPlan, endpoint: 'zone-sampling-plan' },
])('refetches $name when one of the same number of observations changes', async ({ usePrecision, endpoint }) => {
  const { wrapper, post } = setup();
  post.mockResolvedValueOnce({ data: { field_id: 'observation-a' } })
    .mockResolvedValueOnce({ data: { field_id: 'observation-b' } });
  const first = [{ id: 'obs-1', area_ha: 2, ndvi_mean: 0.1 }];
  const second = [{ ...first[0], ndvi_mean: 0.8 }];
  const { result, rerender } = renderHook(({ observations }) => usePrecision('f-1', observations), {
    initialProps: { observations: first }, wrapper,
  });

  await waitFor(() => expect(result.current.data?.field_id).toBe('observation-a'));
  rerender({ observations: second });
  await waitFor(() => expect(result.current.data?.field_id).toBe('observation-b'));
  expect(post.mock.calls.map(([url, body]) => [url, body])).toEqual([
    [`/api/v1/fields/f-1/${endpoint}`, { field_id: 'f-1', observations: first }],
    [`/api/v1/fields/f-1/${endpoint}`, { field_id: 'f-1', observations: second }],
  ]);
});

it('treats signal and task changes as distinct daily brief requests', async () => {
  const { wrapper, post } = setup();
  post.mockResolvedValueOnce({ data: { headline_ar: 'first' } })
    .mockResolvedValueOnce({ data: { headline_ar: 'changed signal' } })
    .mockResolvedValueOnce({ data: { headline_ar: 'changed task' } });
  const first = { signals: { zone: 'low', sample: 1 }, tasks: [{ id: 'sample', state: 'open' }] };
  const changedSignals = { ...first, signals: { zone: 'high', sample: 1 } };
  const changedTasks = { ...changedSignals, tasks: [{ id: 'sample', state: 'closed' }] };
  const { result, rerender } = renderHook(({ signals, tasks }) => useDailyAiBrief('f-1', signals, tasks), {
    initialProps: first, wrapper,
  });

  await waitFor(() => expect(result.current.data?.headline_ar).toBe('first'));
  rerender({ ...first, signals: { sample: 1, zone: 'low' } });
  expect(result.current.data?.headline_ar).toBe('first');
  expect(post).toHaveBeenCalledTimes(1);

  rerender(changedSignals);
  await waitFor(() => expect(result.current.data?.headline_ar).toBe('changed signal'));
  rerender(changedTasks);
  await waitFor(() => expect(result.current.data?.headline_ar).toBe('changed task'));
  expect(post.mock.calls.map(([url, body]) => [url, body])).toEqual(
    [first, changedSignals, changedTasks].map(input => ['/api/v1/fields/f-1/daily-ai-brief', { field_id: 'f-1', ...input }]),
  );
});

it.each([
  ['productivity zones', useProductivityZones],
  ['zone sampling plan', useZoneSamplingPlan],
  ['daily brief', useDailyAiBrief],
] as const)('scopes %s to the field, tenant, account, and session', async (_name, usePrecision) => {
  const { wrapper, client, post } = setup();
  for (const response of ['first', 'second-field', 'second-tenant', 'different-account', 'new-session']) {
    post.mockResolvedValueOnce({ data: { field_id: response } });
  }
  const { result, rerender } = renderHook((fieldId: string | undefined) => usePrecision(fieldId), {
    initialProps: 'f-1', wrapper,
  });

  await waitFor(() => expect(result.current.data?.field_id).toBe('first'));
  rerender('f-2');
  await waitFor(() => expect(result.current.data?.field_id).toBe('second-field'));
  act(() => setSession('tenant-b', 'test-credential-a'));
  await waitFor(() => expect(result.current.data?.field_id).toBe('second-tenant'));
  act(() => setSession('tenant-b', 'test-credential-a', 18));
  await waitFor(() => expect(result.current.data?.field_id).toBe('different-account'));
  act(() => setSession('tenant-b', 'test-credential-b', 18));
  await waitFor(() => expect(result.current.data?.field_id).toBe('new-session'));

  const keys = client.getQueryCache().getAll().map(query => query.queryKey);
  expect(JSON.stringify(keys)).not.toContain('test-credential');
  expect(post).toHaveBeenCalledTimes(5);

  act(() => {
    sessionStorage.clear();
    useAuthStore.setState(useAuthStore.getInitialState());
  });
  expect(result.current.data).toBeUndefined();
  expect(post).toHaveBeenCalledTimes(5);
  act(() => setSession('tenant-b', 'test-credential-c', 18));
  await waitFor(() => expect(post).toHaveBeenCalledTimes(6));
  rerender(undefined);
  expect(result.current.data).toBeUndefined();
  expect(post).toHaveBeenCalledTimes(6);
});

it('cancels the old daily brief and ignores a late completion after switching tenant', async () => {
  const { wrapper, client, post } = setup();
  let resolveFirst!: (response: { data: { headline_ar: string } }) => void;
  post.mockImplementationOnce(() => new Promise(resolve => { resolveFirst = resolve; }))
    .mockResolvedValueOnce({ data: { headline_ar: 'current tenant' } });

  const { result } = renderHook(() => useDailyAiBrief('shared-field'), { wrapper });
  await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  const config = post.mock.calls[0]?.[2];
  expect(config?.expectedAuthScope).toBe(JSON.stringify(['tenant-a', '17']));
  expect(config?.signal?.aborted).toBe(false);

  act(() => setSession('tenant-b', 'test-credential-b'));
  await waitFor(() => expect(result.current.data?.headline_ar).toBe('current tenant'));
  expect(config?.signal?.aborted).toBe(true);
  expect(post.mock.calls[1]?.[2]?.expectedAuthScope).toBe(JSON.stringify(['tenant-b', '17']));

  await act(async () => { resolveFirst({ data: { headline_ar: 'previous tenant' } }); });
  expect(result.current.data?.headline_ar).toBe('current tenant');
  expect(client.getQueriesData({ queryKey: ['daily-ai-brief'] }).map(([, data]) => data))
    .not.toContainEqual({ headline_ar: 'previous tenant' });
});
