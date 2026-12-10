import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { PropsWithChildren } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useAuthStore } from './useAuth';
import { useFieldIrrigationRecommendation } from './useFieldIrrigationRecommendation';

const field = 'shared-field';
function setSession(tenant: string, token: string, account = 17) {
  const user = { id: account, email: 'irrigation@example.test', role: 'owner', tenant_id: tenant };
  sessionStorage.setItem('sahool_access_token', token);
  sessionStorage.setItem('sahool_tenant_id', tenant);
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({ tenantId: tenant, token, user, isAuthenticated: true, isDemoMode: false });
}
function response(tenant: string, id: string, responseField = field) {
  return { data: {
    status: 'recommendation_ready', field_id: responseField,
    season_id: 'synthetic-winter', evidence_ids: [`soil-service:drainage-assessment:${id}`],
    drainage_assessment: { source: 'soil-service', tenant_id: tenant, field_id: responseField,
      assessment_id: id, assessment_version: 'p3-v1', generated_at: '2026-12-09T00:00:00Z',
      geometry_hash: 'synthetic-geometry', risk: null, drainage_need: 'monitor', limitations: ['ksat_unknown'] },
    recommendation: { should_irrigate: null }, limitations: [], calibrated: false,
  } };
}
function setup() {
  setSession('tenant-a', 'credential-a');
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  return { client, wrapper, post: vi.spyOn(kongApi, 'post') };
}
afterEach(() => {
  cleanup(); vi.restoreAllMocks(); useAuthStore.setState(useAuthStore.getInitialState()); sessionStorage.clear();
});

it('separates same-field recommendations across tenants, accounts and logins', async () => {
  const { wrapper, client, post } = setup();
  post.mockResolvedValueOnce(response('tenant-a', 'a'))
    .mockResolvedValueOnce(response('tenant-b', 'b'))
    .mockResolvedValueOnce(response('tenant-b', 'c'))
    .mockResolvedValueOnce(response('tenant-b', 'd'));
  const { result } = renderHook(() => useFieldIrrigationRecommendation(field), { wrapper });
  const id = () => result.current.data?.status === 'recommendation_ready' ? result.current.data.drainage_assessment?.assessment_id : undefined;
  await waitFor(() => expect(id()).toBe('a'));
  act(() => setSession('tenant-b', 'credential-b'));
  expect(id()).not.toBe('a');
  await waitFor(() => expect(id()).toBe('b'));
  act(() => setSession('tenant-b', 'credential-b', 18));
  await waitFor(() => expect(id()).toBe('c'));
  act(() => setSession('tenant-b', 'credential-c', 18));
  await waitFor(() => expect(id()).toBe('d'));
  expect(post).toHaveBeenCalledTimes(4);
  expect(post.mock.calls[0]?.[2]?.expectedAuthScope).toBe(JSON.stringify(['tenant-a', '17']));
  expect(JSON.stringify(client.getQueryCache().getAll().map(q => q.queryKey))).not.toContain('credential-');
  act(() => { sessionStorage.clear(); useAuthStore.setState(useAuthStore.getInitialState()); });
  expect(result.current.data).toBeUndefined();
  expect(post).toHaveBeenCalledTimes(4);
});

it('cancels the former request and refuses a late response from the former tenant', async () => {
  const { wrapper, post } = setup();
  let finish!: (value: ReturnType<typeof response>) => void;
  post.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
    .mockResolvedValueOnce(response('tenant-b', 'b'));
  const { result } = renderHook(() => useFieldIrrigationRecommendation(field), { wrapper });
  await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  const signal = post.mock.calls[0]?.[2]?.signal;
  act(() => setSession('tenant-b', 'credential-b'));
  await waitFor(() => expect(result.current.data?.status === 'recommendation_ready' && result.current.data.drainage_assessment?.assessment_id).toBe('b'));
  expect(signal?.aborted).toBe(true);
  await act(async () => { finish(response('tenant-a', 'a')); });
  expect(result.current.data?.status === 'recommendation_ready' && result.current.data.drainage_assessment?.assessment_id).toBe('b');
});

it.each([
  ['tenant', response('tenant-b', 'foreign-tenant')],
  ['field', response('tenant-a', 'foreign-field', 'another-field')],
] as const)('rejects a mismatched %s response instead of rendering a candidate', async (_label, payload) => {
  const { wrapper, post } = setup();
  post.mockResolvedValueOnce(payload);
  const { result } = renderHook(() => useFieldIrrigationRecommendation(field), { wrapper });
  await waitFor(() => expect(result.current.error).toBeTruthy());
  expect(result.current.data).toBeUndefined();
});
