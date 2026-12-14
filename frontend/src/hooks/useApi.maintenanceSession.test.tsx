// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { PropsWithChildren } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { kongApi } from '../services/api';
import { useEquipment, useMaintenance, useCreateEquipment, useLogMaintenance } from './useApi';
import { useAuthStore } from './useAuth';

const reference = {
  field_id: 'farm180-pivot-a', task_id: '11111111-2222-4333-8444-555555555555',
  evidence_version: 3, digest: 'a'.repeat(64), approval_revision: 7,
};
const record = {
  maintenance_id: 'maint-a', kind: 'repair', status: 'planned',
  scheduled_date: null, performed_date: null, cost_usd: null, notes: null,
};
const clients: QueryClient[] = [];
function setSession(tenant: string, account: number, role: string, token: string) {
  const user = { id: account, email: 'maintenance@example.test', role, tenant_id: tenant };
  sessionStorage.setItem('sahool_access_token', token);
  sessionStorage.setItem('sahool_tenant_id', tenant);
  sessionStorage.setItem('sahool_user', JSON.stringify(user));
  useAuthStore.setState({ tenantId: tenant, token, user, isAuthenticated: true, isDemoMode: false });
}
function setup() {
  setSession('tenant-a', 17, 'manager', 'synthetic-token-a');
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  const get = vi.spyOn(kongApi, 'get').mockResolvedValue({ data: [] });
  return { wrapper, client, get };
}
afterEach(() => {
  cleanup();
  clients.splice(0).forEach(client => client.clear());
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});
it('re-reads field-visible maintenance provenance across same-tenant accounts, roles and sessions', async () => {
  const { wrapper, client, get } = setup();
  get.mockResolvedValueOnce({ data: [{ ...record, inspection_reference: reference }] })
    .mockResolvedValueOnce({ data: [record] })
    .mockResolvedValueOnce({ data: [{ ...record, inspection_reference: reference }] })
    .mockResolvedValueOnce({ data: [record] });
  const { result } = renderHook(() => useMaintenance('pump-a'), { wrapper });
  await waitFor(() => expect(result.current.data?.[0]?.inspection_reference).toEqual(reference));
  act(() => setSession('tenant-a', 18, 'viewer', 'synthetic-token-b'));
  await waitFor(() => expect(result.current.data).toEqual([record]));
  act(() => setSession('tenant-a', 18, 'manager', 'synthetic-token-b'));
  await waitFor(() => expect(result.current.data?.[0]?.inspection_reference).toEqual(reference));
  act(() => setSession('tenant-a', 18, 'manager', 'synthetic-token-c'));
  await waitFor(() => expect(result.current.data).toEqual([record]));
  expect(get.mock.calls.map(([url]) => url)).toEqual(Array(4).fill('/api/v1/equipment/pump-a/maintenance'));
  expect(get.mock.calls[0]?.[1]?.expectedAuthScope).toBe(JSON.stringify(['tenant-a', '17']));
  expect(get.mock.calls[1]?.[1]?.expectedAuthScope).toBe(JSON.stringify(['tenant-a', '18']));
  expect(JSON.stringify(client.getQueryCache().getAll().map(q => q.queryKey))).not.toContain('synthetic-token');
  act(() => {
    sessionStorage.clear();
    useAuthStore.setState(useAuthStore.getInitialState());
  });
  expect(result.current.data).toBeUndefined();
  expect(get).toHaveBeenCalledTimes(4);
});
it('cancels the previous account request and never exposes the late field reference', async () => {
  const { wrapper, get } = setup();
  let resolveFirst!: (response: { data: unknown }) => void;
  get.mockImplementationOnce(() => new Promise(resolve => { resolveFirst = resolve; }))
    .mockResolvedValueOnce({ data: [record] });
  const { result } = renderHook(() => useMaintenance('pump-a'), { wrapper });
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  const signal = get.mock.calls[0]?.[1]?.signal;
  expect(signal?.aborted).toBe(false);
  act(() => setSession('tenant-a', 18, 'viewer', 'synthetic-token-b'));
  await waitFor(() => expect(result.current.data).toEqual([record]));
  expect(signal?.aborted).toBe(true);
  await act(async () => { resolveFirst({ data: [{ ...record, inspection_reference: reference }] }); });
  expect(result.current.data).toEqual([record]);
});
it('preserves the existing tenant maintenance invalidation prefix', async () => {
  const { wrapper, client, get } = setup();
  get.mockResolvedValueOnce({ data: [record] })
    .mockResolvedValueOnce({ data: [{ ...record, inspection_reference: reference }] });
  const { result } = renderHook(() => useMaintenance('pump-a'), { wrapper });
  await waitFor(() => expect(result.current.data).toEqual([record]));
  await act(async () => { await client.invalidateQueries({ queryKey: ['equipment', 'tenant-a', 'maintenance', 'pump-a'] }); });
  await waitFor(() => expect(result.current.data?.[0]?.inspection_reference).toEqual(reference));
});
it('keeps no maintenance copy after unmount and reads again on the next mount', async () => {
  const { wrapper, client, get } = setup();
  get.mockResolvedValueOnce({ data: [{ ...record, inspection_reference: reference }] })
    .mockResolvedValueOnce({ data: [record] });
  const first = renderHook(() => useMaintenance('pump-a'), { wrapper });
  await waitFor(() => expect(first.result.current.data?.[0]?.inspection_reference).toEqual(reference));
  first.unmount();
  await waitFor(() => expect(client.getQueryCache().getAll()).toEqual([]));
  const second = renderHook(() => useMaintenance('pump-a'), { wrapper });
  expect(second.result.current.data).toBeUndefined();
  await waitFor(() => expect(second.result.current.data).toEqual([record]));
  expect(get).toHaveBeenCalledTimes(2);
});
it('encodes the equipment id as one path segment', async () => {
  const { wrapper, get } = setup();
  const { result } = renderHook(() => useMaintenance('pump a/../b?x=1'), { wrapper });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(get.mock.calls.map(([url]) => url)).toEqual(['/api/v1/equipment/pump%20a%2F..%2Fb%3Fx%3D1/maintenance']);
});
it('rejects invalid owner envelopes for both existing reads', async () => {
  const { wrapper, get } = setup();
  get.mockResolvedValue({ data: { error: 'unavailable' } });
  const { result } = renderHook(() => ({ maintenance: useMaintenance('pump-a'), fleet: useEquipment() }), { wrapper });
  await waitFor(() => {
    expect(result.current.maintenance.isError).toBe(true);
    expect(result.current.fleet.isError).toBe(true);
  });
  expect(result.current.maintenance.data).toBeUndefined();
  expect(result.current.fleet.data).toBeUndefined();
});
it('does not request the owner with a storage/account mismatch', () => {
  const { wrapper, get } = setup();
  sessionStorage.setItem('sahool_tenant_id', 'tenant-b');
  const { result } = renderHook(() => ({ maintenance: useMaintenance('pump-a'), fleet: useEquipment() }), { wrapper });
  expect(result.current.maintenance.fetchStatus).toBe('idle');
  expect(result.current.fleet.fetchStatus).toBe('idle');
  expect(get).not.toHaveBeenCalled();
});

it('binds both equipment writes to the authenticated owner scope', async () => {
  const { wrapper } = setup();
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: record });
  const { result } = renderHook(() => ({ create: useCreateEquipment(), log: useLogMaintenance('pump-a') }), { wrapper });
  await act(async () => {
    await result.current.create.mutateAsync({ name: 'Farm180 pump A', type: 'pump' });
    await result.current.log.mutateAsync({ kind: 'repair', cost_usd: 37.5 });
  });
  expect(post.mock.calls.map(([url]) => url)).toEqual(['/api/v1/equipment', '/api/v1/equipment/pump-a/maintenance']);
  for (const [, , config] of post.mock.calls) {
    expect(config?.expectedAuthScope).toBe(JSON.stringify(['tenant-a', '17']));
    expect(config?.signal?.aborted).toBe(false);
  }
});
it('refuses a stale storage token before sending either owner command', async () => {
  const { wrapper } = setup();
  const post = vi.spyOn(kongApi, 'post').mockResolvedValue({ data: record });
  const { result } = renderHook(() => ({ create: useCreateEquipment(), log: useLogMaintenance('pump-a') }), { wrapper });
  sessionStorage.setItem('sahool_access_token', 'synthetic-token-other');
  await act(async () => {
    await expect(result.current.create.mutateAsync({ name: 'Farm180 pump A', type: 'pump' })).rejects.toThrow('Equipment session changed');
    await expect(result.current.log.mutateAsync({ kind: 'repair' })).rejects.toThrow('Equipment session changed');
  });
  expect(post).not.toHaveBeenCalled();
});
it('cancels the in-flight owner write and refuses a late acknowledgment on account switch', async () => {
  const { wrapper } = setup();
  let resolve!: (value: { data: unknown }) => void;
  const post = vi.spyOn(kongApi, 'post').mockImplementationOnce(() => new Promise(r => { resolve = r; }));
  const { result } = renderHook(() => useLogMaintenance('pump-a'), { wrapper });
  let command!: Promise<unknown>;
  act(() => { command = result.current.mutateAsync({ kind: 'repair' }); });
  const rejection = expect(command).rejects.toThrow('Equipment session changed');
  await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  const signal = post.mock.calls[0]?.[2]?.signal;
  act(() => setSession('tenant-a', 18, 'manager', 'synthetic-token-b'));
  expect(signal?.aborted).toBe(true);
  await act(async () => { resolve({ data: record }); await rejection; });
});
