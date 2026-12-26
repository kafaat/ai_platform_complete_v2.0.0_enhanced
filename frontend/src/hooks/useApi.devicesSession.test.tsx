// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { PropsWithChildren } from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { STORAGE_KEYS } from '../lib/authStorage';
import { kongApi } from '../services/api';
import { useDevices } from './useApi';
import { useAuthStore } from './useAuth';

function signIn(account: number) {
  const user = { id: account, email: `person-${account}@example.test`, role: 'manager', tenant_id: 'tenant-a' };
  sessionStorage.setItem(STORAGE_KEYS.accessToken, `synthetic-${account}`);
  sessionStorage.setItem(STORAGE_KEYS.tenantId, 'tenant-a');
  sessionStorage.setItem(STORAGE_KEYS.user, JSON.stringify(user));
  useAuthStore.setState({ tenantId: 'tenant-a', token: `synthetic-${account}`, user, isAuthenticated: true, isDemoMode: false });
}
const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;

afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
  useAuthStore.setState(useAuthStore.getInitialState());
  sessionStorage.clear();
});

it('a surveyed place read for one person is not shown to the next of the same tenant', async () => {
  signIn(17);
  const get = vi.spyOn(kongApi, 'get').mockResolvedValueOnce({ data: [{ device_id: 'first' }] });
  const { result } = renderHook(() => useDevices(true), { wrapper });
  await waitFor(() => expect(result.current.data).toEqual([{ device_id: 'first' }]));
  get.mockReturnValue(new Promise(() => {}));
  act(() => signIn(18));
  expect(result.current.data).toBeUndefined();
  await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
});

it('a list read without the places does not answer for one with them', async () => {
  signIn(17);
  vi.spyOn(kongApi, 'get').mockImplementation(async (_path, config) => (
    { data: [{ device_id: config?.params ? 'placed' : 'plain' }] }));
  const { result } = renderHook(() => [useDevices(), useDevices(true)], { wrapper });
  await waitFor(() => expect(result.current.map(read => read.data?.[0].device_id)).toEqual(['plain', 'placed']));
});

const refusal = (status: number) => Object.assign(new Error('no'), { isAxiosError: true, response: { status } });

it.each([[401, []], [403, []], [503, [{ device_id: 'placed' }]]])(
  'after a refusal (%s) the places read before are gone for a return to the page too', async (status, left) => {
    signIn(17);
    const get = vi.spyOn(kongApi, 'get').mockResolvedValueOnce({ data: [{ device_id: 'placed' }] });
    const first = renderHook(() => useDevices(true), { wrapper });
    await waitFor(() => expect(first.result.current.data).toEqual([{ device_id: 'placed' }]));
    for (const answer of [status, 503]) {
      get.mockRejectedValueOnce(refusal(answer));
      expect(await act(() => first.result.current.refetch())).toMatchObject({ isError: true, data: left });
    }
    first.unmount();
    get.mockReturnValue(new Promise(() => {}));
    expect(renderHook(() => useDevices(true), { wrapper }).result.current.data).toEqual(left);
  });

it('a refusal of the plain list says so, and leaves the list as it was', async () => {
  signIn(17);
  const get = vi.spyOn(kongApi, 'get').mockResolvedValueOnce({ data: [{ device_id: 'plain' }] });
  const { result } = renderHook(() => useDevices(), { wrapper });
  await waitFor(() => expect(result.current.data).toEqual([{ device_id: 'plain' }]));
  get.mockRejectedValueOnce(refusal(403));
  expect(await act(() => result.current.refetch())).toMatchObject({ isError: true, data: [{ device_id: 'plain' }] });
});
